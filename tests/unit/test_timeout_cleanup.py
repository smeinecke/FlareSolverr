"""Timeout cleanup for disposable WebDriver instances."""

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from flaresolverr import flaresolverr_service as service
from flaresolverr import utils
from flaresolverr.backends.selenium_context import SeleniumBrowserContext
from flaresolverr.dtos import V1RequestBase


class FakeProcess:
    def __init__(self, wait_failures: int = 0) -> None:
        self.wait_failures = wait_failures
        self.exited = False
        self.terminated = False
        self.killed = False
        self.wait_calls = []

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.terminated = True
        self.exited = True

    def kill(self):
        self.killed = True
        self.exited = True

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self.wait_failures:
            self.wait_failures -= 1
            raise subprocess.TimeoutExpired("chromedriver", timeout)
        return 0


def _context_with_process(process: FakeProcess) -> SeleniumBrowserContext:
    raw_driver = SimpleNamespace(service=SimpleNamespace(process=process))
    return SeleniumBrowserContext(raw_driver)  # type: ignore[arg-type]


def test_timeout_terminates_wrapped_chromedriver(monkeypatch):
    monkeypatch.setattr(utils, "PLATFORM_VERSION", "posix")
    process = FakeProcess()

    assert service._terminate_disposable_chromedriver(_context_with_process(process)) is True

    assert process.terminated
    assert not process.killed
    assert process.wait_calls == [1]


def test_timeout_escalates_to_kill_when_terminate_does_not_finish(monkeypatch):
    monkeypatch.setattr(utils, "PLATFORM_VERSION", "posix")
    process = FakeProcess(wait_failures=1)

    assert service._terminate_disposable_chromedriver(_context_with_process(process)) is True

    assert process.terminated
    assert process.killed
    assert process.wait_calls == [1]


def test_timeout_cleanup_skips_windows_and_missing_service_process(monkeypatch):
    monkeypatch.setattr(utils, "PLATFORM_VERSION", "nt")
    process = FakeProcess()

    assert service._terminate_disposable_chromedriver(_context_with_process(process)) is False
    assert not process.terminated

    monkeypatch.setattr(utils, "PLATFORM_VERSION", "posix")
    assert service._terminate_disposable_chromedriver(SimpleNamespace()) is False


def test_resolve_timeout_abandons_one_off_driver_before_driver_probes(monkeypatch):
    req = V1RequestBase({"cmd": "request.get", "url": "http://example.com", "maxTimeout": 1000})
    driver = MagicMock()
    calls = []

    monkeypatch.setattr(service, "_create_one_off_driver", lambda *_args: driver)
    monkeypatch.setattr(service, "func_timeout", lambda *_args, **_kwargs: (_ for _ in ()).throw(service.FunctionTimedOut()))
    monkeypatch.setattr(service, "_terminate_disposable_chromedriver", lambda _driver: calls.append("terminate") or True)
    monkeypatch.setattr(service, "_abort_pending_raw_post", lambda _driver: calls.append("abort"))
    monkeypatch.setattr(service, "_failure_details", lambda *_args: calls.append("details") or None)
    monkeypatch.setattr(utils, "_cleanup_orphaned_temp_dirs", lambda: calls.append("cleanup"))
    monkeypatch.setattr(utils, "PLATFORM_VERSION", "posix")

    with pytest.raises(RuntimeError, match="Timeout after 1.0 seconds"):
        service._resolve_challenge(req, "GET")

    assert calls == ["terminate", "abort", "details", "cleanup"]
    driver.quit.assert_called_once_with()


def test_resolve_timeout_keeps_session_driver_alive(monkeypatch):
    req = V1RequestBase({"cmd": "request.get", "url": "http://example.com", "session": "s1", "maxTimeout": 1000})
    driver = MagicMock()
    session = SimpleNamespace(session_id="s1", lock=MagicMock(), driver=driver, enabled_services=None)
    calls = []

    monkeypatch.setattr(service, "_get_session_driver", lambda *_args: (session, True))
    monkeypatch.setattr(service, "get_browser_context", lambda _driver: driver)
    monkeypatch.setattr(service, "func_timeout", lambda *_args, **_kwargs: (_ for _ in ()).throw(service.FunctionTimedOut()))
    monkeypatch.setattr(service, "_terminate_disposable_chromedriver", lambda _driver: calls.append("terminate") or True)
    monkeypatch.setattr(service, "_abort_pending_raw_post", lambda _driver: calls.append("abort"))
    monkeypatch.setattr(service, "_failure_details", lambda *_args: calls.append("details") or None)
    monkeypatch.setattr(utils, "get_config_session_auto_park", lambda: False)

    with pytest.raises(RuntimeError, match="Timeout after 1.0 seconds"):
        service._resolve_challenge(req, "GET")

    assert calls == ["abort", "details"]
    session.lock.release.assert_called_once_with()
    driver.quit.assert_not_called()


def test_successful_request_does_not_abandon_driver(monkeypatch):
    req = V1RequestBase({"cmd": "request.get", "url": "http://example.com"})
    driver = MagicMock()
    calls = []

    monkeypatch.setattr(service, "_create_one_off_driver", lambda *_args: driver)
    monkeypatch.setattr(service, "func_timeout", lambda *_args, **_kwargs: "ok")
    monkeypatch.setattr(service, "_terminate_disposable_chromedriver", lambda _driver: calls.append("terminate") or True)
    monkeypatch.setattr(utils, "_cleanup_orphaned_temp_dirs", lambda: calls.append("cleanup"))
    monkeypatch.setattr(utils, "PLATFORM_VERSION", "posix")

    assert service._resolve_challenge(req, "GET") == "ok"

    assert calls == ["cleanup"]
    driver.quit.assert_called_once_with()
