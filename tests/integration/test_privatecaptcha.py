"""Integration tests for the PrivateCaptcha widget service.

These tests hit the public PrivateCaptcha homepage, which embeds a live widget:
    https://privatecaptcha.com/

The privatecaptcha challenge service must detect the widget, click the
shadow-DOM checkbox with trusted input, let the WASM workers solve the
proof-of-work puzzle and surface the solution as solution.privatecaptcha_token.

Note: the demo's own finished-callback resets the widget seconds after solving,
so assertions target the API response token rather than in-page state.

Requires a running FlareSolverr server (FLARESOLVERR_URL, default
http://localhost:8191) with network access to privatecaptcha.com.
"""

import base64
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

DEMO_URL = "https://privatecaptcha.com/"


class TestPrivateCaptcha(unittest.TestCase):
    """Test FlareSolverr against the live PrivateCaptcha widget."""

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

    def test_widget_auto_solved(self):
        session = f"privatecaptcha-it-{uuid.uuid4().hex[:8]}"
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
            token = (data.get("solution") or {}).get("privatecaptcha_token")
            self.assertTrue(token, "expected privatecaptcha_token in solution")

            # Token structure: <puzzle>.<solutions>.<signature>, each part
            # base64-encoded. A malformed token is proof of nothing.
            parts = token.split(".")
            self.assertEqual(len(parts), 3, f"unexpected token shape: {token[:40]}")
            for part in parts:
                padding = "=" * (-len(part) % 4)
                base64.b64decode(part + padding)

            self.assertIsNone((data.get("solution") or {}).get("fcaptcha_token"),
                              "fcaptcha service must not fire on a PrivateCaptcha page")
        finally:
            self._post_v1({"cmd": "sessions.destroy", "session": session})


if __name__ == "__main__":
    unittest.main()
