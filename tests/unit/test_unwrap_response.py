"""Unwrapping of Chrome's built-in JSON/text/XML viewer pages (issue #253)."""

import pytest
from unittest.mock import MagicMock

from flaresolverr import utils
from flaresolverr import flaresolverr_service as service
from flaresolverr.dtos import V1RequestBase

JSON_VIEWER = (
    '<html><head><meta name="color-scheme" content="light dark">'
    '<meta charset="utf-8"></head><body><pre>{\n'
    '  "args": {\n    "probe": "165"\n  }\n}\n'
    '</pre><div class="json-formatter-container"></div></body></html>'
)
JSON_PAYLOAD = '{\n  "args": {\n    "probe": "165"\n  }\n}\n'

TEXT_VIEWER = '<html><head></head><body><pre>hello &lt;tag&gt; &amp; bye</pre></body></html>'
TEXT_PAYLOAD = 'hello <tag> & bye'

XML_VIEWER = (
    '<html><head><style id="xml-viewer-style"></style></head><body>'
    '<div id="webkit-xml-viewer-source-xml"><root><a>1</a></root></div>'
    '</body></html>'
)
XML_PAYLOAD = '<root><a>1</a></root>'


def _probe_driver(content_type="application/json", kind="pre", text=JSON_PAYLOAD):
    driver = MagicMock()
    probe = {"contentType": content_type, "kind": kind, "text": text}

    def exec_script(script, *args):
        if script is utils._VIEWER_PROBE_SCRIPT:
            return probe
        if "navigator.userAgent" in script:
            return "Mozilla/5.0 (Test)"
        return None

    driver.execute_script = exec_script
    return driver


class TestMediaTypeCandidates:
    @pytest.mark.parametrize(
        "mt",
        [
            "application/json",
            "Application/JSON; charset=utf-8",
            "application/ld+json",
            "application/geo+json",
            "text/plain",
            "text/plain; charset=UTF-8",
            "text/csv",
            "application/xml",
            "text/xml",
            "application/rss+xml",
            "application/atom+xml",
            "application/javascript",
        ],
    )
    def test_candidates(self, mt):
        assert utils._is_unwrap_candidate_media_type(mt) is True

    @pytest.mark.parametrize(
        "mt",
        [
            "text/html",
            "Text/HTML; charset=utf-8",
            "application/xhtml+xml",
            "image/svg+xml",
            "image/png",
            "application/octet-stream",
            "application/pdf",
            "",
            "  ",
        ],
    )
    def test_non_candidates(self, mt):
        assert utils._is_unwrap_candidate_media_type(mt) is False


class TestUnwrapResponse:
    def test_json_viewer_unwrapped(self):
        driver = _probe_driver()
        assert utils.unwrap_response(driver, JSON_VIEWER, "application/json") == JSON_PAYLOAD

    def test_text_viewer_unwrapped(self):
        driver = _probe_driver("text/plain", "pre", TEXT_PAYLOAD)
        assert utils.unwrap_response(driver, TEXT_VIEWER, "text/plain") == TEXT_PAYLOAD

    def test_xml_viewer_unwrapped(self):
        driver = _probe_driver("application/xml", "xml", XML_PAYLOAD)
        assert utils.unwrap_response(driver, XML_VIEWER, "application/xml") == XML_PAYLOAD

    def test_feed_to_text_viewer_mapping(self):
        # RSS served as application/rss+xml shows document.contentType
        # text/plain in the plain-text viewer.
        rss = '<?xml version="1.0"?><rss version="2.0"><channel/></rss>'
        driver = _probe_driver("text/plain", "pre", rss)
        assert utils.unwrap_response(driver, TEXT_VIEWER, "application/rss+xml; charset=utf-8") == rss

    def test_no_header_shape_only(self):
        # sessions.get has no header evidence: the observed contentType gates.
        driver = _probe_driver()
        assert utils.unwrap_response(driver, JSON_VIEWER) == JSON_PAYLOAD

    def test_non_html_source_passthrough(self):
        driver = _probe_driver()
        source = "just some text"
        assert utils.unwrap_response(driver, source) == source
        driver.execute_script = MagicMock(side_effect=AssertionError("probe must not run"))
        assert utils.unwrap_response(driver, source) == source

    def test_no_viewer_markers_skips_probe(self):
        # Ordinary HTML pages without <pre>/xml-viewer markers never pay the
        # execute_script round-trip.
        driver = MagicMock()
        driver.execute_script = MagicMock(side_effect=AssertionError("probe must not run"))
        html = "<html><head></head><body><p>plain page</p></body></html>"
        assert utils.unwrap_response(driver, html, "application/json") == html
        assert utils.unwrap_response(driver, html) == html
        driver.execute_script.assert_not_called()

    def test_html_header_never_unwrapped(self):
        driver = MagicMock()
        driver.execute_script = MagicMock(side_effect=AssertionError("probe must not run"))
        viewer_shaped_html = (
            '<html><head></head><body><pre>code</pre></body></html>'
        )
        assert utils.unwrap_response(driver, viewer_shaped_html, "text/html") == viewer_shaped_html
        driver.execute_script.assert_not_called()

    def test_xhtml_header_never_unwrapped(self):
        driver = MagicMock()
        driver.execute_script = MagicMock(side_effect=AssertionError("probe must not run"))
        assert utils.unwrap_response(driver, XML_VIEWER, "application/xhtml+xml") == XML_VIEWER

    def test_observed_html_vetoes_json_header(self):
        driver = _probe_driver("text/html", "pre", "not real json")
        assert utils.unwrap_response(driver, TEXT_VIEWER, "application/json") == TEXT_VIEWER

    def test_observed_noncandidate_vetoes(self):
        driver = _probe_driver("application/pdf", "pre", "x")
        assert utils.unwrap_response(driver, TEXT_VIEWER, "application/json") == TEXT_VIEWER

    def test_probe_failure_passthrough(self):
        driver = MagicMock()
        driver.execute_script = MagicMock(side_effect=RuntimeError("execution context destroyed"))
        assert utils.unwrap_response(driver, JSON_VIEWER, "application/json") == JSON_VIEWER

    def test_probe_non_dict_passthrough(self):
        driver = MagicMock()
        driver.execute_script = MagicMock(return_value="Mozilla/5.0")
        assert utils.unwrap_response(driver, JSON_VIEWER, "application/json") == JSON_VIEWER

    def test_unrecognized_shape_passthrough(self):
        driver = _probe_driver("application/json", None, None)
        assert utils.unwrap_response(driver, JSON_VIEWER, "application/json") == JSON_VIEWER

    def test_non_string_text_passthrough(self):
        driver = _probe_driver("application/json", "pre", None)
        assert utils.unwrap_response(driver, JSON_VIEWER, "application/json") == JSON_VIEWER

    def test_none_and_empty_sources_untouched(self):
        driver = MagicMock()
        assert utils.unwrap_response(driver, None) is None
        assert utils.unwrap_response(driver, "") == ""
        driver.execute_script.assert_not_called()

    def test_empty_payload_is_returned(self):
        driver = _probe_driver("text/plain", "pre", "")
        assert utils.unwrap_response(driver, TEXT_VIEWER, "text/plain") == ""


def _req(**kw):
    base = {"cmd": "request.get", "url": "https://example.com"}
    base.update(kw)
    return V1RequestBase(base)


class TestPopulateResponseContent:
    def test_page_source_unwrapped_with_json_headers(self):
        driver = _probe_driver()
        driver.page_source = JSON_VIEWER
        driver.get_cookies = lambda: []
        evidence = {"status": 200, "headers": {"content-type": "application/json"}}
        result = service._build_challenge_result(_req(), driver, None, doc_evidence=evidence)
        assert result.response == JSON_PAYLOAD
        assert result.status == 200
        assert result.headers["content-type"] == "application/json"
        assert result.challenged is not True

    def test_unidentified_main_frame_still_unwraps(self):
        # With unattributable evidence the headers are dropped, but the
        # observed document.contentType still allows the unwrap.
        driver = _probe_driver()
        driver.page_source = JSON_VIEWER
        driver.get_cookies = lambda: []
        evidence = {"status": 200, "headers": {"content-type": "application/json"}, "mainFrameIdentified": False}
        result = service._build_challenge_result(_req(), driver, None, doc_evidence=evidence)
        assert result.response == JSON_PAYLOAD
        assert result.status is None
        assert result.headers == {}

    def test_html_document_kept_identical(self):
        html = '<html lang="en"><head><title>Example</title></head><body><pre>code</pre><p>hi</p></body></html>'
        driver = _probe_driver()
        driver.page_source = html
        driver.get_cookies = lambda: []
        evidence = {"status": 200, "headers": {"content-type": "text/html; charset=utf-8"}}
        result = service._build_challenge_result(_req(), driver, None, doc_evidence=evidence)
        assert result.response == html

    def test_raw_post_body_not_unwrapped(self):
        # Raw-POST responses never pass through the viewer path.
        driver = _probe_driver()
        driver.page_source = "<html><body>ok</body></html>"
        driver.get_cookies = lambda: []
        driver._flaresolverr_raw_post_result = {"status": 200, "headers": "", "body": JSON_VIEWER}
        req = _req(cmd="request.post", postDataRaw="x=1")
        result = service._build_challenge_result(req, driver, None, doc_evidence={})
        assert result.response == JSON_VIEWER

    def test_return_only_cookies_skips_body(self):
        driver = _probe_driver()
        driver.page_source = JSON_VIEWER
        driver.get_cookies = lambda: []
        result = service._build_challenge_result(_req(returnOnlyCookies=True), driver, None, doc_evidence={})
        assert result.response is None
