"""Integration diagnostic for cross-realm browser consistency.

Runs the custom Chromium build and verifies that intrinsic identity values
propagate coherently through main Window, iframe, DedicatedWorker and
SharedWorker without per-realm JavaScript overrides.
"""

import http.server
import os
import socket
import sys
import threading
import unittest

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from flaresolverr import diagnostics, utils

pytestmark = pytest.mark.integration


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body>FlareSolverr consistency diagnostic</body></html>")

    def log_message(self, *args):
        pass


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestBrowserConsistency(unittest.TestCase):
    """Browser identity must be coherent across execution contexts."""

    def test_navigator_identity_is_coherent_across_realms(self):
        """Main, iframe, DedicatedWorker and SharedWorker share navigator state."""
        port = _find_free_port()
        server = http.server.HTTPServer(("127.0.0.1", port), _QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        driver = utils.get_webdriver()
        try:
            result = diagnostics.collect_browser_consistency(driver, page_url=f"http://127.0.0.1:{port}/")

            main = result["main"]["navigator"]
            iframe = result["iframe"]["navigator"]
            dedicated = result["dedicated_worker"]["ok"]["navigator"]
            shared = result["shared_worker"]["ok"]["navigator"]

            # Stock non-automated browsers expose navigator.webdriver as a
            # present-but-false property on Window realms; WorkerNavigator has
            # no webdriver attribute at all (the IDL is a Navigator partial).
            # An absent Window property is a patched-binary tell (Patch 2).
            for realm_name, nav, expect_webdriver in [
                ("main", main, False),
                ("iframe", iframe, False),
                ("dedicated_worker", dedicated, None),
                ("shared_worker", shared, None),
            ]:
                with self.subTest(realm=realm_name):
                    self.assertIs(nav["webdriver"], expect_webdriver)
                    self.assertEqual(nav["userAgent"], main["userAgent"])
                    self.assertEqual(nav["platform"], main["platform"])
                    self.assertEqual(nav["language"], main["language"])
                    self.assertEqual(nav["languages"], main["languages"])
                    self.assertEqual(nav["hardwareConcurrency"], main["hardwareConcurrency"])

            self.assertIs(main["webdriver"], False)
            self.assertEqual(main["typeof_webdriver"], "boolean")
        finally:
            driver.quit()
            server.shutdown()

    def test_native_apis_are_not_overridden(self):
        """Selected APIs should be native (not own JS replacements)."""
        driver = utils.get_webdriver()
        try:
            result = diagnostics.collect_browser_consistency(driver)
            apis = result["main"]["apis"]

            # Worker constructor must not be wrapped.
            self.assertIsNone(apis["Worker"]["own"]["get"])

            # Navigator language getters must be prototype native accessors.
            self.assertIsNotNone(apis["navigator_language"]["language"])
            self.assertIsNotNone(apis["navigator_language"]["languages"])

            # navigator.permissions.query and mediaDevices.enumerateDevices must
            # not be own JS wrappers.
            self.assertIsNone(apis["permissions_query"]["own"])
            self.assertIsNone(apis["enumerateDevices"]["own"])

            # WebGL getParameter must be the native prototype method.
            self.assertIsNone(apis["webgl_getParameter"]["own"]["get"])
            self.assertIn("[native code]", apis["webgl_getParameter"]["native_string"])
        finally:
            driver.quit()

    @unittest.skipUnless(
        os.environ.get("STEALTH_MODE", "standard") == "standard",
        "geometry coherence requires the patched custom Chromium",
    )
    def test_screen_geometry_is_coherent(self):
        """Issue #200: screen, window, and media-query surfaces must agree
        with the shape real maximized Chrome exposes on a paneled desktop."""
        from flaresolverr.stealth_profile import (
            BROWSER_UI_HEIGHT_PX,
            DEFAULT_PROFILE,
            resolve_stealth_profile,
        )

        driver = utils.get_webdriver()
        try:
            result = diagnostics.collect_browser_consistency(driver)
            win = result["main"]
            screen = win["screen"]

            profile = getattr(driver, "_flaresolverr_profile", None)
            if profile is None:
                seed = getattr(driver, "_flaresolverr_profile_seed", None)
                profile, _ = resolve_stealth_profile(seed) if seed else (DEFAULT_PROFILE, None)

            has_patch = utils._custom_chromium_has_patch("screen-geometry")
            if not has_patch:
                self.skipTest("binary does not advertise screen-geometry")

            # Native surfaces follow the profile physical resolution.
            self.assertEqual(screen["width"], profile.width)
            self.assertEqual(screen["height"], profile.height)
            self.assertEqual(screen["availWidth"], profile.avail_width)
            self.assertEqual(screen["availHeight"], profile.avail_height)
            self.assertEqual(screen["availTop"], profile.avail_top)
            self.assertEqual(screen["availLeft"], 0)

            # The core impossibility from the audit: avail must never be
            # larger than the screen itself.
            self.assertLessEqual(screen["availWidth"], screen["width"])
            self.assertLessEqual(screen["availHeight"], screen["height"])

            # Maximized maximized-window shape: outer fills the work area,
            # inner is smaller by the measured browser-UI deduction, and
            # the window sits at the work-area origin.
            self.assertEqual(win["outerWidth"], profile.avail_width)
            self.assertEqual(win["outerHeight"], profile.avail_height)
            self.assertEqual(
                win["innerHeight"],
                profile.avail_height - BROWSER_UI_HEIGHT_PX,
            )
            self.assertLess(win["innerHeight"], win["outerHeight"])
            self.assertEqual(win["screenX"], 0)
            self.assertEqual(win["screenY"], profile.avail_top)

            # innerWidth must not exceed availWidth either.
            self.assertLessEqual(win["innerWidth"], screen["availWidth"])
            self.assertLessEqual(win["innerHeight"], screen["availHeight"])

            # CSS media queries must agree with the JS surfaces.
            self.assertTrue(win["mediaQueries"]["deviceWidth"])
            self.assertTrue(win["mediaQueries"]["deviceHeight"])
        finally:
            driver.quit()
