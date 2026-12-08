"""Integration tests for the FCaptcha checkbox widget service.

These tests hit the public WebDecoy FCaptcha demo page:
    https://webdecoy.com/product/fcaptcha-demo/

The demo embeds both a rendered checkbox widget and an invisible-mode form.
It exercises two things end-to-end:

1. The fcaptcha challenge service must detect the unsolved checkbox widget,
   click it with human-like input and surface a verified token as
   solution.fcaptcha_token.
2. The scroll-settle fix: the demo page uses CSS `scroll-behavior: smooth`,
   which used to make click/fill actions land hundreds of pixels off target.
   The invisible-mode form submission only works when the actions hit the
   real element positions.

Requires a running FlareSolverr server (FLARESOLVERR_URL, default
http://localhost:8191) with network access to webdecoy.com.
"""

import os
import sys
import time
import unittest
import uuid

import pytest
import requests

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

pytestmark = pytest.mark.integration

DEMO_URL = "https://webdecoy.com/product/fcaptcha-demo/"


class TestFCaptcha(unittest.TestCase):
    """Test FlareSolverr against the live FCaptcha demo."""

    base_url = None

    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")

        # Wait until FlareSolverr server is ready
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

    def _eval(self, session, script):
        data = self._post_v1({"cmd": "sessions.eval", "session": session, "script": script})
        self.assertEqual(data.get("status"), "ok", data.get("message"))
        return (data.get("solution") or {}).get("evalResult")

    def test_checkbox_widget_auto_solved(self):
        session = f"local.v1.{uuid.uuid4().hex}"
        try:
            data = self._post_v1({"cmd": "sessions.create", "session": session})
            self.assertEqual(data.get("status"), "ok")

            data = self._post_v1(
                {
                    "cmd": "request.get",
                    "session": session,
                    "url": DEMO_URL,
                    "maxTimeout": 120000,
                }
            )
            self.assertEqual(data.get("status"), "ok", data.get("message"))
            self.assertEqual(data.get("message"), "Challenge solved!")
            token = (data.get("solution") or {}).get("fcaptcha_token")
            self.assertTrue(token, "expected fcaptcha_token in solution")

            # The widget itself must reflect the verified state in-page.
            ev = self._eval(
                session,
                "return {"
                "checked: document.querySelector('.fcaptcha-checkbox')?.getAttribute('aria-checked'),"
                "label: document.querySelector('.fcaptcha-label')?.textContent,"
                "token: document.querySelector('input[name=fcaptcha_token]')?.value"
                "};",
            )
            self.assertEqual(ev.get("checked"), "true")
            self.assertTrue(ev.get("token"), "expected the widget response field to carry a token")

            # The demo verifies the token server-side in checkbox mode; that
            # fetch completes after the widget itself flips to verified.
            server = ""
            deadline = time.time() + 15
            while time.time() < deadline:
                server = (
                    self._eval(
                        session,
                        "return document.getElementById('checkbox-server')?.textContent || '';",
                    )
                    or ""
                )
                if server.strip():
                    break
                time.sleep(1)
            self.assertIn("verified", server.lower())
        finally:
            self._post_v1({"cmd": "sessions.destroy", "session": session})

    def test_invisible_form_via_actions(self):
        """Actions-driven invisible-mode submission.

        Regression coverage for the smooth-scroll coordinate race: fill/click
        must land on the real element positions even though the demo page
        smooth-scrolls. The form is only accepted when FCaptcha scores the
        interaction as human.
        """
        session = f"local.v1.{uuid.uuid4().hex}"
        try:
            data = self._post_v1({"cmd": "sessions.create", "session": session})
            self.assertEqual(data.get("status"), "ok")

            data = self._post_v1(
                {
                    "cmd": "request.get",
                    "session": session,
                    "url": DEMO_URL,
                    "maxTimeout": 120000,
                    "actions": [
                        {"type": "fill", "selector": "//input[@id='demo-email']", "value": "flaresolverr@example.com"},
                        {"type": "fill", "selector": "//textarea[@id='demo-message']", "value": "Hello, this is a realistic test message."},
                        {"type": "click", "selector": "//form[@id='invisible-form']//button[@type='submit']"},
                    ],
                }
            )
            self.assertEqual(data.get("status"), "ok", data.get("message"))

            # Poll until the invisible verification verdict is rendered.
            result = {}
            deadline = time.time() + 30
            while time.time() < deadline:
                result = (
                    self._eval(
                        session,
                        "return {"
                        "status: document.getElementById('invisible-status')?.textContent || '',"
                        "score: document.getElementById('score-value')?.textContent || ''"
                        "};",
                    )
                    or {}
                )
                terminal = result.get("status", "").lower()
                # "analyzing behavior..." is an intermediate state; wait for
                # the terminal verdict the demo renders after verification.
                if "allowed" in terminal or "blocked" in terminal:
                    break
                time.sleep(1)

            self.assertIn("allowed", result.get("status", "").lower())
            score = float(result["score"]) if result.get("score") else None
            self.assertIsNotNone(score, "expected a numeric FCaptcha score")
            self.assertLess(score, 0.5)
        finally:
            self._post_v1({"cmd": "sessions.destroy", "session": session})


if __name__ == "__main__":
    unittest.main()
