import logging

logger = logging.getLogger(__name__)
import os
import signal
import subprocess  # nosec B404
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from selenium.webdriver.chrome.webdriver import WebDriver

from flaresolverr import session_routing, utils
from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.download_capture import cleanup_driver_download_dirs


class SessionLimitExceededError(Exception):
    """Raised when creating a new session would exceed SESSION_MAX_COUNT."""


class SessionNotFoundError(RuntimeError):
    """Raised when a required persistent session is not present locally."""


# Challenge services enabled by default for sessions and requests that do not
# pass explicit enabledServices. Keep in sync with API.md.
DEFAULT_ENABLED_SERVICES = ["cloudflare", "ddos_guard", "powblock", "fcaptcha", "privatecaptcha", "altcha", "careerjet"]


def _process_alive(pid: int) -> bool:
    """Best-effort check whether a process with the given PID is still alive (not a zombie)."""
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False

    # On Linux, a zombie still has a PID entry but is dead; detect it via /proc.
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            stat = f.read().split()
            if len(stat) > 2 and stat[2] == "Z":
                return False
    except (FileNotFoundError, IndexError, PermissionError):
        pass

    return True


def _kill_process_tree(pid: int, sig: int) -> None:
    """Kill a process and all children in its process group.

    Chrome is started with ``start_new_session=True`` (setsid), so its
    PGID == PID.  Killing the entire group is critical on FreeBSD where
    Chrome child processes (renderer, GPU, etc.) don't auto-die when the
    parent is killed — FreeBSD lacks ``prctl(PR_SET_PDEATHSIG)`` — so
    they would otherwise become orphaned and leak (issue #90).
    """
    if utils.PLATFORM_VERSION == "nt":
        try:
            subprocess.run(  # nosec
                ["taskkill", "/F", "/PID", str(pid), "/T"],
                check=False,
                capture_output=True,
            )
        except Exception as e:  # nosec B110  # noqa: BLE001
            logger.debug("Failed to kill process on Windows: %s", e)
        return

    # On POSIX, try to kill the entire process group if the process is
    # a group leader (started with setsid/start_new_session).
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
        return
    except (ProcessLookupError, OSError):
        pass

    # Process may already be dead; try killpg with pid as pgid (valid
    # for session leaders even after the leader has exited, as the
    # process group persists until all members exit).
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, OSError):
        pass


def _ensure_process_dead(pid: int | None, grace_seconds: float = 2.0) -> None:
    """Wait for the process to exit gracefully, then force-kill it if necessary."""
    if pid is None:
        return

    deadline = time.time() + grace_seconds
    while time.time() < deadline:
        if not _process_alive(pid):
            break
        time.sleep(0.1)

    # If still alive (not a zombie), escalate to force kill the entire
    # process group (kills Chrome child processes on FreeBSD — issue #90).
    if _process_alive(pid):
        _kill_process_tree(pid, signal.SIGKILL)

    # Reap the zombie if we are the parent
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


@dataclass
class Session:
    session_id: str
    driver: WebDriver | BrowserContext
    created_at: datetime
    stealth_mode: str
    user_agent_override: str | None
    accept_language_override: str | None
    enabled_services: list[str]
    request_count: int
    lock: threading.Lock
    last_used_at: datetime
    max_runtime: timedelta | None
    idle_timeout: timedelta
    proxy: dict[str, Any] | None
    retired: bool

    def __init__(
        self,
        session_id: str,
        driver: WebDriver | BrowserContext,
        created_at: datetime,
        stealth_mode: str,
        user_agent_override: str | None = None,
        accept_language_override: str | None = None,
        enabled_services: list[str] | None = None,
        max_runtime: timedelta | None = None,
        idle_timeout: timedelta | None = None,
        proxy: dict[str, Any] | None = None,
    ):
        self.session_id = session_id
        self.driver = driver
        self.created_at = created_at
        self.stealth_mode = stealth_mode
        self.user_agent_override = user_agent_override
        self.accept_language_override = accept_language_override
        self.enabled_services = enabled_services if enabled_services is not None else list(DEFAULT_ENABLED_SERVICES)
        self.request_count = 0
        self.lock = threading.Lock()
        self.last_used_at = created_at
        self.max_runtime = max_runtime
        self.idle_timeout = idle_timeout if idle_timeout is not None else utils.get_config_session_idle_timeout()
        self.proxy = proxy
        self.retired = False

    def lifetime(self) -> timedelta:
        return datetime.now() - self.created_at

    def idle_time(self) -> timedelta:
        return datetime.now() - self.last_used_at

    def touch(self) -> None:
        self.last_used_at = datetime.now()

    def is_expired(self) -> bool:
        if self.max_runtime is not None and self.lifetime() > self.max_runtime:
            return True
        return self.idle_time() > self.idle_timeout


def _apply_proxy_to_driver(driver: WebDriver | BrowserContext, proxy: dict[str, Any] | None) -> None:
    """Apply proxy changes to a driver, handling both raw WebDriver and BrowserContext backends."""
    # BrowserContext backends (Playwright, Camoufox, SeleniumBrowserContext)
    if hasattr(driver, "apply_proxy"):
        cast(BrowserContext, driver).apply_proxy(proxy)
        return
    # Raw WebDriver with Chrome extension (undetected_chromedriver)
    if hasattr(driver, "_proxy_ext_id"):
        utils.apply_proxy_to_session(cast(WebDriver, driver), proxy)
        return
    raise NotImplementedError("Dynamic proxy switching is not supported by this backend. Destroy and recreate the session to change the proxy.")


class SessionsStorage:
    """SessionsStorage creates, stores and process all the sessions"""

    def __init__(self):
        self.sessions = {}
        self._lock = threading.RLock()
        self._cleanup_thread: threading.Thread | None = None
        self._stop_cleanup = threading.Event()

    def _reuse_existing_session(
        self,
        session: Session,
        proxy: dict[str, Any] | None = None,
        stealth_mode: str | bool | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
    ) -> Session:
        """Validate settings and apply dynamic updates on an existing session."""
        if stealth_mode is not None:
            normalized_mode = utils.normalize_stealth_mode(stealth_mode)
            if session.stealth_mode != normalized_mode:
                raise ValueError(
                    f"Session '{session.session_id}' already exists with stealthMode={session.stealth_mode!r}. "
                    f"Requested stealthMode={normalized_mode!r}. Destroy/recreate the session to change this setting."
                )
        if user_agent is not None:
            if session.user_agent_override is None and session.request_count == 0:
                utils.apply_user_agent_override(session.driver, user_agent, accept_language or utils.get_config_accept_language())
                session.user_agent_override = user_agent
            elif session.user_agent_override != user_agent:
                raise ValueError(
                    f"Session '{session.session_id}' already initialized with userAgent={session.user_agent_override!r}. "
                    f"Requested userAgent={user_agent!r}. Destroy/recreate the session to change this setting."
                )
        if accept_language is not None:
            if session.accept_language_override is None and session.request_count == 0:
                if session.user_agent_override is not None:
                    utils.apply_user_agent_override(session.driver, session.user_agent_override, accept_language)
                session.accept_language_override = accept_language
            elif session.accept_language_override is not None and session.accept_language_override != accept_language:
                raise ValueError(
                    f"Session '{session.session_id}' already initialized with acceptLanguage={session.accept_language_override!r}. "
                    f"Requested acceptLanguage={accept_language!r}. Destroy/recreate the session to change this setting."
                )
        if enabled_services is not None and session.enabled_services != enabled_services:
            raise ValueError(
                f"Session '{session.session_id}' already initialized with enabledServices={session.enabled_services!r}. "
                f"Requested enabledServices={enabled_services!r}. Destroy/recreate the session to change this setting."
            )
        # Dynamic proxy update on reused sessions
        if proxy is not None:
            if utils._is_proxy_empty(proxy):
                if session.proxy is not None:
                    _apply_proxy_to_driver(session.driver, proxy)
                    session.proxy = None
            elif utils._is_proxy_valid(proxy):
                if session.proxy != proxy:
                    _apply_proxy_to_driver(session.driver, proxy)
                    session.proxy = proxy
            else:
                raise RuntimeError(f"Invalid proxy config (schema required, e.g. http://): {proxy!r}")
        return session

    def _create_session_locked(
        self,
        session_id: str,
        proxy: dict[str, Any] | None = None,
        stealth_mode: str | bool | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        max_runtime: timedelta | None = None,
        idle_timeout: timedelta | None = None,
    ) -> Session:
        """Create and store a session. Caller must hold the storage lock."""
        max_count = utils.get_config_session_max_count()
        if max_count is not None and len(self.sessions) >= max_count:
            raise SessionLimitExceededError(f"Maximum session count ({max_count}) reached. Destroy an existing session or increase SESSION_MAX_COUNT.")

        effective_stealth_mode = utils.get_config_stealth_mode() if stealth_mode is None else utils.normalize_stealth_mode(stealth_mode)
        driver = utils.get_webdriver(
            proxy,
            stealth_mode=effective_stealth_mode,
            logging_prefs={"performance": "ALL"},
            for_session=True,
        )
        effective_accept_language = accept_language if accept_language is not None else utils.get_config_accept_language()
        try:
            if user_agent is not None:
                utils.apply_user_agent_override(driver, user_agent, effective_accept_language)
        except Exception:
            # Post-launch setup failed - tear down the browser so a failed
            # create() never leaks a running Chromium process.
            try:
                driver.quit()
            except Exception:
                logger.exception("Failed to quit driver after setup failure")
            raise
        created_at = datetime.now()
        effective_enabled_services = enabled_services if enabled_services is not None else list(DEFAULT_ENABLED_SERVICES)
        effective_max_runtime = max_runtime if max_runtime is not None else utils.get_config_session_max_runtime()
        effective_idle_timeout = idle_timeout if idle_timeout is not None else utils.get_config_session_idle_timeout()
        session = Session(
            session_id,
            driver,
            created_at,
            effective_stealth_mode,
            user_agent_override=user_agent,
            accept_language_override=accept_language,
            enabled_services=effective_enabled_services,
            max_runtime=effective_max_runtime,
            idle_timeout=effective_idle_timeout,
            proxy=proxy,
        )

        self.sessions[session_id] = session
        return session

    def create(
        self,
        session_id: str | None = None,
        proxy: dict[str, Any] | None = None,
        force_new: bool | None = False,
        stealth_mode: str | bool | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        max_runtime: timedelta | None = None,
        idle_timeout: timedelta | None = None,
    ) -> tuple[Session, bool]:
        """create creates new instance of WebDriver if necessary,
        assign defined (or newly generated) session_id to the instance
        and returns the session object. If a new session has been created
        second argument is set to True.

        Note: The function is idempotent, so in case if session_id
        already exists in the storage a new instance of WebDriver won't be created
        and existing session will be returned. Second argument defines if
        new session has been created (True) or an existing one was used (False).
        """
        session_id = session_id or session_routing.new_session_id()

        retired_session: Session | None = None
        try:
            with self._lock:
                if force_new:
                    retired_session = self._pop_session(session_id)

                existing_session = self.sessions.get(session_id)
                if existing_session is not None:
                    self._reuse_existing_session(
                        existing_session,
                        proxy=proxy,
                        stealth_mode=stealth_mode,
                        user_agent=user_agent,
                        accept_language=accept_language,
                        enabled_services=enabled_services,
                    )
                    return existing_session, False

                session = self._create_session_locked(
                    session_id,
                    proxy=proxy,
                    stealth_mode=stealth_mode,
                    user_agent=user_agent,
                    accept_language=accept_language,
                    enabled_services=enabled_services,
                    max_runtime=max_runtime,
                    idle_timeout=idle_timeout,
                )
                return session, True
        finally:
            # Close a force-replaced entry only after releasing the storage lock.
            # Lifecycle threads then never wait on a session lock while holding
            # storage lock, so a request may safely validate storage while holding
            # its session lock.
            if retired_session is not None:
                self._close_session_object(retired_session)

    def exists(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self.sessions

    def _pop_session(self, session_id: str, expected: Session | None = None) -> Session | None:
        """Atomically remove and retire a session, optionally requiring object identity."""
        with self._lock:
            session = self.sessions.get(session_id)
            if session is None:
                return None
            if expected is not None and session is not expected:
                return None
            session.retired = True
            return self.sessions.pop(session_id)

    def _close_session_object(self, session: Session) -> None:
        """Close a retired session after any active request releases its lock."""
        lock_acquired = False
        try:
            session.lock.acquire()
            lock_acquired = True
            if utils.PLATFORM_VERSION == "nt":
                session.driver.close()
            session.driver.quit()
        finally:
            if lock_acquired:
                try:
                    session.lock.release()
                except Exception:
                    logger.debug("Failed to release retired session lock", exc_info=True)
            # Even when quit() blows up (dead browser, wedged driver) the
            # zombie reaper and temp-dir cleanup must still run - otherwise a
            # single failed destroy leaks processes and dirs for the session's
            # whole lifetime.
            browser_pid = getattr(session.driver, "browser_pid", None)
            _ensure_process_dead(browser_pid)

            # Broad reap: clean up any other zombie children left behind by the browser
            while True:
                try:
                    reaped_pid, _ = os.waitpid(-1, os.WNOHANG)
                    if reaped_pid == 0:
                        break
                except (ChildProcessError, OSError):
                    break

            # Retry exact download-capture directories deferred by file-handle
            # cleanup, then clean up any other leaked temp dirs from crashed or
            # failed sessions.
            try:
                cleanup_driver_download_dirs(session.driver)
            except Exception:
                logger.debug("Deferred download capture cleanup failed", exc_info=True)
            utils._cleanup_orphaned_temp_dirs()

    def destroy(self, session_id: str) -> bool:
        """Close the driver and remove the session atomically.

        The entry is retired before waiting for an active request to finish, so
        new lookups fail immediately instead of acquiring a driver that is
        about to be closed.
        """
        session = self._pop_session(session_id)
        if session is None:
            return False
        self._close_session_object(session)
        return True

    def destroy_if_current(self, session: Session) -> bool:
        """Destroy *session* only when it is still the stored object for its ID."""
        popped = self._pop_session(session.session_id, expected=session)
        if popped is None:
            return False
        self._close_session_object(popped)
        return True

    def get(
        self,
        session_id: str,
        ttl: timedelta | None = None,
        stealth_mode: str | bool | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        max_runtime: timedelta | None = None,
        idle_timeout: timedelta | None = None,
        proxy: dict[str, Any] | None = None,
        create_if_missing: bool = True,
    ) -> tuple[Session, bool]:
        retired_session: Session | None = None
        try:
            with self._lock:
                existing_session = self.sessions.get(session_id)
                if existing_session is None:
                    if not create_if_missing:
                        raise SessionNotFoundError("The session doesn't exist.")
                    session = self._create_session_locked(
                        session_id,
                        proxy=proxy,
                        stealth_mode=stealth_mode,
                        user_agent=user_agent,
                        accept_language=accept_language,
                        enabled_services=enabled_services,
                        max_runtime=max_runtime,
                        idle_timeout=idle_timeout,
                    )
                    return session, True

                if ttl is not None and existing_session.lifetime() > ttl:
                    logger.debug(f"session's lifetime has expired, so the session is recreated (session_id={session_id})")
                    retired_session = self._pop_session(session_id, expected=existing_session)
                    if retired_session is not existing_session:
                        raise SessionNotFoundError("The session doesn't exist.")
                    session = self._create_session_locked(
                        session_id,
                        proxy=proxy,
                        stealth_mode=stealth_mode,
                        user_agent=user_agent,
                        accept_language=accept_language,
                        enabled_services=enabled_services,
                        max_runtime=max_runtime,
                        idle_timeout=idle_timeout,
                    )
                    return session, True

                self._reuse_existing_session(
                    existing_session,
                    proxy=proxy,
                    stealth_mode=stealth_mode,
                    user_agent=user_agent,
                    accept_language=accept_language,
                    enabled_services=enabled_services,
                )
                return existing_session, False
        finally:
            if retired_session is not None:
                self._close_session_object(retired_session)

    def session_ids(self) -> list[str]:
        with self._lock:
            return list(self.sessions.keys())

    def cleanup(self) -> list[str]:
        """Destroy expired sessions.
        Returns a list of destroyed session IDs.
        """
        destroyed: list[str] = []

        with self._lock:
            snapshot = list(self.sessions.values())

        for session in snapshot:
            if session.lock.locked():
                continue
            if session.is_expired() and self.destroy_if_current(session):
                logger.info(f"Session '{session.session_id}' destroyed by cleanup (expired)")
                destroyed.append(session.session_id)

        return destroyed

    def start_cleanup(self, interval_seconds: int = 30) -> None:
        """Start the background cleanup thread."""
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            return

        self._stop_cleanup.clear()

        def _run() -> None:
            while not self._stop_cleanup.wait(interval_seconds):
                try:
                    self.cleanup()
                except Exception:
                    logger.exception("Session cleanup failed")

        self._cleanup_thread = threading.Thread(target=_run, daemon=True, name="session-cleanup")
        self._cleanup_thread.start()
        logger.debug("Session cleanup thread started")

    def destroy_all(self) -> list[str]:
        """Destroy all sessions immediately. Returns list of destroyed session IDs."""
        destroyed: list[str] = []
        with self._lock:
            snapshot = list(self.sessions.keys())
        for session_id in snapshot:
            if self.destroy(session_id):
                destroyed.append(session_id)
        return destroyed

    def stop_cleanup(self) -> None:
        """Signal the background cleanup thread to stop and wait for it."""
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            self._stop_cleanup.set()
            self._cleanup_thread.join(timeout=5)
            self._cleanup_thread = None
