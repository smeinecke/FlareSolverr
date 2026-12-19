"""Unit tests for session interaction command handlers in flaresolverr_service."""

from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from flaresolverr.dtos import V1RequestBase
from flaresolverr import sessions
from flaresolverr import utils
from flaresolverr import flaresolverr_service as svc


class _FakeSession:
    """Minimal fake session for command handler tests."""

    def __init__(self, driver):
        self.driver = driver
        self.session_id = "fake-id"
        self.created_at = datetime.now()
        self.stealth_mode = "off"
        self.enabled_services = ["cloudflare"]
        self.request_count = 0
        self.lock = MagicMock()
        self.last_used_at = datetime.now()
        self.max_runtime = None
        self.idle_timeout = sessions.utils.get_config_session_idle_timeout()

    def touch(self):
        self.last_used_at = datetime.now()


def _make_session_driver(return_values=None, **kwargs):
    """Create a MagicMock driver with common session-test defaults."""
    driver = MagicMock()
    driver.current_url = "https://example.com"
    for k, v in kwargs.items():
        setattr(driver, k, v)
    if return_values:
        for method, ret in return_values.items():
            getattr(driver, method).return_value = ret
    return driver


def _register_session(storage, driver, sid="s1"):
    """Register a fake session with the given driver in storage."""
    storage.sessions[sid] = _FakeSession(driver)


@pytest.fixture(autouse=True)
def _patch_sessions_storage(monkeypatch):
    """Replace the global SESSIONS_STORAGE with a fresh in-memory storage."""
    fresh = sessions.SessionsStorage()
    monkeypatch.setattr(svc, "SESSIONS_STORAGE", fresh)
    return fresh


class TestSessionsGet:
    def test_get_returns_url_title_cookies(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Test Page",
            page_source="<html><body>hi</body></html>",
            return_values={"get_cookies": [{"name": "x", "value": "y"}], "execute_script": "Mozilla/5.0"},
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.get", "session": "s1"})
        res = svc._cmd_sessions_get(req)

        assert res.status == "ok"
        assert res.message == "Session info retrieved successfully."
        assert res.solution.url == "https://example.com"
        assert res.solution.title == "Test Page"
        assert res.solution.response == "<html><body>hi</body></html>"
        assert res.solution.cookies == [{"name": "x", "value": "y"}]
        assert res.solution.userAgent == "Mozilla/5.0"

    def test_get_missing_session_raises(self):
        req = V1RequestBase({"cmd": "sessions.get", "session": "missing"})
        with pytest.raises(Exception, match="doesn't exist"):
            svc._cmd_sessions_get(req)

    def test_get_no_session_param_raises(self):
        req = V1RequestBase({"cmd": "sessions.get"})
        with pytest.raises(Exception, match="'session' is mandatory"):
            svc._cmd_sessions_get(req)

    def test_get_gracefully_handles_page_source_exception(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Title",
            page_source="<html></html>",
            return_values={"get_cookies": []},
            execute_script=Exception("boom"),
        )
        _register_session(_patch_sessions_storage, driver, "s2")

        req = V1RequestBase({"cmd": "sessions.get", "session": "s2"})
        res = svc._cmd_sessions_get(req)

        assert res.status == "ok"
        assert res.solution.userAgent is None

    def test_get_unwraps_json_viewer(self, _patch_sessions_storage):
        # Chrome wraps JSON responses in a viewer page: sessions.get must hand
        # back the document text, not the viewer markup (issue #253).
        viewer = (
            '<html><head><meta charset="utf-8"></head><body><pre>{"ok": true}'
            '</pre><div class="json-formatter-container"></div></body></html>'
        )
        driver = _make_session_driver(title="", page_source=viewer)

        def exec_script(script, *args):
            if script is utils._VIEWER_PROBE_SCRIPT:
                return {"contentType": "application/json", "kind": "pre", "text": '{"ok": true}'}
            if "navigator.userAgent" in script:
                return "Mozilla/5.0"
            return None

        driver.execute_script = exec_script
        driver.get_cookies = lambda: []
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.get", "session": "s1"})
        res = svc._cmd_sessions_get(req)

        assert res.status == "ok"
        assert res.solution.response == '{"ok": true}'
        # sessions.get must not drain the performance log for the unwrap.
        driver.get_log.assert_not_called()

    def test_get_keeps_html_page_source(self, _patch_sessions_storage):
        # The observed document.contentType vetoes unwrapping for real pages.
        page = '<html><head></head><body><pre>code</pre><p>hi</p></body></html>'
        driver = _make_session_driver(title="t", page_source=page, return_values={"get_cookies": []})

        def exec_script(script, *args):
            if script is utils._VIEWER_PROBE_SCRIPT:
                return {"contentType": "text/html", "kind": None, "text": None}
            return None

        driver.execute_script = exec_script
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.get", "session": "s1"})
        res = svc._cmd_sessions_get(req)

        assert res.solution.response == page

    def test_get_probe_failure_keeps_source(self, _patch_sessions_storage):
        viewer = '<html><head></head><body><pre>{"a":1}</pre></body></html>'
        driver = _make_session_driver(title="t", page_source=viewer, return_values={"get_cookies": []})

        def exec_script(script, *args):
            if script is utils._VIEWER_PROBE_SCRIPT:
                raise RuntimeError("execution context destroyed")
            return None

        driver.execute_script = exec_script
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.get", "session": "s1"})
        res = svc._cmd_sessions_get(req)

        assert res.solution.response == viewer


class TestSessionsEval:
    def test_eval_executes_script(self, _patch_sessions_storage):
        driver = _make_session_driver(
            return_values={"execute_script": "script result", "get_cookies": []},
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.eval", "session": "s1", "script": "return 42"})
        res = svc._cmd_sessions_eval(req)

        assert res.status == "ok"
        assert res.message == "Script executed successfully."
        assert res.solution.evalResult == "script result"
        driver.execute_script.assert_called_once_with("return 42")

    def test_eval_missing_script_raises(self, _patch_sessions_storage):
        driver = _make_session_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.eval", "session": "s1"})
        with pytest.raises(Exception, match="'script' is mandatory"):
            svc._cmd_sessions_eval(req)

    def test_eval_script_error_raises(self, _patch_sessions_storage):
        driver = _make_session_driver(execute_script=Exception("JS error"))
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.eval", "session": "s1", "script": "bad"})
        with pytest.raises(Exception, match="Error executing script"):
            svc._cmd_sessions_eval(req)


class TestSessionsNetwork:
    def test_network_returns_logs(self, _patch_sessions_storage):
        driver = _make_session_driver(
            return_values={
                "get_log": [
                    {"message": '{"message": {"method": "Network.requestWillBeSent", "params": {}}}'},
                    {"message": '{"message": {"method": "Network.responseReceived", "params": {}}}'},
                ]
            },
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.network", "session": "s1"})
        res = svc._cmd_sessions_network(req)

        assert res.status == "ok"
        assert "2" in res.message
        assert isinstance(res.solution.networkLogs, list)
        assert len(res.solution.networkLogs) == 2
        assert res.solution.networkLogs[0]["method"] == "Network.requestWillBeSent"

    def test_network_missing_session_raises(self):
        req = V1RequestBase({"cmd": "sessions.network", "session": "missing"})
        with pytest.raises(Exception, match="doesn't exist"):
            svc._cmd_sessions_network(req)


class TestSessionsClick:
    def test_click_element(self, _patch_sessions_storage):
        element = MagicMock()
        element.is_displayed.return_value = True
        element.get_attribute.return_value = None

        driver = _make_session_driver(return_values={"find_element": element, "get_cookies": []})
        _register_session(_patch_sessions_storage, driver)

        with patch.object(svc, "_human_like_click") as mock_hlc:
            req = V1RequestBase({"cmd": "sessions.click", "session": "s1", "selector": "//button"})
            res = svc._cmd_sessions_click(req)

        assert res.status == "ok"
        assert res.message == "Element clicked successfully."
        mock_hlc.assert_called_once_with(driver, element)

    def test_click_not_displayed_raises(self, _patch_sessions_storage):
        element = MagicMock()
        element.is_displayed.return_value = False

        driver = _make_session_driver(return_values={"find_element": element})
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.click", "session": "s1", "selector": "//button"})
        with pytest.raises(Exception, match="not displayed"):
            svc._cmd_sessions_click(req)

    def test_click_disabled_raises(self, _patch_sessions_storage):
        element = MagicMock()
        element.is_displayed.return_value = True
        element.get_attribute.return_value = "disabled"

        driver = _make_session_driver(return_values={"find_element": element})
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.click", "session": "s1", "selector": "//button"})
        with pytest.raises(Exception, match="disabled"):
            svc._cmd_sessions_click(req)

    def test_click_missing_selector_raises(self, _patch_sessions_storage):
        driver = _make_session_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.click", "session": "s1"})
        with pytest.raises(Exception, match="'selector' is mandatory"):
            svc._cmd_sessions_click(req)


class TestSessionsClear:
    def test_clear_success(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Blank",
            return_values={"get_cookies": []},
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.clear", "session": "s1"})
        with patch.object(svc, "_clear_session_context") as mock_clear:
            res = svc._cmd_sessions_clear(req)

        assert res.status == "ok"
        assert res.message == "Session context cleared successfully."
        mock_clear.assert_called_once_with(driver)

    def test_clear_missing_session_raises(self):
        req = V1RequestBase({"cmd": "sessions.clear", "session": "missing"})
        with pytest.raises(Exception, match="doesn't exist"):
            svc._cmd_sessions_clear(req)

    def test_clear_no_session_param_raises(self):
        req = V1RequestBase({"cmd": "sessions.clear"})
        with pytest.raises(Exception, match="'session' is mandatory"):
            svc._cmd_sessions_clear(req)

    def test_clear_context_error_raises(self, _patch_sessions_storage):
        driver = _make_session_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.clear", "session": "s1"})
        with patch.object(svc, "_clear_session_context", side_effect=Exception("clear failed")):
            with pytest.raises(Exception, match="Error clearing session context"):
                svc._cmd_sessions_clear(req)


class TestSessionsAction:
    def test_action_executes_actions(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Action Page",
            return_values={"get_cookies": []},
        )
        _register_session(_patch_sessions_storage, driver)

        actions = [{"type": "wait", "seconds": 0.5}]
        with patch.object(svc, "_execute_actions") as mock_exec:
            req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": actions})
            res = svc._cmd_sessions_action(req)

        assert res.status == "ok"
        assert res.message == "Actions executed successfully."
        mock_exec.assert_called_once_with(driver, actions)

    def test_action_missing_actions_raises(self, _patch_sessions_storage):
        driver = _make_session_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.action", "session": "s1"})
        with pytest.raises(Exception, match="'actions' is mandatory"):
            svc._cmd_sessions_action(req)

    def test_action_eval_returns_result(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Page",
            return_values={"execute_script": "token123", "get_cookies": []},
        )
        _register_session(_patch_sessions_storage, driver)

        actions = [{"type": "eval", "script": "return localStorage.getItem('key')"}]
        req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": actions})
        res = svc._cmd_sessions_action(req)

        assert res.status == "ok"
        assert res.solution.evalResult == "token123"
        driver.execute_script.assert_called_once_with("return localStorage.getItem('key')")

    def test_action_eval_multiple_returns_list(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Page",
            return_values={"get_cookies": [], "execute_script": ["a", "b"]},
        )
        driver.execute_script.side_effect = ["a", "b"]
        _register_session(_patch_sessions_storage, driver)

        actions = [
            {"type": "eval", "script": "return 1"},
            {"type": "wait", "seconds": 0.1},
            {"type": "eval", "script": "return 2"},
        ]
        req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": actions})
        res = svc._cmd_sessions_action(req)

        assert res.status == "ok"
        assert res.solution.evalResult == ["a", "b"]

    def test_action_eval_error_raises(self, _patch_sessions_storage):
        driver = _make_session_driver(execute_script=Exception("JS error"))
        _register_session(_patch_sessions_storage, driver)

        actions = [{"type": "eval", "script": "bad"}]
        req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": actions})
        with pytest.raises(Exception, match="Error executing eval action"):
            svc._cmd_sessions_action(req)


class TestSessionsScreenshot:
    def test_screenshot_returns_base64(self, _patch_sessions_storage):
        driver = _make_session_driver(
            title="Page",
            return_values={"get_screenshot_as_base64": "aGVsbG8="},
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.screenshot", "session": "s1"})
        res = svc._cmd_sessions_screenshot(req)

        assert res.status == "ok"
        assert res.message == "Screenshot captured successfully."
        assert res.solution.screenshot == "aGVsbG8="
        assert res.solution.url == "https://example.com"

    def test_screenshot_missing_session_raises(self):
        req = V1RequestBase({"cmd": "sessions.screenshot", "session": "missing"})
        with pytest.raises(Exception, match="doesn't exist"):
            svc._cmd_sessions_screenshot(req)

    def test_screenshot_error_raises(self, _patch_sessions_storage):
        driver = _make_session_driver()
        driver.get_screenshot_as_base64.side_effect = Exception("screenshot failed")
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.screenshot", "session": "s1"})
        with pytest.raises(Exception, match="Error capturing screenshot"):
            svc._cmd_sessions_screenshot(req)


class TestSessionsCdp:
    def test_cdp_executes_command(self, _patch_sessions_storage):
        driver = _make_session_driver(
            return_values={"execute_cdp_cmd": {"result": {"value": "ok"}}},
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase(
            {
                "cmd": "sessions.cdp",
                "session": "s1",
                "cdp": {
                    "cmd": "Runtime.evaluate",
                    "params": {"expression": "1+1"},
                },
            }
        )
        res = svc._cmd_sessions_cdp(req)

        assert res.status == "ok"
        assert res.message == "CDP command executed successfully."
        assert res.solution.evalResult == {"result": {"value": "ok"}}
        driver.execute_cdp_cmd.assert_called_once_with("Runtime.evaluate", {"expression": "1+1"})

    def test_cdp_without_params(self, _patch_sessions_storage):
        driver = _make_session_driver(return_values={"execute_cdp_cmd": {}})
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.cdp", "session": "s1", "cdp": {"cmd": "Runtime.enable"}})
        res = svc._cmd_sessions_cdp(req)

        assert res.status == "ok"
        driver.execute_cdp_cmd.assert_called_once_with("Runtime.enable", {})

    def test_cdp_missing_session_raises(self):
        req = V1RequestBase({"cmd": "sessions.cdp", "session": "missing", "cdp": {"cmd": "Runtime.enable"}})
        with pytest.raises(Exception, match="doesn't exist"):
            svc._cmd_sessions_cdp(req)

    def test_cdp_missing_cmd_raises(self, _patch_sessions_storage):
        driver = _make_session_driver(execute_cdp_cmd=Exception("invalid command name"))
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.cdp", "session": "s1"})
        with pytest.raises(Exception, match="'cdp.cmd' is mandatory"):
            svc._cmd_sessions_cdp(req)

    def test_cdp_command_error_raises(self, _patch_sessions_storage):
        driver = _make_session_driver(execute_cdp_cmd=Exception("invalid command"))
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.cdp", "session": "s1", "cdp": {"cmd": "Bad.command"}})
        with pytest.raises(Exception, match="Error executing CDP command"):
            svc._cmd_sessions_cdp(req)


class TestSessionsFetch:
    def _fetch_driver(self, fetch_result=None, current_url="https://example.com/app"):
        driver = _make_session_driver()
        driver.current_url = current_url
        driver.execute_script.return_value = fetch_result or {
            "status": 200,
            "statusText": "OK",
            "headers": {"content-type": "application/json"},
            "body": '{"ok": true}',
            "redirected": False,
            "url": "https://example.com/api",
        }
        return driver

    def test_fetch_same_origin_success(self, _patch_sessions_storage):
        driver = self._fetch_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api", "method": "POST", "body": "a=1"})
        res = svc._cmd_sessions_fetch(req)

        assert res.status == "ok"
        assert res.solution.status == 200
        assert res.solution.response == '{"ok": true}'
        assert res.solution.challenged is False
        # Same-origin relative URL resolved against the page origin.
        script, fetch_url, method, headers, body, timeout_ms, same_origin = driver.execute_script.call_args[0]
        assert fetch_url == "https://example.com/api"
        assert method == "POST"
        assert body == "a=1"
        # mode:'same-origin' prevents a cross-origin redirect from being
        # followed at all — the body never reaches another origin.
        assert "opts.mode = 'same-origin'" in script
        assert same_origin is True

    def test_fetch_challenged_response_flagged(self, _patch_sessions_storage):
        driver = self._fetch_driver(
            {
                "status": 403,
                "statusText": "Forbidden",
                "headers": {"cf-mitigated": "challenge", "cf-ray": "abc-FRA"},
                "body": "<html><title>Just a moment...</title></html>",
                "redirected": False,
                "url": "https://example.com/api",
            }
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "https://example.com/api"})
        res = svc._cmd_sessions_fetch(req)

        assert res.status == "ok"
        assert res.solution.status == 403
        assert res.solution.challenged is True
        assert res.solution.headers["cf-mitigated"] == "challenge"

    def test_fetch_cross_origin_rejected(self, _patch_sessions_storage):
        driver = self._fetch_driver(current_url="https://example.com/app")
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "https://other.example.com/api"})
        with pytest.raises(Exception, match="same-origin"):
            svc._cmd_sessions_fetch(req)

    def test_fetch_missing_session_raises(self):
        req = V1RequestBase({"cmd": "sessions.fetch", "url": "https://example.com/api"})
        with pytest.raises(Exception, match="'session' is mandatory"):
            svc._cmd_sessions_fetch(req)

    def test_fetch_missing_url_raises(self, _patch_sessions_storage):
        driver = self._fetch_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1"})
        with pytest.raises(Exception, match="'url' is mandatory"):
            svc._cmd_sessions_fetch(req)

    def test_fetch_get_with_body_rejected(self, _patch_sessions_storage):
        driver = self._fetch_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api", "body": "x"})
        with pytest.raises(Exception, match="Cannot send a body"):
            svc._cmd_sessions_fetch(req)

    def test_fetch_network_error_raises(self, _patch_sessions_storage):
        driver = self._fetch_driver({"error": "AbortError: The operation was aborted"})
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api"})
        with pytest.raises(Exception, match="sessions.fetch failed"):
            svc._cmd_sessions_fetch(req)

    def test_fetch_cross_origin_redirect_allowed_when_opted_in(self, _patch_sessions_storage):
        driver = self._fetch_driver(
            {
                "status": 200,
                "statusText": "OK",
                "headers": {},
                "body": "ok",
                "redirected": True,
                "url": "https://cdn.example.net/api",
            }
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api", "allowCrossOriginRedirect": True})
        res = svc._cmd_sessions_fetch(req)

        assert res.status == "ok"
        assert res.solution.evalResult["url"] == "https://cdn.example.net/api"
        assert res.solution.evalResult["crossOriginRedirect"] is True
        # CORS mode — the same-origin restriction is not applied to fetch().
        assert driver.execute_script.call_args[0][6] is False

    def test_fetch_cross_origin_redirect_rejected(self, _patch_sessions_storage):
        driver = self._fetch_driver(
            {
                "status": 200,
                "statusText": "OK",
                "headers": {},
                "body": "ok",
                "redirected": True,
                "url": "https://evil.example.net/api",
            }
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api"})
        with pytest.raises(Exception, match="redirected to a different origin"):
            svc._cmd_sessions_fetch(req)

    def test_fetch_same_origin_redirect_allowed(self, _patch_sessions_storage):
        driver = self._fetch_driver(
            {
                "status": 200,
                "statusText": "OK",
                "headers": {},
                "body": "ok",
                "redirected": True,
                "url": "https://example.com/api/v2",
            }
        )
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api"})
        res = svc._cmd_sessions_fetch(req)
        assert res.status == "ok"
        assert res.solution.evalResult["url"] == "https://example.com/api/v2"

    def test_fetch_updates_session_activity(self, _patch_sessions_storage):
        driver = self._fetch_driver()
        _register_session(_patch_sessions_storage, driver)
        session = _patch_sessions_storage.sessions["s1"]

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api"})
        svc._cmd_sessions_fetch(req)

        assert session.request_count == 1

    def test_fetch_aligns_script_timeout(self, _patch_sessions_storage):
        driver = self._fetch_driver()
        _register_session(_patch_sessions_storage, driver)

        req = V1RequestBase({"cmd": "sessions.fetch", "session": "s1", "url": "/api", "timeoutMs": 90000})
        svc._cmd_sessions_fetch(req)

        calls = [c[0][0] for c in driver.set_script_timeout.call_args_list]
        assert calls[0] == 100.0  # 90s + 10s margin
        assert calls[-1] == 30  # restored to the WebDriver default


class FakeDownloadCapture:
    """Controllable capture double for session-command wiring tests."""

    next_download = None
    instances = []

    def __init__(self, driver):
        self.driver = driver
        self.events = ["init"]
        self.deadline = None
        FakeDownloadCapture.instances.append(self)

    def arm(self):
        self.events.append("arm")
        return True

    def collect(self, deadline):
        self.events.append("collect")
        self.deadline = deadline
        download = FakeDownloadCapture.next_download
        if isinstance(download, BaseException):
            raise download
        return download

    def close(self):
        self.events.append("close")

    def wait_closed(self, timeout):
        return True


@pytest.fixture
def fake_download_capture(monkeypatch):
    from flaresolverr.download_capture import CapturedDownload

    FakeDownloadCapture.next_download = CapturedDownload("report.bin", b"file-bytes")
    FakeDownloadCapture.instances = []
    monkeypatch.setattr(svc, "BrowserDownloadCapture", FakeDownloadCapture)
    return FakeDownloadCapture


class TestSessionDownloadCapture:
    def test_click_download_returns_file_and_normal_fields(self, _patch_sessions_storage, fake_download_capture):
        element = MagicMock()
        element.is_displayed.return_value = True
        element.get_attribute.return_value = None
        driver = _make_session_driver(return_values={"find_element": element, "get_cookies": [{"name": "sid", "value": "1"}]})
        _register_session(_patch_sessions_storage, driver)

        with patch.object(svc, "_human_like_click"):
            req = V1RequestBase(
                {
                    "cmd": "sessions.click",
                    "session": "s1",
                    "selector": "//a[@id='download']",
                    "download": True,
                    "maxTimeout": 5000,
                }
            )
            res = svc._cmd_sessions_click(req)

        assert res.status == "ok"
        assert res.solution.response == "ZmlsZS1ieXRlcw=="
        assert res.solution.isBinary is True
        assert res.solution.downloadFilename == "report.bin"
        assert res.solution.status is None
        assert res.solution.headers == {"Content-Type": "application/octet-stream", "Content-Length": "10"}
        assert res.solution.url == "https://example.com"
        assert res.solution.cookies == [{"name": "sid", "value": "1"}]
        capture = fake_download_capture.instances[0]
        assert capture.events == ["init", "arm", "collect", "close"]
        assert capture.deadline is not None

    def test_click_without_download_does_not_create_capture(self, _patch_sessions_storage, fake_download_capture):
        element = MagicMock()
        element.is_displayed.return_value = True
        element.get_attribute.return_value = None
        driver = _make_session_driver(return_values={"find_element": element, "get_cookies": []})
        _register_session(_patch_sessions_storage, driver)

        with patch.object(svc, "_human_like_click"):
            req = V1RequestBase({"cmd": "sessions.click", "session": "s1", "selector": "//button"})
            res = svc._cmd_sessions_click(req)

        assert res.status == "ok"
        assert fake_download_capture.instances == []
        assert "downloadFilename" not in svc.utils.object_to_dict(res)["solution"]

    def test_action_download_preserves_eval_result(self, _patch_sessions_storage, fake_download_capture):
        driver = _make_session_driver(title="Page", return_values={"get_cookies": []})
        _register_session(_patch_sessions_storage, driver)
        actions = [{"type": "click", "selector": "//a"}, {"type": "eval", "script": "return 7"}]

        with patch.object(svc, "_execute_actions", return_value=[None, 7]) as mock_exec:
            req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": actions, "download": True})
            res = svc._cmd_sessions_action(req)

        assert res.status == "ok"
        assert res.solution.evalResult == 7
        assert res.solution.downloadFilename == "report.bin"
        assert res.solution.status is None
        assert res.solution.response == "ZmlsZS1ieXRlcw=="
        mock_exec.assert_called_once_with(driver, actions)
        assert fake_download_capture.instances[0].events == ["init", "arm", "collect", "close"]

    def test_action_error_restores_capture_and_skips_collect(self, _patch_sessions_storage, fake_download_capture):
        driver = _make_session_driver(return_values={"get_cookies": []})
        _register_session(_patch_sessions_storage, driver)
        actions = [{"type": "eval", "script": "bad"}]

        with patch.object(svc, "_execute_actions", side_effect=RuntimeError("action failed")):
            req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": actions, "download": True})
            with pytest.raises(Exception, match="Error executing actions"):
                svc._cmd_sessions_action(req)

        assert fake_download_capture.instances[0].events == ["init", "arm", "close"]

    def test_action_without_file_returns_ordinary_result(self, _patch_sessions_storage, fake_download_capture):
        fake_download_capture.next_download = None
        driver = _make_session_driver(title="Page", return_values={"get_cookies": []})
        _register_session(_patch_sessions_storage, driver)

        with patch.object(svc, "_execute_actions", return_value=[]):
            req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": [{"type": "wait", "seconds": 0}], "download": True})
            res = svc._cmd_sessions_action(req)

        assert res.status == "ok"
        assert res.solution.response is None
        assert "downloadFilename" not in svc.utils.object_to_dict(res)["solution"]
        assert fake_download_capture.instances[0].events == ["init", "arm", "collect", "close"]

    def test_action_incomplete_download_is_hard_error_not_ordinary_result(self, _patch_sessions_storage, fake_download_capture):
        from flaresolverr.download_capture import DownloadCaptureError

        fake_download_capture.next_download = DownloadCaptureError("did not complete")
        driver = _make_session_driver(return_values={"get_cookies": []})
        _register_session(_patch_sessions_storage, driver)

        with patch.object(svc, "_execute_actions", return_value=[]):
            req = V1RequestBase({"cmd": "sessions.action", "session": "s1", "actions": [{"type": "wait", "seconds": 0}], "download": True})
            with pytest.raises(DownloadCaptureError, match="did not complete"):
                svc._cmd_sessions_action(req)

    def test_cdp_download_override_is_tracked(self, _patch_sessions_storage):
        driver = _make_session_driver(return_values={"execute_cdp_cmd": {}})
        _register_session(_patch_sessions_storage, driver)
        params = {"behavior": "deny"}

        with patch.object(svc, "remember_user_download_behavior") as mock_remember:
            req = V1RequestBase(
                {
                    "cmd": "sessions.cdp",
                    "session": "s1",
                    "cdp": {"cmd": "Browser.setDownloadBehavior", "params": params},
                }
            )
            res = svc._cmd_sessions_cdp(req)

        assert res.status == "ok"
        mock_remember.assert_called_once_with(driver, "Browser.setDownloadBehavior", params)
