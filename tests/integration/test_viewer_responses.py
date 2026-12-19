"""Integration test: Chrome viewer unwrapping of JSON/text/XML responses.

Serves loopback fixtures of several media types and checks that both
request.get and sessions.get return the real document text rather than the
markup of Chrome's built-in viewer pages (issue #253).
"""

import json
import os
import threading
import unittest
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

pytestmark = pytest.mark.integration

JSON_BODY = b'{"args": {"probe": "viewer"}, "ok": true}\n'
TEXT_BODY = "line one\nline <two> & three\n".encode()
XML_BODY = b'<?xml version="1.0" encoding="UTF-8"?>\n<root><a href="x">1</a><b>2</b></root>\n'
RSS_BODY = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<rss version="2.0"><channel><title>t</title><item><title>i</title></item></channel></rss>\n'
)
# A genuine HTML document that only contains a <pre> element: the closest a
# real page can get to the viewer shape.
HTML_BODY = b"<html><head><title>Trap</title></head><body><pre>code</pre></body></html>"

ROUTES = {
    "/json": ("application/json", JSON_BODY),
    "/text": ("text/plain; charset=utf-8", TEXT_BODY),
    "/xml": ("application/xml", XML_BODY),
    "/rss": ("application/rss+xml", RSS_BODY),
    "/html": ("text/html; charset=utf-8", HTML_BODY),
}


class _ViewerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        route = ROUTES.get(self.path.split("?")[0])
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        content_type, body = route
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _v1(base_url: str, payload: dict, timeout: int = 90) -> dict:
    res = requests.post(f"{base_url}/v1", json=payload, timeout=timeout)
    res.raise_for_status()
    return res.json()


class TestViewerResponses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")
        try:
            res = requests.post(f"{cls.base_url}/v1", json={"cmd": "sessions.list"}, timeout=10)
            cls.server_reachable = res.status_code == 200
        except Exception:
            cls.server_reachable = False
        cls.fixture = ThreadingHTTPServer(("127.0.0.1", 0), _ViewerHandler)
        cls.fixture_port = cls.fixture.server_address[1]
        cls.fixture_thread = threading.Thread(target=cls.fixture.serve_forever, daemon=True)
        cls.fixture_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.fixture.shutdown()
        cls.fixture.server_close()
        cls.fixture_thread.join(timeout=5)

    def setUp(self):
        if not self.server_reachable:
            self.skipTest("FlareSolverr is not reachable (set FLARESOLVERR_URL)")
        self.sid = None

    def tearDown(self):
        if self.sid:
            try:
                _v1(self.base_url, {"cmd": "sessions.destroy", "session": self.sid}, timeout=15)
            except Exception:
                pass

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.fixture_port}{path}"

    def _request_get(self, url: str) -> dict:
        body = _v1(self.base_url, {"cmd": "request.get", "url": url})
        assert body["status"] == "ok", body.get("message")
        return body["solution"]

    def test_json_response_is_unwrapped(self):
        solution = self._request_get(self._url("/json"))
        assert json.loads(solution["response"]) == {"args": {"probe": "viewer"}, "ok": True}

    def test_text_response_is_unwrapped(self):
        solution = self._request_get(self._url("/text"))
        assert solution["response"] == TEXT_BODY.decode()

    def test_xml_response_is_unwrapped(self):
        solution = self._request_get(self._url("/xml"))
        # DOM serialization may normalize syntax: compare the parsed tree.
        root = ET.fromstring(solution["response"])
        assert root.tag == "root"
        assert [child.tag for child in root] == ["a", "b"]
        assert root.find("a").attrib == {"href": "x"}

    def test_rss_response_is_unwrapped(self):
        solution = self._request_get(self._url("/rss"))
        root = ET.fromstring(solution["response"])
        assert root.tag == "rss"

    def test_html_response_keeps_markup(self):
        solution = self._request_get(self._url("/html"))
        assert solution["response"] == HTML_BODY.decode()

    def test_sessions_get_unwraps_viewer(self):
        body = _v1(self.base_url, {"cmd": "sessions.create"})
        assert body["status"] == "ok", body.get("message")
        self.sid = body["session"]
        try:
            body = _v1(self.base_url, {"cmd": "request.get", "url": self._url("/json"), "session": self.sid})
            assert body["status"] == "ok", body.get("message")
            assert json.loads(body["solution"]["response"])["ok"] is True

            body = _v1(self.base_url, {"cmd": "sessions.get", "session": self.sid})
            assert body["status"] == "ok", body.get("message")
            assert json.loads(body["solution"]["response"]) == {"args": {"probe": "viewer"}, "ok": True}
        finally:
            _v1(self.base_url, {"cmd": "sessions.destroy", "session": self.sid}, timeout=15)
            self.sid = None


if __name__ == "__main__":
    unittest.main()
