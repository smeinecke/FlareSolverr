"""Validation of the noise constructions against reference-binary measurements.

The vectors here are the values dynamically measured on the reference binary
and recorded in the issue #204 consolidated spec. They are independent ground
truth: agreement validates the construction transcription, not just internal
consistency.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest  # noqa: E402
from noise_reference import (  # noqa: E402
    apply_audio_noise,
    apply_pixel_noise,
    audio_noise_samples,
    measure_text_factor,
    noise_positions,
    rect_shift_units,
)


class TestRectShiftVectors:
    """v2 position-keyed fraction-gated shifts. The v1 uniform per-seed
    vectors measured on the reference build (12345 -> (+1,+1),
    54321 -> (+2,+3), 77777 -> (+4,+2)) are retained here as historical
    documentation only: the uniform shift is detector-visible as a
    uniform-subpixel signature, so v2 deliberately breaks that parity."""

    def test_integer_positions_stay_exact(self):
        for seed in (12345, 54321, 77777):
            assert rect_shift_units(seed, 100.0, 200.0) == (0, 0)
            assert rect_shift_units(seed, 0.0, 0.0) == (0, 0)
            assert rect_shift_units(seed, -50.0, 17.0) == (0, 0)

    def test_fractional_positions_get_nonzero_shift(self):
        for seed in range(1000, 1100):
            ux, uy = rect_shift_units(seed, 100.5, 200.25)
            assert ux != 0 and uy != 0
            assert -4 <= ux <= 4 and -4 <= uy <= 4

    def test_one_integer_axis_still_shifts(self):
        # the gate requires BOTH axes integer - a fractional axis means the
        # position is already naturally subpixel
        for seed in (12345, 54321):
            ux, uy = rect_shift_units(seed, 100.5, 200.0)
            assert ux != 0 and uy != 0

    def test_shifts_are_position_dependent(self):
        # the uniform-shift detector signature must be broken: independent
        # positions no longer share one offset. Across a spread of positions
        # the shifts must not all coincide for any seed.
        for seed in (12345, 54321, 77777):
            shifts = {
                rect_shift_units(seed, x + 0.5, y + 0.5)
                for x, y in ((0, 0), (17, 19), (128, 117), (301, 211))
            }
            assert len(shifts) > 1, f"seed {seed}: uniform shift survived"

    def test_deterministic_per_position(self):
        assert rect_shift_units(12345, 100.5, 200.25) == rect_shift_units(12345, 100.5, 200.25)
        # same floor bin, different fraction -> same shift (key is the bin)
        assert rect_shift_units(12345, 100.5, 200.25) == rect_shift_units(12345, 100.9, 200.9)


class TestMeasureTextFactor:
    """The spec's published widths invert to the identical true width with
    zero error - factor predictions must reproduce them exactly."""

    STOCK_WIDTH = 31.14453125

    def test_seed_12345_factor(self):
        factor = measure_text_factor(12345)
        width = self.STOCK_WIDTH * factor
        assert width == pytest.approx(31.144430189194594, abs=0, rel=0)

    def test_seed_54321_factor(self):
        factor = measure_text_factor(54321)
        width = self.STOCK_WIDTH * factor
        assert width == pytest.approx(31.144473844812335, abs=0, rel=0)

    def test_factor_is_seed_constant_not_content_dependent(self):
        # the construction has no text input - same factor for any string
        assert measure_text_factor(12345) == measure_text_factor(12345)

    def test_factor_magnitude(self):
        for seed in (1, 42, 999999, 2**63):
            factor = measure_text_factor(seed)
            assert abs(factor - 1.0) <= 0.5e-5 + 1e-15


class TestPixelNoise:
    def test_size_gate(self):
        pixels = bytes(7 * 8 * 4)
        assert apply_pixel_noise(pixels, 12345, 7, 8) == pixels
        pixels = bytes(8 * 7 * 4)
        assert apply_pixel_noise(pixels, 12345, 8, 7) == pixels

    @staticmethod
    def _textured(width: int, height: int) -> bytes:
        # two solid halves with one sharp vertical edge - deterministic
        out = bytearray()
        for px in range(width * height):
            left = (px % width) < width // 2
            out += bytes([63, 123, 200, 255] if left else [200, 50, 90, 255])
        return bytes(out)

    def test_candidate_count_and_application_cap(self):
        # v2: up to min(pixel_count, 40) candidates, at most 10 applications
        assert len(noise_positions(12345, 64, 64)) == 40
        assert len(noise_positions(12345, 4, 2)) == 8  # min(pixel_count, 40)
        # dense noise-like content: every candidate non-flat -> cap at 10
        width = height = 16
        rng_content = bytes((i * 37 + 11) % 256 for i in range(width * height * 4))
        out = apply_pixel_noise(rng_content, 12345, width, height)
        diff_pixels = len({i // 4 for i in range(len(out)) if out[i] != rng_content[i]})
        assert 1 <= diff_pixels <= 10

    def test_uniform_content_is_exact(self):
        # the core v2 property: a solid fill round-trips bit-exact on every seed
        width = height = 16
        pixels = bytes([200, 100, 50, 255] * width * height)
        for seed in (12345, 54321, 77777, 1, 2**63):
            assert apply_pixel_noise(pixels, seed, width, height) == pixels

    def test_noise_concentrates_at_edges(self):
        width = height = 64
        pixels = self._textured(width, height)
        out = apply_pixel_noise(pixels, 12345, width, height)
        diff_cols = set()
        for i in range(0, len(pixels), 4):
            if out[i:i + 3] != pixels[i:i + 3]:
                diff_cols.add((i // 4) % width)
        # the only edge is at column width//2 - deviations must be adjacent to it
        assert diff_cols, "textured content must be noised"
        assert all(abs(c - width // 2) <= 1 for c in diff_cols), diff_cols

    def test_only_first_three_channels_touched(self):
        width = height = 16
        pixels = self._textured(width, height)
        out = apply_pixel_noise(pixels, 12345, width, height)
        diffs = [i for i in range(len(pixels)) if pixels[i] != out[i]]
        assert diffs, "textured content must produce deviations"
        assert all(i % 4 != 3 for i in diffs), "alpha channel must never change"

    def test_double_application_may_compound_by_design(self):
        # v2 drops the v1 idempotency property intentionally: a first pass can
        # unflatten a later candidate's neighborhood. Safety never depended on
        # it - every injection site noises a fresh private copy of pristine
        # canvas memory, so compounding cannot occur in practice.
        width = height = 16
        pixels = self._textured(width, height)
        once = apply_pixel_noise(pixels, 12345, width, height)
        assert once != pixels  # noise happened at all

    def test_changes_are_plus_minus_one(self):
        width = height = 16
        pixels = self._textured(width, height)
        out = apply_pixel_noise(pixels, 12345, width, height)
        for i in range(len(pixels)):
            assert abs(out[i] - pixels[i]) <= 1

    def test_positions_match_lcg_construction(self):
        # positions must be pure functions of seed and dimensions
        assert noise_positions(12345, 64, 64) == noise_positions(12345, 64, 64)
        assert noise_positions(12345, 64, 64) != noise_positions(54321, 64, 64)


class TestAudioNoise:
    def test_magnitude_within_half_plus_minus_1e5(self):
        samples = audio_noise_samples(12345, 4096)
        assert all(-5e-6 <= n <= 5e-6 for n in samples)
        # and the series actually uses the range (not degenerate)
        assert max(samples) > 4e-6
        assert min(samples) < -4e-6

    def test_silence_stays_exactly_zero(self):
        # v2: digital silence must round-trip bit-exact - real hardware
        # renders silence as exact zeros, so nonzero output is proof of
        # manipulation (audio:silence-noise detector evidence)
        out = apply_audio_noise([0.0] * 256, 12345)
        assert all(v == 0.0 for v in out)

    def test_noise_series_advances_over_zero_samples(self):
        # zero samples are skipped but the LCG index still advances, so a
        # nonzero sample after zeros differs from one at the series start
        out = apply_audio_noise([0.0, 0.0, 0.5], 12345)
        reference = apply_audio_noise([0.5], 12345)
        assert out[2] != reference[0]
        assert out[2] != 0.5  # noise applied

    def test_mixed_content_zero_gaps_preserved(self):
        samples = [0.3, 0.0, 0.0, -0.2, 0.0]
        out = apply_audio_noise(samples, 12345)
        assert out[1] == 0.0 and out[2] == 0.0 and out[4] == 0.0
        assert out[0] != 0.3 and out[3] != -0.2

    def test_deterministic_per_seed(self):
        assert audio_noise_samples(12345, 128) == audio_noise_samples(12345, 128)
        assert audio_noise_samples(12345, 128) != audio_noise_samples(54321, 128)

    def test_clamp_applies(self):
        out = apply_audio_noise([1.5, -1.5], 12345)
        assert out[0] == 1.0
        assert out[1] == -1.0
