"""Filesystem capture for browser-triggered downloads."""

import base64
import copy
import logging
import mimetypes
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flaresolverr import utils
from flaresolverr.backends.browser_context import BrowserContext

logger = logging.getLogger(__name__)

_DOWNLOAD_BEHAVIOR_METHODS = ("Browser.setDownloadBehavior", "Page.setDownloadBehavior")
_USER_BEHAVIOR_ATTR = "_flaresolverr_download_behavior_override"
_CAPTURE_LOCK_ATTR = "_flaresolverr_download_capture_lock"
_CAPTURE_UNSAFE_ATTR = "_flaresolverr_download_capture_unsafe"
_DEFERRED_DIRS_ATTR = "_flaresolverr_download_deferred_dirs"
_LOCK_CREATION_LOCK = threading.Lock()
_THREAD_LOCK_TYPE = type(threading.Lock())


class DownloadCaptureError(RuntimeError):
    """Raised when download capture or capture cleanup fails operationally."""


@dataclass(frozen=True)
class CapturedDownload:
    """A completed file captured from the browser's private download directory."""

    filename: str
    data: bytes


def canonical_download_driver(driver: Any) -> Any:
    """Return the persistent driver object used for per-browser capture state.

    SeleniumBrowserContext is reconstructed at command boundaries, while the
    underlying WebDriver is the stable browser owner. Backend context objects
    (Playwright/Camoufox) are already stable and are returned unchanged.
    """
    return getattr(driver, "_driver", driver)


def remember_user_download_behavior(driver: Any, method: str, params: dict[str, Any]) -> None:
    """Track a download-behavior override intentionally set through sessions.cdp."""
    if method not in _DOWNLOAD_BEHAVIOR_METHODS:
        return
    canonical_download_driver(driver)._flaresolverr_download_behavior_override = {
        "method": method,
        "params": copy.deepcopy(params),
    }


def _register_deferred_download_dir(driver: Any, path: str) -> None:
    canonical = canonical_download_driver(driver)
    paths = getattr(canonical, _DEFERRED_DIRS_ATTR, None)
    if not isinstance(paths, list):
        paths = []
        setattr(canonical, _DEFERRED_DIRS_ATTR, paths)
    if path not in paths:
        paths.append(path)


def cleanup_driver_download_dirs(driver: Any, retries: int = 5, delay: float = 0.1) -> None:
    """Retry deletion of exact capture directories deferred on this driver."""
    canonical = canonical_download_driver(driver)
    paths = getattr(canonical, _DEFERRED_DIRS_ATTR, None)
    if not isinstance(paths, list):
        return
    remaining = []
    for path in list(paths):
        for attempt in range(retries + 1):
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                break
            if attempt < retries:
                time.sleep(delay)
        if os.path.exists(path):
            remaining.append(path)
            logger.warning("Browser download directory remains after deferred cleanup: %s", path)
    setattr(canonical, _DEFERRED_DIRS_ATTR, remaining)


def _capture_lock(driver: Any) -> threading.Lock:
    canonical = canonical_download_driver(driver)
    with _LOCK_CREATION_LOCK:
        lock = getattr(canonical, _CAPTURE_LOCK_ATTR, None)
        if not isinstance(lock, _THREAD_LOCK_TYPE):
            lock = threading.Lock()
            setattr(canonical, _CAPTURE_LOCK_ATTR, lock)
        return lock


def _is_unsupported_cdp_error(error: BaseException) -> bool:
    if isinstance(error, NotImplementedError):
        return True
    msg = str(error).lower()
    return (
        "not supported" in msg
        or "unknown command" in msg
        or "invalid command" in msg
        or "wasn't found" in msg
        or "was not found" in msg
        or "domain was not found" in msg
        or "browser target" in msg
        or "browser domain" in msg
    )


def _is_partial_name(filename: str) -> bool:
    return filename.endswith((".crdownload", ".partial")) or filename.startswith(".com.google.Chrome.")


def encode_captured_download(captured: CapturedDownload) -> tuple[str, bool, dict[str, str]]:
    """Encode captured bytes using the public download response contract."""
    content_type = mimetypes.guess_type(captured.filename)[0] or "application/octet-stream"
    is_binary = utils.is_binary_content_type(content_type)
    if not is_binary:
        try:
            text = captured.data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            is_binary = True
        else:
            return text, False, {"Content-Type": content_type, "Content-Length": str(len(captured.data))}
    return (
        base64.b64encode(captured.data).decode("ascii"),
        True,
        {"Content-Type": content_type, "Content-Length": str(len(captured.data))},
    )


class BrowserDownloadCapture:
    """Capture one completed browser download in a private temporary directory.

    Chromium is told to save downloads into a directory owned by this operation.
    The browser override is restored before the directory is deleted. Instances
    are deliberately single-operation objects: arm once, collect once, close.
    """

    def __init__(
        self,
        driver: BrowserContext,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval: float = 0.1,
    ) -> None:
        self._driver = driver
        self._monotonic = monotonic
        self._sleep = sleep
        self._poll_interval = poll_interval
        self._download_dir: str | None = None
        self._method: str | None = None
        self._prior_behavior: dict[str, Any] | None = None
        self._lock: threading.Lock | None = None
        self._lock_acquired = False
        self._armed = False
        self._closed = False
        self._closed_event = threading.Event()
        self._invalidated = False
        self.supported = True

    @property
    def download_dir(self) -> str | None:
        return self._download_dir

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def closed(self) -> bool:
        return self._closed

    def wait_closed(self, timeout: float) -> bool:
        """Wait briefly for the owning worker to finish cleanup."""
        return self._closed_event.wait(timeout)

    def invalidate(self) -> None:
        """Prevent an expired worker from arming capture after its API timeout."""
        self._invalidated = True

    def arm(self, lock_timeout: float = 2.0) -> bool:
        """Enable browser download capture. Returns False for unsupported backends."""
        if self._closed:
            raise DownloadCaptureError("Cannot arm a closed download capture.")
        if self._invalidated:
            raise DownloadCaptureError("Cannot arm an expired download capture.")
        if self._armed or not self.supported:
            return self._armed

        canonical = canonical_download_driver(self._driver)
        if getattr(canonical, _CAPTURE_UNSAFE_ATTR, False) is True:
            raise DownloadCaptureError("Download capture is disabled on this browser because a previous override could not be restored safely.")

        lock = _capture_lock(self._driver)
        if not lock.acquire(timeout=lock_timeout):
            raise DownloadCaptureError("Another browser download capture is still active.")
        self._lock = lock
        self._lock_acquired = True
        if self._invalidated:
            self._release_lock()
            raise DownloadCaptureError("Cannot arm an expired download capture.")

        try:
            self._download_dir = tempfile.mkdtemp(prefix="flaresolverr-download-")
            prior_behavior = getattr(canonical, _USER_BEHAVIOR_ATTR, None)
            self._prior_behavior = copy.deepcopy(prior_behavior) if isinstance(prior_behavior, dict) else None
            params = {"behavior": "allow", "downloadPath": os.path.abspath(self._download_dir)}
            unsupported_seen = False
            operational_error: BaseException | None = None
            for method in _DOWNLOAD_BEHAVIOR_METHODS:
                try:
                    self._driver.execute_cdp_cmd(method, copy.deepcopy(params))
                    self._method = method
                    self._armed = True
                    logger.debug("Download capture armed in %s using %s", self._download_dir, method)
                    return True
                except Exception as e:  # noqa: BLE001
                    if _is_unsupported_cdp_error(e):
                        unsupported_seen = True
                        logger.debug("CDP download method %s unsupported: %s", method, e)
                        continue
                    restore_failure = self._restore_after_uncertain_setup(method)
                    if restore_failure is not None:
                        canonical._flaresolverr_download_capture_unsafe = True
                        logger.error("Could not restore download behavior after setup failure: %s", restore_failure)
                        if not isinstance(restore_failure, Exception):
                            raise restore_failure
                    operational_error = e
                    break
                except BaseException:
                    restore_failure = self._restore_after_uncertain_setup(method)
                    if restore_failure is not None:
                        canonical._flaresolverr_download_capture_unsafe = True
                        logger.error("Could not restore download behavior after interrupted setup: %s", restore_failure)
                    raise

            self.supported = False
            if operational_error is not None:
                raise DownloadCaptureError(f"Could not enable browser download capture: {operational_error}") from operational_error
            if unsupported_seen:
                logger.debug("Browser backend does not support CDP download capture")
            return False
        except Exception:
            self._remove_download_dir()
            self._release_lock()
            raise
        finally:
            if not self._armed:
                self._remove_download_dir()
                self._release_lock()

    def collect(self, deadline: float, start_grace: float = 1.0) -> CapturedDownload | None:
        """Collect one completed file, returning None when no download starts.

        Once any download activity is observed, cancellation, a stalled partial
        or a read failure is an operational error rather than a fallback case.
        """
        if not self._armed or self._download_dir is None:
            return None

        activity_seen = False
        start_deadline = min(self._monotonic() + start_grace, deadline)

        while True:
            now = self._monotonic()
            complete, partials = self._scan_directory()
            if complete or partials:
                activity_seen = True

            if complete and not partials:
                # Chromium publishes the final name through an atomic rename
                # after the intermediate download file is complete.
                return self._read_completed(self._select_completed_file(complete))

            now = self._monotonic()
            if activity_seen:
                if now >= deadline:
                    raise DownloadCaptureError("Browser download started but did not complete before the operation deadline.")
            elif now >= start_deadline:
                return None
            if now >= deadline:
                return None
            self._sleep(min(self._poll_interval, max(0.0, deadline - now)))

    def close(self) -> None:
        """Restore download behavior and remove the private directory.

        Request workers can receive asynchronous timeout exceptions while this
        cleanup runs. Keep restoration uncertainty fail-closed and release the
        capture lock/event even when such an interrupt escapes the operation.
        """
        if self._closed:
            return
        self._closed = True
        restore_error: BaseException | None = None
        interrupted_error: BaseException | None = None
        try:
            if self._armed:
                try:
                    self._restore_behavior()
                except Exception as e:  # noqa: BLE001
                    restore_error = e
                    canonical_download_driver(self._driver)._flaresolverr_download_capture_unsafe = True
                    logger.error("Failed restoring browser download behavior: %s", e)
                except BaseException as e:  # noqa: BLE001 - re-raised after mandatory cleanup
                    interrupted_error = e
                    canonical_download_driver(self._driver)._flaresolverr_download_capture_unsafe = True
                    logger.error("Interrupted while restoring browser download behavior: %s", e)
        finally:
            try:
                self._remove_download_dir()
                if self._download_dir and os.path.exists(self._download_dir):
                    _register_deferred_download_dir(self._driver, self._download_dir)
            finally:
                try:
                    self._release_lock()
                finally:
                    self._closed_event.set()
        if interrupted_error is not None:
            raise interrupted_error
        if restore_error is not None:
            raise DownloadCaptureError(f"Could not restore browser download behavior: {restore_error}") from restore_error

    def cleanup_after_driver_teardown(self, retries: int = 5, delay: float = 0.1) -> None:
        """Retry removal of this capture's directory after browser teardown."""
        if self._download_dir and os.path.exists(self._download_dir):
            _register_deferred_download_dir(self._driver, self._download_dir)
        cleanup_driver_download_dirs(self._driver, retries=retries, delay=delay)

    def _restore_after_uncertain_setup(self, method: str) -> BaseException | None:
        """Best-effort reset when a setup command may have applied before failing."""
        try:
            if self._prior_behavior:
                restore_method = self._prior_behavior.get("method", method)
                params = copy.deepcopy(self._prior_behavior.get("params") or {"behavior": "default"})
            else:
                restore_method = method
                params = {"behavior": "default"}
            self._driver.execute_cdp_cmd(restore_method, params)
            return None
        except BaseException as e:  # noqa: BLE001 - returned so the original interruption can propagate
            return e

    def _restore_behavior(self) -> None:
        if self._method is None:
            return
        if self._prior_behavior:
            method = self._prior_behavior.get("method", self._method)
            params = copy.deepcopy(self._prior_behavior.get("params") or {"behavior": "default"})
        else:
            method = self._method
            params = {"behavior": "default"}
        self._driver.execute_cdp_cmd(method, params)

    def _scan_directory(self) -> tuple[list[Path], list[Path]]:
        if self._download_dir is None:
            raise DownloadCaptureError("Browser download capture is not armed.")
        complete: list[Path] = []
        partials: list[Path] = []
        try:
            entries = list(os.scandir(self._download_dir))
        except FileNotFoundError as e:
            raise DownloadCaptureError("Browser download directory disappeared during capture.") from e
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink():
                raise DownloadCaptureError(f"Refusing symlink in browser download directory: {entry.name}")
            if not entry.is_file(follow_symlinks=False):
                continue
            if _is_partial_name(entry.name):
                partials.append(path)
            else:
                complete.append(path)
        return complete, partials

    @staticmethod
    def _select_completed_file(files: list[Path]) -> Path:
        return max(files, key=lambda p: (p.stat().st_mtime_ns, p.name))

    @staticmethod
    def _read_completed(path: Path) -> CapturedDownload:
        try:
            before = path.stat()
            data = path.read_bytes()
            after = path.stat()
        except OSError as e:
            raise DownloadCaptureError(f"Could not read captured browser download '{path.name}': {e}") from e
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise DownloadCaptureError(f"Captured browser download '{path.name}' changed while being read.")
        return CapturedDownload(filename=path.name, data=data)

    def _remove_download_dir(self) -> None:
        if self._download_dir and os.path.isdir(self._download_dir):
            shutil.rmtree(self._download_dir, ignore_errors=True)
            if os.path.exists(self._download_dir):
                logger.warning("Could not fully remove browser download directory %s", self._download_dir)

    def _release_lock(self) -> None:
        if self._lock is not None and self._lock_acquired:
            self._lock_acquired = False
            self._lock.release()
