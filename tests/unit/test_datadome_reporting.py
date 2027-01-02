"""Unit tests for opt-in passive DataDome response reporting."""

from unittest.mock import MagicMock

from flaresolverr import flaresolverr_service as service
from flaresolverr.dtos import ChallengeResolutionResultT, ChallengeResolutionT, V1RequestBase
from flaresolverr.services.datadome import MAX_HTML_PARSE_CHARS, looks_like_datadome_response

DATADOME_CAPTCHA_HTML = '<html><body data-dd-response-page="captcha"><main>challenge</main></body></html>'
DATADOME_HARD_BLOCK_HTML = '<html><body data-dd-response-page="hard-block"><main>denied</main></body></html>'
DATADOME_IFRAME_HTML = '<html><body><iframe src="https://geo.captcha-delivery.com/interstitial/"></iframe></body></html>'
DATADOME_FORM_HTML = '<html><body><form action="//dd.prod.captcha-delivery.com/check"></form></body></html>'
DATADOME_STUB_HTML = (
    '<html><head><title>www.example.com</title><style>@keyframes dd-fade { to { opacity: 1; } }</style></head><body><div id="cmsg"></div></body></html>'
)
CLEAN_HTML = "<html><head><title>Example</title></head><body><main>application response</main></body></html>"


class ReportDriver:
    def __init__(self, page_source=CLEAN_HTML, current_url="https://example.com/"):
        self._page_source = page_source
        self.current_url = current_url
        self.title = "Example"
        self.page_source_reads = 0
        self.scripts = []

    @property
    def page_source(self):
        self.page_source_reads += 1
        return self._page_source

    def execute_script(self, script, *args):
        self.scripts.append(script)
        if script == "set challenge document":
            self._page_source = DATADOME_IFRAME_HTML
        if "navigator.userAgent" in script:
            return "Mozilla/5.0 (Test)"
        return None

    def get_cookies(self):
        return [{"name": "app", "value": "cookie"}]


def _request(**kwargs):
    base = {"cmd": "request.get", "url": "https://www.example.com/target"}
    base.update(kwargs)
    return V1RequestBase(base)


def _doc_evidence(status=200, headers=None):
    return {
        "status": status,
        "headers": {"content-type": "text/html", **(headers or {})},
        "mainFrameIdentified": True,
    }


def _build_result(req, driver, report=None, doc_evidence=None):
    return service._build_challenge_result(
        req,
        driver,
        None,
        doc_evidence=_doc_evidence() if doc_evidence is None else doc_evidence,
        datadome_report=report,
    )


class TestDataDomeClassifier:
    def test_response_page_markers(self):
        assert looks_like_datadome_response(DATADOME_CAPTCHA_HTML, content_type="text/html")
        assert looks_like_datadome_response(DATADOME_HARD_BLOCK_HTML, content_type="application/xhtml+xml")

    def test_iframe_and_form_hosts(self):
        assert looks_like_datadome_response(DATADOME_IFRAME_HTML)
        assert looks_like_datadome_response(DATADOME_FORM_HTML)
        assert looks_like_datadome_response('<html><body><iframe src="https://captcha-delivery.com/interstitial/"></iframe></body></html>')
        assert not looks_like_datadome_response('<html><body><iframe src="https://notcaptcha-delivery.com/interstitial/"></iframe></body></html>')
        assert not looks_like_datadome_response('<html><body><form action="javascript:https://geo.captcha-delivery.com/x"></form></body></html>')

    def test_interstitial_stub_requires_all_parts(self):
        assert looks_like_datadome_response(DATADOME_STUB_HTML, request_url="https://example.com/")
        assert looks_like_datadome_response(DATADOME_STUB_HTML, final_url="https://www.example.com/final")
        assert not looks_like_datadome_response(DATADOME_STUB_HTML)
        assert not looks_like_datadome_response(DATADOME_STUB_HTML, request_url="https://other.example/")
        no_animation = DATADOME_STUB_HTML.replace("@keyframes dd-fade { to { opacity: 1; } }", "")
        assert not looks_like_datadome_response(no_animation, request_url="https://example.com/")
        no_cmsg = DATADOME_STUB_HTML.replace('id="cmsg"', 'id="other"')
        assert not looks_like_datadome_response(no_cmsg, request_url="https://example.com/")

    def test_conservative_rejections(self):
        assert not looks_like_datadome_response(CLEAN_HTML)
        assert not looks_like_datadome_response("DataDome protected this page")
        assert not looks_like_datadome_response('{"body":"<body data-dd-response-page=\\"captcha\\">"}', content_type="application/json")
        assert not looks_like_datadome_response("<html><body><!-- <body data-dd-response-page='captcha'> --></body></html>")
        assert not looks_like_datadome_response("<html><body>&lt;iframe src='https://geo.captcha-delivery.com/x'&gt;</body></html>")
        assert not looks_like_datadome_response('<html><body><script src="https://geo.captcha-delivery.com/dd.js"></script></body></html>')
        assert not looks_like_datadome_response('<html><body data-dd-response-page="device-check"></body></html>')
        assert not looks_like_datadome_response("<iframe src='https://geo.captcha-delivery.com/x'></iframe>")
        assert not looks_like_datadome_response(DATADOME_CAPTCHA_HTML, content_type="text/plain")
        assert not looks_like_datadome_response(DATADOME_CAPTCHA_HTML, content_type="application/json")
        assert not looks_like_datadome_response(b"<html><body data-dd-response-page='captcha'></body></html>")

    def test_parse_bound(self):
        body = "<html><body>" + ("x" * MAX_HTML_PARSE_CHARS) + '<iframe src="https://geo.captcha-delivery.com/x"></iframe></body></html>'
        assert not looks_like_datadome_response(body)


class TestDataDomeResponseClassification:
    def test_document_response_flagged_only_when_report_enabled(self):
        req = _request()
        enabled = {"matched": False}
        result = _build_result(req, ReportDriver(DATADOME_CAPTCHA_HTML), enabled)
        assert result.challenged is True
        assert enabled["matched"] is True
        assert result.status == 200
        assert result.response == DATADOME_CAPTCHA_HTML

        disabled = {"matched": False}
        result = _build_result(req, ReportDriver(DATADOME_CAPTCHA_HTML), None)
        assert result.challenged is None
        assert disabled["matched"] is False

    def test_raw_post_uses_xhr_body_not_later_document(self):
        driver = ReportDriver(CLEAN_HTML)
        driver._flaresolverr_raw_post_result = {
            "status": 403,
            "headers": "content-type: text/html\r\n",
            "body": DATADOME_IFRAME_HTML,
        }
        req = _request(cmd="request.post", postDataRaw="x=1")
        report = {"matched": False}
        result = _build_result(req, driver, report)
        assert result.status == 403
        assert result.response == DATADOME_IFRAME_HTML
        assert result.challenged is True
        assert report["matched"] is True

    def test_raw_post_challenge_document_does_not_replace_clean_xhr_evidence(self):
        driver = ReportDriver(DATADOME_CAPTCHA_HTML)
        driver._flaresolverr_raw_post_result = {
            "status": 200,
            "headers": "content-type: application/json\r\n",
            "body": '{"ok":true}',
        }
        req = _request(cmd="request.post", postDataRaw="x=1")
        report = {"matched": False}
        result = _build_result(req, driver, report)
        assert result.status == 200
        assert result.response == '{"ok":true}'
        assert result.challenged is None
        assert report["matched"] is False

    def test_raw_post_stub_matches_final_url_host_after_cross_host_redirect(self):
        stub = DATADOME_STUB_HTML.replace("www.example.com", "b.example")
        driver = ReportDriver(CLEAN_HTML, current_url="https://b.example/final")
        driver._flaresolverr_raw_post_result = {
            "status": 200,
            "headers": "content-type: text/html\r\n",
            "body": stub,
        }
        req = _request(cmd="request.post", postDataRaw="x=1", url="https://a.example/api")
        report = {"matched": False}
        result = _build_result(req, driver, report)
        assert result.challenged is True
        assert report["matched"] is True

    def test_return_only_cookies_classifies_without_response_body(self):
        driver = ReportDriver(DATADOME_STUB_HTML)
        req = _request(returnOnlyCookies=True)
        report = {"matched": False}
        result = _build_result(req, driver, report)
        assert result.response is None
        assert result.challenged is True
        assert report["matched"] is True
        assert driver.page_source_reads == 1

    def test_return_only_cookies_disabled_does_not_read_page_source(self):
        driver = ReportDriver(DATADOME_STUB_HTML)
        req = _request(returnOnlyCookies=True)
        result = _build_result(req, driver, None)
        assert result.response is None
        assert result.challenged is None
        assert driver.page_source_reads == 0

    def test_final_document_after_action_is_classified(self):
        driver = ReportDriver(CLEAN_HTML)
        req = _request(actions=[{"type": "eval", "script": "set challenge document"}])
        report = {"matched": False}
        result = _build_result(req, driver, report)
        assert result.response == DATADOME_IFRAME_HTML
        assert result.challenged is True
        assert report["matched"] is True

    def test_existing_waf_flag_is_not_a_datadome_match(self):
        driver = ReportDriver(CLEAN_HTML)
        req = _request()
        report = {"matched": False}
        result = _build_result(req, driver, report, _doc_evidence(status=403, headers={"cf-mitigated": "challenge"}))
        assert result.challenged is True
        assert report["matched"] is False


class TestDataDomeServiceDispatch:
    @staticmethod
    def _capture_resolve(monkeypatch, req):
        captured = {}

        def fake_evil_logic(*args):
            captured["args"] = args
            return ChallengeResolutionT({"status": "ok", "message": "", "result": ChallengeResolutionResultT({})})

        monkeypatch.setattr(service, "_create_one_off_driver", lambda *_args: MagicMock())
        monkeypatch.setattr(service, "func_timeout", lambda _timeout, func, args: func(*args))
        monkeypatch.setattr(service, "_evil_logic", fake_evil_logic)
        service._resolve_challenge(req, "GET")
        return captured["args"]

    def test_default_services_do_not_enable_reporting(self, monkeypatch):
        args = self._capture_resolve(monkeypatch, _request())
        assert args[3] == service.sessions.DEFAULT_ENABLED_SERVICES
        assert args[6] is False

    def test_datadome_is_reporting_only_and_not_dispatched(self, monkeypatch):
        req = _request(enabledServices=["datadome", "cloudflare", "datadome", "powblock"])
        args = self._capture_resolve(monkeypatch, req)
        assert args[3] == ["cloudflare", "powblock"]
        assert args[6] is True

    def test_empty_request_list_disables_session_reporting(self, monkeypatch):
        session = MagicMock()
        session.driver = MagicMock()
        session.enabled_services = ["datadome", "cloudflare"]
        session.lock = MagicMock()
        session.retired = False
        monkeypatch.setattr(service, "_get_session_driver", lambda *_args: (session, False))
        monkeypatch.setattr(service, "get_browser_context", lambda driver: driver)
        monkeypatch.setattr(service.utils, "get_config_session_auto_park", lambda: False)

        args = self._capture_resolve(monkeypatch, _request(session="s1", enabledServices=[]))
        assert args[3] == []
        assert args[6] is False

    def test_session_list_is_inherited_without_mutation(self, monkeypatch):
        session = MagicMock()
        session.driver = MagicMock()
        session.enabled_services = ["datadome", "cloudflare", "datadome"]
        session.lock = MagicMock()
        session.retired = False
        monkeypatch.setattr(service, "_get_session_driver", lambda *_args: (session, False))
        monkeypatch.setattr(service, "get_browser_context", lambda driver: driver)
        monkeypatch.setattr(service.utils, "get_config_session_auto_park", lambda: False)

        args = self._capture_resolve(monkeypatch, _request(session="s1"))
        assert args[3] == ["cloudflare"]
        assert args[6] is True
        assert session.enabled_services == ["datadome", "cloudflare", "datadome"]


class TestDataDomeOutcome:
    @staticmethod
    def _run_evil_logic(monkeypatch, matched):
        driver = ReportDriver()
        result = ChallengeResolutionResultT({})
        result.challenged = matched
        captured = {}

        def fake_build(_req, _driver, _token, **kwargs):
            captured["report"] = kwargs.get("datadome_report")
            if matched:
                kwargs["datadome_report"]["matched"] = True
            return result

        monkeypatch.setattr(service, "_navigate_request", lambda *args: None)
        monkeypatch.setattr(service, "_set_request_cookies", lambda *args: None)
        monkeypatch.setattr(service, "_raise_if_navigation_error", lambda *args: None)
        monkeypatch.setattr(service, "_raise_if_access_denied", lambda *args: None)
        monkeypatch.setattr(service, "_build_challenge_result", fake_build)
        monkeypatch.setattr(service, "_apply_js_injection", lambda *args: [])
        monkeypatch.setattr(service, "_configure_blocked_media", lambda *args: None)
        monkeypatch.setattr(service, "_set_custom_headers", lambda *args: None)
        monkeypatch.setattr(service.utils, "get_performance_log", lambda *args: [])
        monkeypatch.setattr(service.SERVICE_MANAGER, "detect", lambda *args: None)

        res = service._evil_logic(_request(), driver, "GET", [], datadome_reporting=True)
        return res, captured

    def test_datadome_match_uses_neutral_message(self, monkeypatch):
        res, captured = self._run_evil_logic(monkeypatch, True)
        assert res.message == "Challenge detected."
        assert res.result.challenged is True
        assert captured["report"] == {"matched": True}
        serialized = service.utils.object_to_dict(res)["result"]
        assert "report" not in serialized
        assert "matched" not in serialized

    def test_generic_challenge_flag_does_not_claim_datadome(self, monkeypatch):
        res, captured = self._run_evil_logic(monkeypatch, False)
        assert res.message == "Challenge not detected!"
        assert res.result.challenged is False
        assert captured["report"] == {"matched": False}


class TestResolveEnabledServicesPluginOverride:
    """_resolve_enabled_services keeps a plugin-registered 'datadome' in the
    dispatch list; without a plugin it is filtered out and stays reporting-only."""

    @staticmethod
    def _req():
        req = V1RequestBase.__new__(V1RequestBase)
        req.enabledServices = ["cloudflare", "datadome"]
        return req

    def test_without_plugin_datadome_is_filtered_out(self):
        from flaresolverr.services import SERVICE_MANAGER

        assert SERVICE_MANAGER.get_service("datadome") is None
        services, reporting = service._resolve_enabled_services(self._req(), None)
        assert services == ["cloudflare"]
        assert reporting is True

    def test_plugin_registered_datadome_stays_in_dispatch(self):
        from flaresolverr.services import SERVICE_MANAGER
        from flaresolverr.services.base import ChallengeService

        class _DummyDataDome(ChallengeService):
            name = "datadome"

            def detect(self, driver):
                return False

            def resolve(self, driver):
                return None

        SERVICE_MANAGER.register(_DummyDataDome())
        try:
            services, reporting = service._resolve_enabled_services(self._req(), None)
            assert services == ["cloudflare", "datadome"]
            assert reporting is True
        finally:
            SERVICE_MANAGER._services.pop("datadome", None)

    def test_plugin_registered_but_not_requested_stays_inactive(self):
        from flaresolverr.services import SERVICE_MANAGER
        from flaresolverr.services.base import ChallengeService

        class _DummyDataDome(ChallengeService):
            name = "datadome"

            def detect(self, driver):
                return False

            def resolve(self, driver):
                return None

        SERVICE_MANAGER.register(_DummyDataDome())
        try:
            req = V1RequestBase.__new__(V1RequestBase)
            req.enabledServices = ["cloudflare"]
            services, reporting = service._resolve_enabled_services(req, None)
            assert services == ["cloudflare"]
            assert reporting is False
        finally:
            SERVICE_MANAGER._services.pop("datadome", None)
