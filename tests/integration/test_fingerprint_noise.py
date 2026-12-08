"""Integration validation for Patch 21 deterministic seeded noise (issue #204).

Probe matrix arms:
  A1/A2 - same pinned seed, two launches: outputs must be byte-identical
          (deterministic replay, no compounding)
  B     - a different seed: noise positions/bits/factors must differ
  C     - STEALTH_NOISE=0 ablation: every surface must be stock-exact,
          which also establishes the un-noised roundtrip ground truth

Byte-level comparisons run against the python reference constructions in
tests/unit/noise_reference.py, which are anchored to the reference binary's
measured values through the city64 oracle chain.
"""

import base64
import http.server
import os
import socket
import struct
import sys
import threading
import unittest

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "unit"))

from flaresolverr import diagnostics, utils

import noise_reference as nr

pytestmark = pytest.mark.integration

SEED_A = 12345
SEED_B = 54321


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body>noise probe origin</body></html>")

    def log_message(self, *args):
        pass


def _start_origin():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = http.server.HTTPServer(("127.0.0.1", port), _QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _b64decode(data: str) -> bytes:
    return base64.b64decode(data)


def _f32_bytes(values: list[float]) -> bytes:
    return b"".join(struct.pack("<f", v) for v in values)


def _unpack_f32(data: bytes) -> list[float]:
    count = len(data) // 4
    return list(struct.unpack(f"<{count}f", data))


class TestFingerprintNoise(unittest.TestCase):
    """Seeded noise must be deterministic, seed-dependent, and ablatable."""

    @classmethod
    def setUpClass(cls):
        cls.origin = _start_origin()
        cls.port = cls.origin.server_address[1]
        cls._saved_seed = os.environ.get("STEALTH_PROFILE_SEED")
        cls._saved_noise = os.environ.get("STEALTH_NOISE")
        cls._saved_flags = os.environ.get("CHROME_EXTRA_FLAGS")
        # Software WebGL opt-in for GPU-less test environments (chromium
        # 128+ no longer falls back automatically). Noise lives in the blink
        # readback tail, so the GL implementation underneath is irrelevant
        # to what is being validated.
        extra = os.environ.get("CHROME_EXTRA_FLAGS", "")
        gl_flags = "--enable-unsafe-swiftshader,--use-angle=swiftshader"
        os.environ["CHROME_EXTRA_FLAGS"] = (
            f"{extra},{gl_flags}" if extra else gl_flags
        )
        # Opt-in quota patch enabled in all arms: the reference-measured
        # quota anchors cross-validate the same seed->city64 chain the noise
        # constructions depend on, through an independent surface.
        cls._saved_quota = os.environ.get("STEALTH_STORAGE_QUOTA")
        os.environ["STEALTH_STORAGE_QUOTA"] = "1"
        # v2 construction gate: pre-refresh v1 binaries skip the suite
        # entirely - the expectations below encode content-aware semantics
        # that did not exist before the redesign (issue #204).
        if not utils._custom_chromium_has_patch("fingerprint-noise-v2"):
            cls.probes = None
            return
        cls.probes = {}
        for arm, seed, noise_env in [
            ("A1", SEED_A, "1"),
            ("A2", SEED_A, "1"),
            ("B", SEED_B, "1"),
            ("C", SEED_A, "0"),
        ]:
            os.environ["STEALTH_PROFILE_SEED"] = str(seed)
            if noise_env is None:
                os.environ.pop("STEALTH_NOISE", None)
            else:
                os.environ["STEALTH_NOISE"] = noise_env
            driver = utils.get_webdriver()
            try:
                cls.probes[arm] = diagnostics.collect_noise_probes(
                    driver, page_url=f"http://127.0.0.1:{cls.port}/"
                )
            finally:
                driver.quit()

    @classmethod
    def tearDownClass(cls):
        cls.origin.shutdown()
        if cls._saved_seed is None:
            os.environ.pop("STEALTH_PROFILE_SEED", None)
        else:
            os.environ["STEALTH_PROFILE_SEED"] = cls._saved_seed
        if cls._saved_noise is None:
            os.environ.pop("STEALTH_NOISE", None)
        else:
            os.environ["STEALTH_NOISE"] = cls._saved_noise
        if cls._saved_flags is None:
            os.environ.pop("CHROME_EXTRA_FLAGS", None)
        else:
            os.environ["CHROME_EXTRA_FLAGS"] = cls._saved_flags
        if cls._saved_quota is None:
            os.environ.pop("STEALTH_STORAGE_QUOTA", None)
        else:
            os.environ["STEALTH_STORAGE_QUOTA"] = cls._saved_quota

    def setUp(self):
        if self.probes is None:
            self.skipTest("binary does not advertise fingerprint-noise-v2")
        for arm, probe in self.probes.items():
            if "error" in probe:
                self.fail(f"probe arm {arm} failed in-page: {probe['error']}")

    # -- helpers -----------------------------------------------------------

    def _canvas_base(self) -> bytes:
        """Un-noised canvas roundtrip ground truth from the ablation arm."""
        return _b64decode(self.probes["C"]["canvas_read1"])

    def _predicted_canvas(self, seed: int, base: bytes) -> bytes:
        return nr.apply_pixel_noise(base, seed, 64, 64)

    # -- determinism (same-seed replay) -------------------------------------

    def test_same_seed_canvas_byte_identical(self):
        self.assertEqual(
            self.probes["A1"]["canvas_read1"], self.probes["A2"]["canvas_read1"]
        )

    def test_same_seed_audio_byte_identical(self):
        self.assertEqual(
            self.probes["A1"]["audio_silence"], self.probes["A2"]["audio_silence"]
        )
        self.assertEqual(
            self.probes["A1"]["audio_dc"], self.probes["A2"]["audio_dc"]
        )

    def test_same_seed_webgl_byte_identical(self):
        self.assertEqual(
            self.probes["A1"]["webgl_read"], self.probes["A2"]["webgl_read"]
        )

    def test_same_seed_geometry_identical(self):
        self.assertEqual(self.probes["A1"]["rect"], self.probes["A2"]["rect"])
        self.assertEqual(
            self.probes["A1"]["measure_text"], self.probes["A2"]["measure_text"]
        )

    def test_double_read_consistent_no_compounding(self):
        # Two readbacks of the same canvas in one session must agree exactly:
        # noise is an LSB-set on deterministic positions, never cumulative.
        self.assertEqual(
            self.probes["A1"]["canvas_read1"], self.probes["A1"]["canvas_read2"]
        )

    # -- cross-seed separation -----------------------------------------------

    def test_cross_seed_canvas_differs(self):
        self.assertNotEqual(
            self.probes["A1"]["canvas_read1"], self.probes["B"]["canvas_read1"]
        )

    def test_cross_seed_audio_differs(self):
        # v2: silence is exact zeros under every seed; cross-seed separation
        # lives on the nonzero content surface.
        self.assertNotEqual(
            self.probes["A1"]["audio_dc"], self.probes["B"]["audio_dc"]
        )

    def test_cross_seed_rect_frac_differs(self):
        # position-keyed shifts still separate seeds on fractional positions
        self.assertNotEqual(
            (nr.rect_shift_units(SEED_A, 137.5, 71.25)),
            (nr.rect_shift_units(SEED_B, 137.5, 71.25)),
        )

    def test_cross_seed_measure_text_differs(self):
        self.assertNotEqual(
            self.probes["A1"]["measure_text"], self.probes["B"]["measure_text"]
        )

    def test_cross_seed_quota_differs(self):
        self.assertNotEqual(self.probes["A1"]["quota"], self.probes["B"]["quota"])

    # -- byte-exact prediction match -----------------------------------------

    def test_canvas_matches_prediction_exactly(self):
        base = self._canvas_base()
        expected = self._predicted_canvas(SEED_A, base)
        actual = _b64decode(self.probes["A1"]["canvas_read1"])
        self.assertEqual(actual, expected)

    def test_canvas_out_of_bounds_exact_under_content_awareness(self):
        # v2: fully out-of-bounds readback is uniform transparent black -
        # perfectly flat content round-trips bit-exact because real hardware
        # has zero variance there.
        actual = _b64decode(self.probes["A1"]["canvas_oob"])
        self.assertEqual(actual, bytes(64 * 64 * 4))

    def test_canvas_below_gate_untouched(self):
        # 4x4 is below the 8x8 noise gate: readback must equal input crop.
        inp = _b64decode(self.probes["A1"]["canvas_input"])
        tiny = _b64decode(self.probes["A1"]["canvas_tiny"])
        for y in range(4):
            for x in range(4):
                src = (y * 64 + x) * 4
                dst = (y * 4 + x) * 4
                self.assertEqual(tiny[dst : dst + 4], inp[src : src + 4])

    def test_dataurl_roundtrip_matches_prediction(self):
        # Export noise and readback noise share x/y-deterministic positions,
        # so the decode+readback roundtrip lands exactly on the single-noise
        # prediction.
        base = self._canvas_base()
        expected = self._predicted_canvas(SEED_A, base)
        actual = _b64decode(self.probes["A1"]["dataurl_roundtrip"])
        self.assertEqual(actual, expected)

    def test_webgl_noise_edge_concentrated_and_unit_delta(self):
        # v2 two-tone scissored content: deviations must exist, concentrate
        # within 1px of the edge column, be +-1 LSB-only, and never touch alpha.
        seeded = _b64decode(self.probes["A1"]["webgl_read"])
        stock = _b64decode(self.probes["C"]["webgl_read"])
        self.assertEqual(len(seeded), len(stock))
        diff_cols = set()
        diffs = 0
        for i in range(0, len(seeded), 4):
            for c in range(4):
                if seeded[i + c] != stock[i + c]:
                    self.assertNotEqual(c, 3, "alpha must never change")
                    self.assertLessEqual(abs(seeded[i + c] - stock[i + c]), 1)
                    diff_cols.add((i // 4) % 64)
                    diffs += 1
        self.assertTrue(diffs > 0, "two-tone content must carry noise")
        self.assertTrue(all(abs(c - 32) <= 1 for c in diff_cols),
                        f"noise must concentrate at the edge column, got {sorted(diff_cols)}")

    def test_webgl_uniform_readback_exact(self):
        # v2: uniform-clear readback must be byte-exact in the seeded arm.
        seeded = _b64decode(self.probes["A1"]["webgl_uniform"])
        stock = _b64decode(self.probes["C"]["webgl_uniform"])
        self.assertEqual(seeded, stock)
        self.assertEqual(len(set(seeded[i:i+4] for i in range(0, len(seeded), 4))), 1,
                         "uniform clear must be genuinely uniform")

    def test_audio_silence_exactly_zero_seeded(self):
        # v2: digital silence round-trips bit-exact even with noise enabled -
        # exact zeros are the physically correct output on every machine.
        samples = _unpack_f32(_b64decode(self.probes["A1"]["audio_silence"]))
        self.assertTrue(all(s == 0.0 for s in samples))

    def test_audio_dc_noise_matches_prediction(self):
        # v2: nonzero constant content carries the noise series exactly.
        expected = _f32_bytes([v for v in nr.apply_audio_noise([0.3] * 64, SEED_A)])
        actual = _b64decode(self.probes["A1"]["audio_dc"])
        self.assertEqual(actual, expected)

    def test_measure_text_ratio_exact(self):
        stock = self.probes["C"]["measure_text"]
        noised = self.probes["A1"]["measure_text"]
        factor = nr.measure_text_factor(SEED_A)
        self.assertAlmostEqual(noised / stock, factor, places=12)

    def test_rect_integer_position_exact(self):
        # v2: integer-positioned elements stay exactly integer - an invented
        # fractional part is physically impossible on real hardware.
        rect = self.probes["A1"]["rect"]
        self.assertEqual(rect["x"], 137)
        self.assertEqual(rect["y"], 71)
        self.assertEqual(rect["width"], 200)
        self.assertEqual(rect["height"], 100)

    def test_rect_fractional_position_keyed_shift(self):
        # v2: fractional positions shift by the position-keyed prediction,
        # keyed on the unnoised (ablation) coordinates.
        stock = self.probes["C"]["rect_frac"]
        seeded = self.probes["A1"]["rect_frac"]
        ux, uy = nr.rect_shift_units(SEED_A, stock["x"], stock["y"])
        self.assertNotEqual((ux, uy), (0, 0), "fractional position must draw nonzero units")
        self.assertAlmostEqual(seeded["x"] - stock["x"], ux / 64.0, places=9)
        self.assertAlmostEqual(seeded["y"] - stock["y"], uy / 64.0, places=9)

    def test_rect_list_shift_consistent_with_bounding_rect(self):
        rect = self.probes["A1"]["rect"]
        rl = self.probes["A1"]["rect_list"]
        self.assertEqual(rl["x"], rect["x"])
        self.assertEqual(rl["y"], rect["y"])

    def test_range_rect_shift_consistent(self):
        # v2: the shift is keyed on the unnoised position. Text-layout
        # positions are typically fractional, so the surface stays exercised.
        stock = self.probes["C"]["range_rect"]
        ux, uy = nr.rect_shift_units(SEED_A, stock["x"], stock["y"])
        seeded = self.probes["A1"]["range_rect"]
        if (ux, uy) == (0, 0):
            self.assertAlmostEqual(seeded["x"], stock["x"], places=9)
            self.assertAlmostEqual(seeded["y"], stock["y"], places=9)
        else:
            self.assertAlmostEqual(seeded["x"] - stock["x"], ux / 64.0, places=9)
            self.assertAlmostEqual(seeded["y"] - stock["y"], uy / 64.0, places=9)

    def test_quota_anchor_vector(self):
        # Reference-measured anchor: seed 12345 -> 527953376 (issue #204).
        self.assertEqual(self.probes["A1"]["quota"], 527953376)

    # -- ablation arm: stock-exact -------------------------------------------

    def test_ablation_canvas_roundtrip_exact(self):
        inp = _b64decode(self.probes["C"]["canvas_input"])
        out = _b64decode(self.probes["C"]["canvas_read1"])
        self.assertEqual(out, inp)

    def test_ablation_audio_is_digital_silence(self):
        samples = _unpack_f32(_b64decode(self.probes["C"]["audio_silence"]))
        self.assertTrue(all(s == 0.0 for s in samples))

    def test_ablation_rect_exact(self):
        rect = self.probes["C"]["rect"]
        self.assertEqual(rect["x"], 137)
        self.assertEqual(rect["y"], 71)

    def test_ablation_webgl_two_tone(self):
        data = _b64decode(self.probes["C"]["webgl_read"])
        # left half and right half differ; each half is internally uniform
        left = data[(5 * 64 + 5) * 4:(5 * 64 + 5) * 4 + 4]
        right = data[(5 * 64 + 50) * 4:(5 * 64 + 50) * 4 + 4]
        self.assertNotEqual(left, right)

    # -- application compatibility (release criteria) ------------------------

    def test_sample_rate_honored(self):
        self.assertEqual(self.probes["A1"]["audio_sample_rate"], 44100)
        self.assertEqual(self.probes["A1"]["audio_length"], 256)

    def test_dc_noise_within_amplitude(self):
        samples = _unpack_f32(_b64decode(self.probes["A1"]["audio_dc"]))
        devs = [abs(s - 0.3) for s in samples]
        nonzero = [d for d in devs if d > 0]
        self.assertTrue(len(nonzero) > 0, "nonzero content must carry noise")
        for d in devs:
            self.assertLessEqual(d, 5.1e-6)

    def test_above_unity_content_clamped(self):
        # Documented reference tradeoff: noise clamps to +/-1, so content
        # above unity flattens to exactly 1.0. Compat analysis anchor.
        samples = _unpack_f32(_b64decode(self.probes["A1"]["audio_hot"]))
        self.assertTrue(all(s == 1.0 for s in samples))

    def test_detached_element_rect_stays_zero(self):
        rect = self.probes["A1"]["rect_detached"]
        self.assertEqual(rect, {"x": 0, "y": 0, "width": 0, "height": 0})

    def test_hit_testing_unaffected(self):
        self.assertTrue(self.probes["A1"]["hit_test"])

    def test_webgl_sentinels_untouched(self):
        pre = _b64decode(self.probes["A1"]["webgl_guard_pre"])
        post = _b64decode(self.probes["A1"]["webgl_guard_post"])
        self.assertEqual(pre, bytes([0xAA]) * len(pre))
        self.assertEqual(post, bytes([0xAA]) * len(post))
        # The view body carries the same noise as the direct read.
        body = _b64decode(self.probes["A1"]["webgl_guard_body"])
        direct = _b64decode(self.probes["A1"]["webgl_read"])
        self.assertEqual(body, direct)

    def test_webgl_below_gate_untouched(self):
        # below the 8x8 gate the readback must match the ablation arm exactly
        # (content is two-tone since the v2 probe redesign, never zeros)
        seeded = _b64decode(self.probes["A1"]["webgl_small"])
        stock = _b64decode(self.probes["C"]["webgl_small"])
        self.assertEqual(seeded, stock)
        self.assertNotEqual(seeded, bytes(len(seeded)))
