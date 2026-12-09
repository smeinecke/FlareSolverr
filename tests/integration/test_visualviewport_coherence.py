"""Integration validation for visualViewport/scrollbar coherence (issue #241).

Real browsers with classic scrollbars deduct the scrollbar thickness from BOTH
`documentElement.clientWidth` and `visualViewport.width` - but never from
`innerWidth`. The original visual-viewport stealth patch pinned visualViewport
to the un-deducted frame layout size, so scrolled pages reported
vvW == innerWidth while clientWidth deducted - a contradiction real browsers
never produce (measured ground truth on headed chromium: vvW == cw == 1265,
iw == 1280). Patch 7 was reworked (PR #247) to report the same primitive
clientWidth computes, making the coherence structural.

This test asserts the relations, not absolute values, on two page shapes:

- page with a vertical scrollbar: vvW == cw exactly, in both classic
  (cw < iw, production shape) and overlay (cw == iw, e.g. playwright's
  headless shell) scrollbar shapes - both are authentic; vvH == ch
- page without scrollbars: vvW == iw == cw and vvH == ih == ch

The pages must carry a proper doctype - quirks mode swaps clientWidth/Height
semantics and produces misleading readings.

Scope: chromium-family backends. Firefox/camoufox scrollbar physics are a
separate (unmeasured) surface, so camoufox is skipped rather than guessed at.

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard DRIVER_BACKEND=custom_chromium \\
        uv run python -m pytest tests/integration/test_visualviewport_coherence.py -m integration -v -s
"""

import http.server
import os
import sys
import threading
import unittest

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from flaresolverr import utils  # noqa: E402

pytestmark = pytest.mark.integration

NON_CHROMIUM_BACKENDS = {"camoufox"}

MEASURE_JS = """
return {
  vvW: window.visualViewport ? window.visualViewport.width : null,
  vvH: window.visualViewport ? window.visualViewport.height : null,
  cw: document.documentElement.clientWidth,
  ch: document.documentElement.clientHeight,
  iw: window.innerWidth,
  ih: window.innerHeight,
  mode: document.compatMode,
};
"""

SCROLLING_PAGE = (
    b"<!doctype html><html><head><title>tall</title></head>"
    b"<body><div style='height:300vh'>tall content forces a vertical scrollbar</div>"
    b"</body></html>"
)
SHORT_PAGE = (
    b"<!doctype html><html><head><title>short</title></head>"
    b"<body>no overflow</body></html>"
)


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = SCROLLING_PAGE if self.path.startswith("/tall") else SHORT_PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _start_origin():
    server = http.server.HTTPServer(("127.0.0.1", 0), _QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class TestVisualViewportCoherence(unittest.TestCase):
    """visualViewport must track clientWidth exactly, scrollbar deduction included."""

    def setUp(self):
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend in NON_CHROMIUM_BACKENDS:
            self.skipTest(f"scrollbar deduction physics unmeasured on backend '{backend}'")
        self.origin = _start_origin()
        self.port = self.origin.server_address[1]
        self.driver = utils.get_webdriver()

    def tearDown(self):
        try:
            self.driver.quit()
        except Exception:
            pass
        self.origin.shutdown()

    def _measure(self, path):
        self.driver.get(f"http://127.0.0.1:{self.port}{path}")
        return self.driver.execute_script(MEASURE_JS)

    def test_scrollbar_deduction_is_coherent_on_scrolling_page(self):
        m = self._measure("/tall")
        print(f"\n  scrolling page: {m}")
        self.assertEqual(m["mode"], "CSS1Compat", "probe page must be in standards mode")
        self.assertIsNotNone(m["vvW"], "visualViewport missing - ancient or non-chromium engine")
        # Scrollbar geometry is shape-dependent: classic scrollbars (Linux/Windows
        # desktops, the production shape) deduct from clientWidth; overlay scrollbars
        # (macOS, playwright's headless shell) deduct nothing. Both are authentic
        # real-browser shapes - the universal invariant is visualViewport tracking
        # clientWidth exactly. The #241 defect (vvW pinned to the un-deducted innerWidth
        # while clientWidth deducted) violates it in both shapes.
        if m["cw"] < m["iw"]:
            shape = "classic"
        else:
            shape = "overlay"
            self.assertEqual(
                m["cw"], m["iw"],
                "overlay shape must deduct nothing from clientWidth",
            )
        print(f"  scrollbar shape: {shape}")
        self.assertEqual(
            m["vvW"], m["cw"],
            "visualViewport.width must track clientWidth exactly (scrollbar deduction "
            "included) - vvW == innerWidth while clientWidth deducts is the #241 "
            "incoherence real browsers never produce",
        )
        self.assertEqual(
            m["vvH"], m["ch"],
            "visualViewport.height must match clientHeight (no horizontal scrollbar present)",
        )

    def test_no_scrollbar_no_deduction_on_short_page(self):
        m = self._measure("/")
        print(f"\n  short page: {m}")
        self.assertEqual(m["mode"], "CSS1Compat", "probe page must be in standards mode")
        self.assertEqual(
            m["vvW"], m["iw"],
            "without scrollbars visualViewport.width must equal innerWidth",
        )
        self.assertEqual(
            m["cw"], m["iw"],
            "without scrollbars clientWidth must equal innerWidth",
        )
        self.assertEqual(
            m["vvH"], m["ih"],
            "without scrollbars visualViewport.height must equal innerHeight",
        )
        self.assertEqual(
            m["ch"], m["ih"],
            "without scrollbars clientHeight must equal innerHeight",
        )


if __name__ == "__main__":
    unittest.main()
