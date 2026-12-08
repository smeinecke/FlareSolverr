"""Unit tests for operation-scoped browser download capture."""

import base64
import os
from pathlib import Path

import pytest

from flaresolverr.download_capture import (
    BrowserDownloadCapture,
    CapturedDownload,
    DownloadCaptureError,
    encode_captured_download,
    remember_user_download_behavior,
)


class FakeCDPDriver:
    def __init__(self, unsupported=()):
        self.calls = []
        self.unsupported = set(unsupported)
        self.fail_restore = False

    def execute_cdp_cmd(self, method, params):
        self.calls.append((method, dict(params)))
        if method in self.unsupported:
            raise NotImplementedError(f"CDP command '{method}' is not supported")
        if self.fail_restore and params == {"behavior": "default"}:
            raise RuntimeError("browser disconnected")
        return {}


class ControlledClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _capture(driver, clock):
    return BrowserDownloadCapture(
        driver,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        poll_interval=0.1,
    )


def _write(path: Path, data: bytes = b"payload"):
    path.write_bytes(data)
    return path


def test_arm_uses_browser_set_download_behavior_and_restores_default():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)

    assert capture.arm() is True
    download_dir = Path(capture.download_dir)
    assert download_dir.is_dir()
    assert driver.calls[0][0] == "Browser.setDownloadBehavior"
    assert driver.calls[0][1]["behavior"] == "allow"
    assert driver.calls[0][1]["downloadPath"] == str(download_dir)

    capture.close()
    capture.close()
    assert driver.calls[-1] == ("Browser.setDownloadBehavior", {"behavior": "default"})
    assert not download_dir.exists()


def test_arm_falls_back_to_deprecated_page_command():
    driver = FakeCDPDriver(unsupported={"Browser.setDownloadBehavior"})
    clock = ControlledClock()
    capture = _capture(driver, clock)

    assert capture.arm() is True
    assert [call[0] for call in driver.calls[:2]] == [
        "Browser.setDownloadBehavior",
        "Page.setDownloadBehavior",
    ]
    capture.close()
    assert driver.calls[-1] == ("Page.setDownloadBehavior", {"behavior": "default"})


def test_unsupported_backend_returns_false_and_cleans_up():
    driver = FakeCDPDriver(unsupported={"Browser.setDownloadBehavior", "Page.setDownloadBehavior"})
    clock = ControlledClock()
    capture = _capture(driver, clock)

    assert capture.arm() is False
    assert capture.supported is False
    assert capture.download_dir is not None
    download_dir = Path(capture.download_dir)
    capture.close()
    assert not download_dir.exists()
    assert not any(call[1] == {"behavior": "default"} for call in driver.calls)


def test_operational_setup_failure_is_an_error_and_cleans_up(monkeypatch, tmp_path):
    driver = FakeCDPDriver()
    clock = ControlledClock()
    target = tmp_path / "capture-dir"

    def fail_execute(method, params):
        raise RuntimeError("browser disconnected")

    monkeypatch.setattr(driver, "execute_cdp_cmd", fail_execute)
    monkeypatch.setattr("flaresolverr.download_capture.tempfile.mkdtemp", lambda prefix: str(target))
    capture = _capture(driver, clock)

    with pytest.raises(DownloadCaptureError, match="Could not enable"):
        capture.arm()
    assert not target.exists()


def test_no_file_grace_returns_none():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()

    assert capture.collect(clock.now + 5.0) is None
    assert 1.0 <= clock.now <= 1.2
    capture.close()


def test_completed_file_is_read_after_one_stable_poll():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    payload = b"\x00binary\xffpayload"
    _write(Path(capture.download_dir) / "archive.bin", payload)

    captured = capture.collect(clock.now + 5.0)

    assert captured == CapturedDownload(filename="archive.bin", data=payload)
    capture.close()


def test_zero_byte_file_is_successful():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    _write(Path(capture.download_dir) / "empty.bin", b"")

    captured = capture.collect(clock.now + 5.0)

    assert captured is not None
    assert captured.filename == "empty.bin"
    assert captured.data == b""
    capture.close()


def test_stalled_partial_is_a_hard_error():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    _write(Path(capture.download_dir) / "file.bin.crdownload", b"partial")

    with pytest.raises(DownloadCaptureError, match="did not complete"):
        capture.collect(2.0)
    capture.close()


def test_rename_from_partial_to_final_is_collected():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    directory = Path(capture.download_dir)
    partial = _write(directory / "file.bin.crdownload", b"complete")
    final = directory / "file.bin"
    renamed = False

    original_sleep = clock.sleep

    def renaming_sleep(seconds):
        nonlocal renamed
        original_sleep(seconds)
        if not renamed and partial.exists():
            partial.rename(final)
            renamed = True

    capture._sleep = renaming_sleep
    captured = capture.collect(5.0)

    assert captured is not None
    assert captured.filename == "file.bin"
    assert captured.data == b"complete"
    capture.close()


def test_activity_is_remembered_when_partial_disappears():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    partial = Path(capture.download_dir) / "gone.bin.crdownload"
    scans = iter([([], [partial]), ([], [])])
    original_scan = capture._scan_directory

    def disappearing_scan():
        try:
            return next(scans)
        except StopIteration:
            return original_scan()

    capture._scan_directory = disappearing_scan
    with pytest.raises(DownloadCaptureError, match="did not complete"):
        capture.collect(1.5)
    capture.close()


def test_newest_completed_file_wins_and_tie_is_deterministic():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    directory = Path(capture.download_dir)
    older = _write(directory / "older.bin", b"old")
    newer = _write(directory / "newer.bin", b"new")
    tie_a = _write(directory / "a.bin", b"a")
    tie_b = _write(directory / "b.bin", b"b")
    os.utime(older, ns=(100, 100))
    os.utime(newer, ns=(200, 200))
    os.utime(tie_a, ns=(300, 300))
    os.utime(tie_b, ns=(300, 300))

    captured = capture.collect(5.0)

    assert captured is not None
    assert captured.filename == "b.bin"
    capture.close()


def test_symlink_in_capture_directory_is_rejected(tmp_path):
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    target = tmp_path / "outside.bin"
    target.write_bytes(b"outside")
    os.symlink(target, Path(capture.download_dir) / "linked.bin")

    with pytest.raises(DownloadCaptureError, match="Refusing symlink"):
        capture.collect(5.0)
    capture.close()


def test_read_failure_is_a_hard_error(monkeypatch):
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    _write(Path(capture.download_dir) / "file.bin", b"payload")

    def fail_read(self):
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "read_bytes", fail_read)
    with pytest.raises(DownloadCaptureError, match="Could not read"):
        capture.collect(5.0)
    capture.close()


def test_known_user_download_override_is_restored():
    driver = FakeCDPDriver()
    user_params = {"behavior": "allowAndName", "downloadPath": "/tmp/user-downloads"}
    remember_user_download_behavior(driver, "Browser.setDownloadBehavior", user_params)
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()

    capture.close()

    assert driver.calls[-1] == ("Browser.setDownloadBehavior", user_params)
    assert driver.calls[-1][1] is not user_params


def test_restore_failure_marks_browser_unsafe_and_blocks_future_capture():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    driver.fail_restore = True

    with pytest.raises(DownloadCaptureError, match="Could not restore"):
        capture.close()
    assert driver._flaresolverr_download_capture_unsafe is True

    second = _capture(driver, ControlledClock())
    with pytest.raises(DownloadCaptureError, match="could not be restored safely"):
        second.arm()


def test_encode_binary_round_trip_and_original_length():
    payload = bytes(range(256))
    content, is_binary, headers = encode_captured_download(CapturedDownload("archive.bin", payload))

    assert is_binary is True
    assert base64.b64decode(content) == payload
    assert headers == {"Content-Type": "application/octet-stream", "Content-Length": "256"}


def test_encode_utf8_text_preserves_crlf_and_bom():
    payload = "hello\r\nworld\r\n".encode("utf-8-sig")
    content, is_binary, headers = encode_captured_download(CapturedDownload("notes.txt", payload))

    assert is_binary is False
    assert content == payload.decode("utf-8")
    assert "\r\n" in content
    assert headers["Content-Length"] == str(len(payload))


def test_encode_invalid_utf8_with_text_name_is_binary():
    payload = b"abc\xff\xfe"
    content, is_binary, headers = encode_captured_download(CapturedDownload("notes.txt", payload))

    assert is_binary is True
    assert base64.b64decode(content) == payload
    assert headers["Content-Type"] == "text/plain"
    assert headers["Content-Length"] == str(len(payload))


def test_browser_target_rejection_falls_back_to_page_command():
    class BrowserTargetOnlyDriver(FakeCDPDriver):
        def execute_cdp_cmd(self, method, params):
            self.calls.append((method, dict(params)))
            if method == "Browser.setDownloadBehavior" and params.get("behavior") == "allow":
                raise RuntimeError("Browser domain commands require the browser target")
            if self.fail_restore and params == {"behavior": "default"}:
                raise RuntimeError("browser disconnected")
            return {}

    driver = BrowserTargetOnlyDriver()
    capture = _capture(driver, ControlledClock())

    assert capture.arm() is True
    assert [call[0] for call in driver.calls[:2]] == ["Browser.setDownloadBehavior", "Page.setDownloadBehavior"]
    capture.close()


def test_already_completed_file_is_returned_even_at_deadline():
    driver = FakeCDPDriver()
    clock = ControlledClock()
    capture = _capture(driver, clock)
    capture.arm()
    _write(Path(capture.download_dir) / "done.bin", b"done")

    captured = capture.collect(clock.now)

    assert captured is not None
    assert captured.data == b"done"
    capture.close()


def test_active_capture_blocks_another_capture_until_closed():
    driver = FakeCDPDriver()
    first = _capture(driver, ControlledClock())
    first.arm()

    second = _capture(driver, ControlledClock())
    with pytest.raises(DownloadCaptureError, match="still active"):
        second.arm(lock_timeout=0.01)

    first.close()
    assert second.arm(lock_timeout=0.01) is True
    second.close()


def test_deferred_cleanup_removes_only_capture_directory():
    driver = FakeCDPDriver()
    capture = _capture(driver, ControlledClock())
    capture.arm()
    download_dir = Path(capture.download_dir)
    _write(download_dir / "leftover.bin", b"left")
    capture.close()

    assert not download_dir.exists()
    capture.cleanup_after_driver_teardown(retries=0)
    assert not download_dir.exists()


def test_invalidated_capture_cannot_be_armed_late():
    driver = FakeCDPDriver()
    capture = _capture(driver, ControlledClock())
    capture.invalidate()

    with pytest.raises(DownloadCaptureError, match="expired"):
        capture.arm()
    assert driver.calls == []


def test_failed_close_removal_is_retried_after_driver_teardown(monkeypatch):
    import shutil

    driver = FakeCDPDriver()
    capture = _capture(driver, ControlledClock())
    capture.arm()
    download_dir = Path(capture.download_dir)
    _write(download_dir / "locked.bin", b"locked")
    real_rmtree = shutil.rmtree
    calls = 0

    def fail_first_rmtree(path, ignore_errors=False):
        nonlocal calls
        calls += 1
        if calls > 1:
            real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(shutil, "rmtree", fail_first_rmtree)
    capture.close()
    assert download_dir.exists()
    assert str(download_dir) in driver._flaresolverr_download_deferred_dirs

    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    capture.cleanup_after_driver_teardown(retries=0)
    assert not download_dir.exists()
    assert driver._flaresolverr_download_deferred_dirs == []


def test_base_exception_during_restore_still_releases_cleanup_state():
    driver = FakeCDPDriver()
    capture = _capture(driver, ControlledClock())
    capture.arm()

    class TimeoutInterrupt(BaseException):
        pass

    def interrupt_restore(method, params):
        if params == {"behavior": "default"}:
            raise TimeoutInterrupt("worker timeout")
        return FakeCDPDriver.execute_cdp_cmd(driver, method, params)

    driver.execute_cdp_cmd = interrupt_restore
    try:
        capture.close()
        raise AssertionError("close should re-raise the interrupt")
    except TimeoutInterrupt:
        pass

    assert capture.wait_closed(0) is True
    assert driver._flaresolverr_download_capture_unsafe is True
    assert not Path(capture.download_dir).exists()


def test_operational_setup_failure_attempts_restore_and_remains_reusable():
    class FlakyDriver(FakeCDPDriver):
        def __init__(self):
            super().__init__()
            self.fail_next_allow = True

        def execute_cdp_cmd(self, method, params):
            if self.fail_next_allow and method == "Browser.setDownloadBehavior" and params.get("behavior") == "allow":
                self.fail_next_allow = False
                self.calls.append((method, dict(params)))
                raise RuntimeError("response connection lost")
            return super().execute_cdp_cmd(method, params)

    driver = FlakyDriver()
    capture = _capture(driver, ControlledClock())

    with pytest.raises(DownloadCaptureError, match="Could not enable"):
        capture.arm()

    assert driver.calls[0][1]["behavior"] == "allow"
    assert driver.calls[1] == ("Browser.setDownloadBehavior", {"behavior": "default"})
    assert getattr(driver, "_flaresolverr_download_capture_unsafe", False) is not True

    second = _capture(driver, ControlledClock())
    assert second.arm() is True
    second.close()
