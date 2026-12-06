"""Integration tests for the ALTCHA service against a self-hosted widget.

Unlike the FCaptcha/PrivateCaptcha tests, no external service is involved:
ALTCHA is self-hosted by design, so this test runs its own challenge server
in-process (the official `altcha` Python package generates challenges and
verifies solutions) and serves the vendored widget bundle
(`assets/altcha.min.js`, altcha 3.8.0, MIT licensed). The test is fully
deterministic and offline-capable.

Verified flow: the widget checkbox is clicked with human-like input, the
workers compute the proof-of-work, the payload lands in the hidden input,
FlareSolverr surfaces it as `solution.altcha_payload`, and the payload passes
server-side verification with the issuer's HMAC key.
"""

import json
import os
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests
from altcha import create_challenge, verify_solution

pytestmark = pytest.mark.integration

HMAC_KEY = "flaresolverr-integration-hmac-key"
ASSETS = Path(__file__).parent / "assets"

PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>ALTCHA test</title>
<script async defer src="/altcha.min.js" type="module"></script>
</head><body>
<h1>ALTCHA test page</h1>
<form id="demo-form" method="post" action="/submit">
  <altcha-widget challenge="/challenge" name="altcha"></altcha-widget>
  <button type="submit">Submit</button>
</form>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(PAGE.encode(), "text/html")
        elif self.path == "/altcha.min.js":
            self._send((ASSETS / "altcha.min.js").read_bytes(), "application/javascript")
        elif self.path == "/challenge":
            challenge = create_challenge(
                algorithm="SHA-256",
                cost=1000,
                hmac_secret=HMAC_KEY,
            )
            self._send(json.dumps(challenge.to_dict()).encode(), "application/json")
        else:
            self._send(b"not found", "text/plain", 404)

    def _send(self, data, ctype, code=200):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Harness:
    """In-process ALTCHA issuer + widget host on an ephemeral port."""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join(timeout=5)


class TestAltcha(unittest.TestCase):
    """Test FlareSolverr against a self-hosted ALTCHA widget."""

    base_url = None

    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")
        for i in range(30):
            try:
                requests.get(f"{cls.base_url}/", timeout=5)
                break
            except requests.exceptions.ConnectionError:
                if i == 29:
                    raise
                time.sleep(1)

    def _post_v1(self, payload, timeout=180):
        res = requests.post(f"{self.base_url}/v1", json=payload, timeout=timeout)
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_widget_auto_solved_and_payload_verifies(self):
        """Checkbox widget is clicked and the payload verifies server-side."""
        with _Harness() as harness:
            session = f"altcha-it-{uuid.uuid4().hex[:8]}"
            try:
                data = self._post_v1({"cmd": "sessions.create", "session": session})
                self.assertEqual(data.get("status"), "ok")

                data = self._post_v1(
                    {
                        "cmd": "request.get",
                        "session": session,
                        "url": f"http://127.0.0.1:{harness.port}/",
                        "maxTimeout": 90000,
                    }
                )
                self.assertEqual(data.get("status"), "ok", data.get("message"))
                self.assertEqual(data.get("message"), "Challenge solved!")

                solution = data.get("solution") or {}
                payload = solution.get("altcha_payload")
                self.assertIsInstance(payload, str, "expected solution.altcha_payload")
                self.assertTrue(payload, "altcha_payload must not be empty")

                # The decisive check: the payload must pass server-side
                # verification with the issuer HMAC key, exactly as a real
                # ALTCHA-protected backend would verify it on form submit.
                result = verify_solution(payload, HMAC_KEY)
                self.assertTrue(bool(result), f"server-side verification failed: {result}")

                # The widget itself must report the verified state.
                state = self._eval(
                    session,
                    "return document.querySelector('altcha-widget .altcha')?.getAttribute('data-state') || null;",
                )
                self.assertEqual(state, "verified")
            finally:
                self._post_v1({"cmd": "sessions.destroy", "session": session})

    def test_no_false_positive_on_plain_page(self):
        """A page without the widget reports no challenge."""
        session = f"altcha-neg-{uuid.uuid4().hex[:8]}"
        try:
            data = self._post_v1({"cmd": "sessions.create", "session": session})
            self.assertEqual(data.get("status"), "ok")
            data = self._post_v1(
                {
                    "cmd": "request.get",
                    "session": session,
                    "url": "https://example.com",
                    "maxTimeout": 60000,
                }
            )
            self.assertEqual(data.get("status"), "ok", data.get("message"))
            self.assertNotIn("altcha_payload", (data.get("solution") or {}))
        finally:
            self._post_v1({"cmd": "sessions.destroy", "session": session})

    def _eval(self, session, script):
        data = self._post_v1({"cmd": "sessions.eval", "session": session, "script": script})
        self.assertEqual(data.get("status"), "ok", data.get("message"))
        return (data.get("solution") or {}).get("evalResult")


if __name__ == "__main__":
    unittest.main()
