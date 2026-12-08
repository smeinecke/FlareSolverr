import pytest

pytest.importorskip("func_timeout")
from flaresolverr.dtos import ChallengeResolutionResultT, V1RequestBase
from flaresolverr.flaresolverr_service import _build_challenge_result, _get_download_content


class FakeDriver:
    def __init__(self, current_url="https://example.com/image.jpg", page_source="<html></html>"):
        self._current_url = current_url
        self._page_source = page_source
        self._cookies = [{"name": "test", "value": "cookie"}]
        self._screenshot = "base64screenshot"
        self._calls = []

    @property
    def current_url(self):
        return self._current_url

    @property
    def page_source(self):
        return self._page_source

    def get_cookies(self):
        return self._cookies

    def get_screenshot_as_base64(self):
        return self._screenshot

    def execute_cdp_cmd(self, cmd, params=None):
        self._calls.append(("execute_cdp_cmd", cmd, params))
        return {}

    def execute_script(self, script, *args):
        self._calls.append(("execute_script", script, args))
        return {}


def _make_req(download=False, return_only_cookies=False):
    req = V1RequestBase({"cmd": "request.get", "url": "https://example.com/image.jpg"})
    req.download = download
    req.returnOnlyCookies = return_only_cookies
    req.actions = None
    req.waitInSeconds = None
    req.returnScreenshot = False
    return req


def test_build_challenge_result_without_download_uses_page_source(monkeypatch):
    driver = FakeDriver(page_source="<html><body>hello</body></html>")
    req = _make_req(download=False)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert isinstance(result, ChallengeResolutionResultT)
    assert result.response == "<html><body>hello</body></html>"
    assert result.isBinary is None
    assert result.url == "https://example.com/image.jpg"
    assert len(driver._calls) == 0


def _make_doc_evidence(headers):
    return {
        "url": "https://example.com/",
        "status": 429,
        "headers": headers,
        "mainFrameIdentified": True,
    }


def test_build_challenge_result_flags_vercel_mitigated_document(monkeypatch):
    driver = FakeDriver()
    req = _make_req()
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(
        req,
        driver,
        None,
        doc_evidence=_make_doc_evidence({"x-vercel-mitigated": "challenge"}),
    )

    assert result.challenged is True
    assert result.status == 429


def test_build_challenge_result_flags_cf_mitigated_document(monkeypatch):
    driver = FakeDriver()
    req = _make_req()
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(
        req,
        driver,
        None,
        doc_evidence=_make_doc_evidence({"cf-mitigated": "challenge"}),
    )

    assert result.challenged is True


def test_build_challenge_result_clean_document_not_challenged(monkeypatch):
    driver = FakeDriver()
    req = _make_req()
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(
        req,
        driver,
        None,
        doc_evidence=_make_doc_evidence({"content-type": "text/html"}),
    )

    assert result.challenged is None


def test_build_challenge_result_flags_heray_challenge_body(monkeypatch):
    driver = FakeDriver(page_source='<html><head><title>Security Check</title><script src="/__ray_static/1.js"></script></head></html>')
    req = _make_req()
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert result.challenged is True


def test_build_challenge_result_with_download_cdp_base64(monkeypatch):
    driver = FakeDriver()

    def fake_execute_cdp_cmd(cmd, params=None):
        driver._calls.append(("execute_cdp_cmd", cmd, params))
        if cmd == "Page.enable":
            return {}
        if cmd == "Page.getResourceContent":
            return {"content": "aGVsbG8=", "base64Encoded": True}
        return {}

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    req = _make_req(download=True)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert result.response == "aGVsbG8="
    assert result.isBinary is True
    assert any(c[1] == "Page.getResourceContent" for c in driver._calls)


def test_build_challenge_result_with_download_cdp_text(monkeypatch):
    driver = FakeDriver()

    def fake_execute_cdp_cmd(cmd, params=None):
        driver._calls.append(("execute_cdp_cmd", cmd, params))
        if cmd == "Page.enable":
            return {}
        if cmd == "Page.getResourceContent":
            return {"content": "plain text", "base64Encoded": False}
        return {}

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    req = _make_req(download=True)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert result.response == "plain text"
    assert result.isBinary is False


def test_build_challenge_result_with_download_js_fallback(monkeypatch):
    driver = FakeDriver()

    def fake_execute_cdp_cmd(cmd, params=None):
        driver._calls.append(("execute_cdp_cmd", cmd, params))
        if cmd == "Page.enable":
            return {}
        raise RuntimeError("CDP not available")

    def fake_execute_script(script, *args):
        driver._calls.append(("execute_script", script, args))
        return {
            "dataUrl": "data:image/jpeg;base64,/9j/4AAQ...",
            "type": "image/jpeg",
            "size": 12345,
        }

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    driver.execute_script = fake_execute_script
    req = _make_req(download=True)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert result.response == "/9j/4AAQ..."
    assert result.isBinary is True
    assert result.headers == {"Content-Type": "image/jpeg", "Content-Length": "12345"}


def test_build_challenge_result_with_download_fallback_to_page_source(monkeypatch):
    driver = FakeDriver(page_source="<html><body>fallback</body></html>")

    def fake_execute_cdp_cmd(cmd, params=None):
        raise RuntimeError("CDP not available")

    def fake_execute_script(script, *args):
        raise RuntimeError("JS fetch failed")

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    driver.execute_script = fake_execute_script
    req = _make_req(download=True)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert result.response == "<html><body>fallback</body></html>"
    assert result.isBinary is False


def test_build_challenge_result_return_only_cookies_skips_response(monkeypatch):
    driver = FakeDriver()
    req = _make_req(download=True, return_only_cookies=True)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None)

    assert result.response is None
    assert result.cookies == [{"name": "test", "value": "cookie"}]
    assert len(driver._calls) == 0


def test_get_download_content_cdp_text():
    driver = FakeDriver()

    def fake_execute_cdp_cmd(cmd, params=None):
        driver._calls.append(("execute_cdp_cmd", cmd, params))
        if cmd == "Page.enable":
            return {}
        if cmd == "Page.getResourceContent":
            return {"content": "hello world", "base64Encoded": False}
        return {}

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    content, is_binary, headers = _get_download_content(driver, "https://example.com")

    assert content == "hello world"
    assert is_binary is False
    assert headers is None


def test_get_download_content_js_fetch_text():
    driver = FakeDriver()

    def fake_execute_cdp_cmd(cmd, params=None):
        raise RuntimeError("CDP not available")

    def fake_execute_script(script, *args):
        return {
            "dataUrl": "data:text/plain;base64,aGVsbG8=",
            "type": "text/plain",
            "size": 5,
        }

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    driver.execute_script = fake_execute_script
    content, is_binary, headers = _get_download_content(driver, "https://example.com")

    assert content == "aGVsbG8="
    assert is_binary is False
    assert headers == {"Content-Type": "text/plain", "Content-Length": "5"}


def test_get_download_content_page_source_fallback():
    driver = FakeDriver(page_source="<html></html>")

    def fake_execute_cdp_cmd(cmd, params=None):
        raise RuntimeError("CDP not available")

    def fake_execute_script(script, *args):
        raise RuntimeError("JS fetch failed")

    driver.execute_cdp_cmd = fake_execute_cdp_cmd
    driver.execute_script = fake_execute_script
    content, is_binary, headers = _get_download_content(driver, "https://example.com")

    assert content == "<html></html>"
    assert is_binary is False
    assert headers is None


def test_build_challenge_result_captured_file_overrides_document_and_raw_post(monkeypatch):
    import base64

    from flaresolverr.download_capture import CapturedDownload

    driver = FakeDriver()
    driver._flaresolverr_raw_post_result = {
        "status": 201,
        "headers": {"content-type": "application/json", "x-secret": "raw"},
        "body": '{"raw": true}',
    }
    req = _make_req(download=True)
    req.postDataRaw = '{"x":1}'
    captured = CapturedDownload("report.bin", b"\x00file\xff")

    class Capture:
        def __init__(self):
            self.calls = []

        def collect(self, deadline):
            self.calls.append(deadline)
            return captured

    capture = Capture()
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(
        req,
        driver,
        None,
        doc_evidence=_make_doc_evidence({"content-type": "text/html"}),
        download_capture=capture,
        operation_deadline=123.0,
    )

    assert capture.calls == [123.0]
    assert result.downloadFilename == "report.bin"
    assert result.status is None
    assert result.headers == {"Content-Type": "application/octet-stream", "Content-Length": "6"}
    assert base64.b64decode(result.response) == b"\x00file\xff"
    assert result.isBinary is True
    assert result.url == "https://example.com/image.jpg"
    assert result.cookies == [{"name": "test", "value": "cookie"}]


def test_build_challenge_result_captured_text_preserves_bytes_decoding(monkeypatch):
    from flaresolverr.download_capture import CapturedDownload

    driver = FakeDriver()
    req = _make_req(download=True)
    payload = "héllo\r\n".encode()

    class Capture:
        def collect(self, deadline):
            return CapturedDownload("notes.txt", payload)

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None, download_capture=Capture(), operation_deadline=1.0)

    assert result.response == payload.decode()
    assert "\r\n" in result.response
    assert result.isBinary is False
    assert result.headers["Content-Length"] == str(len(payload))


def test_build_challenge_result_no_captured_file_uses_direct_fallback(monkeypatch):
    driver = FakeDriver()
    req = _make_req(download=True)

    class Capture:
        def collect(self, deadline):
            return None

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service._get_download_content",
        lambda _driver, _url: ("direct-content", False, {"Content-Type": "text/plain"}),
    )

    result = _build_challenge_result(req, driver, None, download_capture=Capture(), operation_deadline=1.0)

    assert result.response == "direct-content"
    assert result.isBinary is False
    assert result.headers == {"Content-Type": "text/plain"}
    assert "downloadFilename" not in result.__dict__


def test_observed_incomplete_download_never_uses_second_fetch(monkeypatch):
    from flaresolverr.download_capture import DownloadCaptureError

    driver = FakeDriver()
    req = _make_req(download=True)

    class Capture:
        def collect(self, deadline):
            raise DownloadCaptureError("browser download did not complete")

    def forbidden_fallback(_driver, _url):
        raise AssertionError("direct fallback must not run after observed download activity")

    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )
    monkeypatch.setattr("flaresolverr.flaresolverr_service._get_download_content", forbidden_fallback)

    with pytest.raises(DownloadCaptureError, match="did not complete"):
        _build_challenge_result(req, driver, None, download_capture=Capture(), operation_deadline=1.0)


def test_build_challenge_result_return_only_cookies_skips_capture(monkeypatch):
    driver = FakeDriver()
    req = _make_req(download=True, return_only_cookies=True)

    class Capture:
        def __init__(self):
            self.called = False

        def collect(self, deadline):
            self.called = True
            raise AssertionError("collect must not run for returnOnlyCookies")

    capture = Capture()
    monkeypatch.setattr(
        "flaresolverr.flaresolverr_service.utils.get_user_agent",
        lambda _driver: "TestUA",
    )

    result = _build_challenge_result(req, driver, None, download_capture=capture, operation_deadline=1.0)

    assert capture.called is False
    assert result.response is None


def test_captured_file_wire_format_distinguishes_null_and_absent(monkeypatch):
    from flaresolverr import utils
    from flaresolverr.download_capture import CapturedDownload
    from flaresolverr.flaresolverr_service import _apply_captured_download_result

    result = ChallengeResolutionResultT({})
    _apply_captured_download_result(result, CapturedDownload("empty.bin", b""))
    envelope = type("Envelope", (), {})()
    envelope.solution = result
    serialized = utils.object_to_dict(envelope)["solution"]

    assert serialized["status"] is None
    assert serialized["downloadFilename"] == "empty.bin"
    assert serialized["headers"]["Content-Length"] == "0"

    ordinary = ChallengeResolutionResultT({})
    ordinary_envelope = type("Envelope", (), {})()
    ordinary_envelope.solution = ordinary
    ordinary_serialized = utils.object_to_dict(ordinary_envelope)["solution"]
    assert "downloadFilename" not in ordinary_serialized
    assert "status" not in ordinary_serialized


def test_evil_logic_arms_after_cookie_bootstrap_and_closes_after_result(monkeypatch):
    from flaresolverr import flaresolverr_service as svc

    events = []

    class Capture:
        def arm(self):
            events.append("arm")
            return True

        def close(self):
            events.append("close")

    def fake_cookies(req, driver, target_url):
        events.append("cookies")

    def fake_navigate(req, driver, method, target_url):
        events.append("navigate")
        return None

    def fake_build(req, driver, token, **kwargs):
        events.append("build")
        assert isinstance(kwargs.get("download_capture"), Capture)
        assert kwargs.get("operation_deadline") == 55.0
        return ChallengeResolutionResultT({})

    driver = FakeDriver()
    driver.title = "Example"
    req = _make_req(download=True)
    monkeypatch.setattr(svc.utils, "get_performance_log", lambda _driver: [])
    monkeypatch.setattr(svc, "_set_request_cookies", fake_cookies)
    monkeypatch.setattr(svc, "_navigate_request", fake_navigate)
    monkeypatch.setattr(svc, "_build_challenge_result", fake_build)
    monkeypatch.setattr(svc, "_raise_if_navigation_error", lambda _driver: None)
    monkeypatch.setattr(svc, "_raise_if_access_denied", lambda _driver, _title: None)
    monkeypatch.setattr(svc.SERVICE_MANAGER, "detect", lambda _driver, _services: None)

    result = svc._evil_logic(req, driver, "GET", [], Capture(), 55.0)

    assert result.status == "ok"
    assert events == ["cookies", "arm", "navigate", "build", "close"]


def test_evil_logic_closes_capture_when_navigation_fails(monkeypatch):
    from flaresolverr import flaresolverr_service as svc

    events = []

    class Capture:
        def arm(self):
            events.append("arm")
            return True

        def close(self):
            events.append("close")

    driver = FakeDriver()
    req = _make_req(download=True)
    monkeypatch.setattr(svc.utils, "get_performance_log", lambda _driver: [])
    monkeypatch.setattr(svc, "_set_request_cookies", lambda *args: events.append("cookies"))
    monkeypatch.setattr(svc, "_navigate_request", lambda *args: (_ for _ in ()).throw(RuntimeError("nav failed")))

    with pytest.raises(RuntimeError, match="nav failed"):
        svc._evil_logic(req, driver, "GET", [], Capture(), 55.0)

    assert events == ["cookies", "arm", "close"]


def test_response_debug_log_omits_captured_file_bytes(monkeypatch, caplog):
    import logging

    from flaresolverr import flaresolverr_service as svc
    from flaresolverr.dtos import V1ResponseBase

    secret_payload = "SECRET-DOWNLOAD-BYTES"
    response = V1ResponseBase({})
    response.status = "ok"
    response.message = ""
    response.solution = ChallengeResolutionResultT({})
    response.solution.response = secret_payload
    response.solution.downloadFilename = "secret.txt"

    monkeypatch.setattr(svc, "_controller_v1_handler", lambda req: response)
    monkeypatch.setattr(svc.utils, "get_flaresolverr_version", lambda: "test")
    caplog.set_level(logging.DEBUG, logger="flaresolverr.flaresolverr_service")

    req = V1RequestBase({"cmd": "sessions.click", "session": "s1", "selector": "//a", "download": True})
    result = svc.controller_v1_endpoint(req)

    assert result is response
    assert secret_payload not in caplog.text
    assert "<captured download 'secret.txt' omitted>" in caplog.text
