"""Loopback integration tests for opt-in DataDome response reporting."""

import logging
import os
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

logger = logging.getLogger(__name__)
pytestmark = pytest.mark.integration

CHALLENGE_BODY = b'<html><body data-dd-response-page="captcha"><main>DataDome challenge</main></body></html>'
HARD_BLOCK_BODY = b'<html><body data-dd-response-page="hard-block"><main>DataDome denied</main></body></html>'
CLEAN_BODY = b"<html><head><title>Application</title></head><body><main>application response</main></body></html>"


class _DataDomeFixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/challenge":
            self._send(CHALLENGE_BODY)
        elif path == "/denied":
            self._send(HARD_BLOCK_BODY, status=403)
        elif path == "/stub":
            body = (
                b'<html><head><title>127.0.0.1</title><style>@keyframes dd-fade { to { opacity: 1; } }</style></head><body><div id="cmsg"></div></body></html>'
            )
            self._send(body)
        elif path == "/api":
            self._send(CLEAN_BODY)
        else:
            self._send(CLEAN_BODY)

    def do_POST(self):
        if self.path.split("?", 1)[0] == "/api":
            self._send(CHALLENGE_BODY, status=403)
        else:
            self._send(b"not found", "text/plain", 404)

    def _send(self, body: bytes, content_type: str = "text/html", status: int = 200):
        self.send_response(status)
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


class TestDataDomeReporting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")
        try:
            res = requests.post(f"{cls.base_url}/v1", json={"cmd": "sessions.list"}, timeout=10)
            cls.server_reachable = res.status_code == 200
        except (OSError, requests.RequestException):
            cls.server_reachable = False
        cls.fixture = ThreadingHTTPServer(("127.0.0.1", 0), _DataDomeFixtureHandler)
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
            except (OSError, requests.RequestException) as exc:
                logger.debug("DataDome test session cleanup failed: %s", exc)

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.fixture_port}{path}"

    def _post(self, payload: dict, timeout: int = 90) -> dict:
        body = _v1(self.base_url, payload, timeout)
        assert body["status"] == "ok", body.get("message")
        return body

    def test_get_is_not_reported_by_default(self):
        body = self._post({"cmd": "request.get", "url": self._url("/challenge")})
        assert body["message"] == "Challenge not detected!"
        solution = body["solution"]
        assert solution.get("challenged") is not True
        assert 'data-dd-response-page="captcha"' in solution["response"]

    def test_get_reports_challenge_when_enabled(self):
        body = self._post(
            {
                "cmd": "request.get",
                "url": self._url("/challenge"),
                "enabledServices": ["datadome"],
            }
        )
        assert body["message"] == "Challenge detected."
        solution = body["solution"]
        assert solution["challenged"] is True
        assert 'data-dd-response-page="captcha"' in solution["response"]
        assert solution.get("status") in {200, None}

    def test_session_inheritance_and_empty_request_override(self):
        self.sid = f"local.v1.{uuid.uuid4().hex}"
        created = self._post({"cmd": "sessions.create", "session": self.sid, "enabledServices": ["datadome"]})
        assert created["session"] == self.sid

        inherited = self._post({"cmd": "request.get", "session": self.sid, "url": self._url("/challenge")})
        assert inherited["message"] == "Challenge detected."
        assert inherited["solution"]["challenged"] is True

        disabled = self._post({"cmd": "request.get", "session": self.sid, "url": self._url("/challenge"), "enabledServices": []})
        assert disabled["message"] == "Challenge not detected!"
        assert disabled["solution"].get("challenged") is not True

    def test_hard_block_and_stub_are_reported(self):
        denied = self._post({"cmd": "request.get", "url": self._url("/denied"), "enabledServices": ["datadome"]})
        assert denied["message"] == "Challenge detected."
        assert denied["solution"]["challenged"] is True
        assert denied["solution"].get("status") in {403, None}

        stub = self._post({"cmd": "request.get", "url": self._url("/stub"), "enabledServices": ["datadome"]})
        assert stub["message"] == "Challenge detected."
        assert stub["solution"]["challenged"] is True

    def test_raw_post_reports_the_xhr_response(self):
        body = self._post(
            {
                "cmd": "request.post",
                "url": self._url("/api"),
                "postDataRaw": "probe=1",
                "enabledServices": ["datadome"],
            }
        )
        assert body["message"] == "Challenge detected."
        solution = body["solution"]
        assert solution["challenged"] is True
        assert solution["response"] == CHALLENGE_BODY.decode()
        assert solution.get("status") in {403, None}


if __name__ == "__main__":
    unittest.main()
