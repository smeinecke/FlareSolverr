"""Integration validation for single-seed coherent hardware profiles (#196).

Launches the full driver pipeline with pinned STEALTH_PROFILE_SEED values and
verifies that geometry, core count and related surfaces agree with the
seed-selected profile:

- screen.width/height carry the physical screen (CDP metrics override)
- inner/outer window fits the work area (screen height minus panel), like a
  maximized real browser on a paneled desktop
- navigator.hardwareConcurrency equals the profile core count clamped to the
  host's available CPUs (real value via CPU affinity, worker-inherited)
- screen.availWidth/availHeight strict assertions are manifest-gated: they
  require Patch 18 in the browser binary and are recorded-only until the
  post-merge rebuild lands
- deviceMemory is recorded as an observation: it is host-derived and not
  controlled by the profile in this iteration

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest \\
        tests/integration/test_profile_coherence.py -m integration -v -s
"""

import http.server
import json
import os
import sys
import threading
import unittest

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from flaresolverr import utils  # noqa: E402
from flaresolverr.stealth_profile import select_profile  # noqa: E402

pytestmark = pytest.mark.integration

# small seeds with known pool mappings (computed from select_profile)
SEED_LAPTOP = 10048  # laptop-1366-gnome 1366x768-28 4c
SEED_KDE = 10018  # desktop-1080p-kde 1920x1080-32 12c


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body>profile coherence probe</body></html>")

    def log_message(self, *args):
        pass


def _start_origin():
    server = http.server.HTTPServer(("127.0.0.1", 0), _QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _manifest_patches() -> list[str]:
    chrome = utils.get_chrome_exe_path()
    if not chrome:
        return []
    manifest = os.path.join(os.path.dirname(chrome), ".stealth-manifest.json")
    try:
        with open(manifest) as f:
            return json.load(f).get("patches", [])
    except (OSError, ValueError):
        return []


PROBE_JS = """
return {
  screen: {w: screen.width, h: screen.height, aw: screen.availWidth, ah: screen.availHeight, cd: screen.colorDepth},
  win: {iw: innerWidth, ih: innerHeight, ow: outerWidth, oh: outerHeight},
  nav: {hc: navigator.hardwareConcurrency, dm: (typeof navigator.deviceMemory === 'number' ? navigator.deviceMemory : null)},
  mq_device_w: matchMedia('(device-width: ' + screen.width + 'px)').matches,
  mq_device_h: matchMedia('(device-height: ' + screen.height + 'px)').matches
};
"""

WORKER_PROBE_JS = """
const done = arguments[arguments.length - 1];
const blob = new Blob(['postMessage(navigator.hardwareConcurrency)'], {type: 'application/javascript'});
const w = new Worker(URL.createObjectURL(blob));
w.onmessage = e => { w.terminate(); done(e.data); };
setTimeout(() => done(null), 5000);
"""


class TestProfileCoherence(unittest.TestCase):
    """Geometry and hardware surfaces must agree with the seeded profile."""

    def setUp(self):
        self.origin = _start_origin()
        self.port = self.origin.server_address[1]
        self._saved_seed = os.environ.get("STEALTH_PROFILE_SEED")

    def tearDown(self):
        self.origin.shutdown()
        if self._saved_seed is None:
            os.environ.pop("STEALTH_PROFILE_SEED", None)
        else:
            os.environ["STEALTH_PROFILE_SEED"] = self._saved_seed

    def _launch(self, seed):
        if seed is None:
            os.environ.pop("STEALTH_PROFILE_SEED", None)
        else:
            os.environ["STEALTH_PROFILE_SEED"] = str(seed)
        driver = utils.get_webdriver()
        driver.get(f"http://127.0.0.1:{self.port}/")
        return driver

    def _probe(self, driver):
        probe = driver.execute_script(PROBE_JS)
        probe["worker_hc"] = driver.execute_async_script(WORKER_PROBE_JS)
        return probe

    def _expected_cores(self, profile):
        try:
            available = len(os.sched_getaffinity(0))
        except (OSError, AttributeError):
            available = os.cpu_count() or profile.cores
        return min(profile.cores, available)

    def _assert_profile_coherent(self, probe, profile, strict_avail: bool):
        scr, win, nav = probe["screen"], probe["win"], probe["nav"]

        # physical screen identity (CDP screenWidth/screenHeight)
        self.assertEqual(scr["w"], profile.width, "screen.width must be the profile's physical width")
        self.assertEqual(scr["h"], profile.height, "screen.height must be the profile's physical height")
        self.assertEqual(scr["cd"], 24)

        # maximized-window coherence: viewport fits the work area exactly
        self.assertEqual(win["iw"], profile.width, "innerWidth must match the work-area width")
        self.assertEqual(win["ih"], profile.avail_height, "innerHeight must match the work-area height")
        self.assertLessEqual(win["ih"], scr["ah"], "inner height must never exceed the work area")

        # media queries evaluate against the same dimensions
        self.assertTrue(probe["mq_device_w"], "device-width media query must match screen.width")
        self.assertTrue(probe["mq_device_h"], "device-height media query must match screen.height")

        # core count is the real affinity-driven value
        expected_cores = self._expected_cores(profile)
        self.assertEqual(nav["hc"], expected_cores, "hardwareConcurrency must be the clamped profile core count")
        if probe["worker_hc"] is not None:
            self.assertEqual(probe["worker_hc"], nav["hc"], "worker hardwareConcurrency must match main realm")

        # avail work area: strict only when the binary carries Patch 18
        if strict_avail:
            self.assertEqual(scr["aw"], profile.avail_width, "availWidth must be the work-area width (Patch 18)")
            self.assertEqual(scr["ah"], profile.avail_height, "availHeight must be screen height minus panel (Patch 18)")
            if nav["dm"] is not None:
                self.assertEqual(
                    nav["dm"],
                    profile.ram_gb,
                    "deviceMemory must carry the coherent profile RAM class (Patch 18)",
                )
        else:
            # pre-patch binary: avail follows the physical screen naturally
            self.assertLessEqual(scr["ah"], scr["h"], "availHeight must never exceed screen height")

    def test_seeded_profiles_are_coherent(self):
        strict_avail = "screen-avail" in _manifest_patches()
        if not strict_avail:
            print("\n  binary manifest lacks screen-avail - avail assertions are record-only until rebuild")
        for seed in (SEED_LAPTOP, SEED_KDE):
            profile = select_profile(seed)
            driver = self._launch(seed)
            try:
                probe = self._probe(driver)
            finally:
                driver.quit()
            print(f"\n  seed {seed} -> {profile.name}: probe={json.dumps(probe, sort_keys=True)}")
            print(f"    deviceMemory observed: {probe['nav']['dm']} (observation only - not profile-controlled)")
            with self.subTest(seed=seed, profile=profile.name):
                self._assert_profile_coherent(probe, profile, strict_avail)

    def test_unseeded_launch_is_internally_coherent(self):
        strict_avail = "screen-avail" in _manifest_patches()
        driver = self._launch(None)
        try:
            probe = self._probe(driver)
        finally:
            driver.quit()
        print(f"\n  unseeded probe={json.dumps(probe, sort_keys=True)}")
        scr, win, nav = probe["screen"], probe["win"], probe["nav"]
        # internal coherence without asserting specific values: geometry must
        # form a plausible maximized-window shape on some display
        self.assertGreaterEqual(scr["w"], 1024)
        self.assertGreaterEqual(scr["h"], 700)
        self.assertEqual(win["iw"], scr["w"], "innerWidth tracks the profile width")
        self.assertLessEqual(win["ih"], scr["ah"] if strict_avail else scr["h"])
        self.assertGreaterEqual(nav["hc"], 2)
        self.assertTrue(probe["mq_device_w"])
        # the unseeded geometry must correspond to some pool member shape
        from flaresolverr.stealth_profile import PROFILE_POOL

        shapes = {(p.width, p.height) for p in PROFILE_POOL}
        self.assertIn((scr["w"], scr["h"]), shapes, "unseeded screen geometry must be a pool member shape")


if __name__ == "__main__":
    unittest.main()
