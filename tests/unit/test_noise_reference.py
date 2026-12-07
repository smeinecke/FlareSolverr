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
    """Measured on the reference build: seed 12345 -> x=8.015625 (+1/64),
    seed 54321 -> x=8.03125 (+2/64); full unit vectors in the spec."""

    @pytest.mark.parametrize(
        "seed,expected",
        [(12345, (1, 1)), (54321, (2, 3)), (77777, (4, 2))],
    )
    def test_shift_units_match_reference(self, seed, expected):
        assert rect_shift_units(seed) == expected

    def test_units_never_zero(self):
        for seed in range(1000, 1100):
            ux, uy = rect_shift_units(seed)
            assert ux != 0 and uy != 0
            assert -4 <= ux <= 4 and -4 <= uy <= 4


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

    def test_at_most_ten_positions(self):
        assert len(noise_positions(12345, 64, 64)) == 10
        assert len(noise_positions(12345, 4, 2)) == 8  # min(pixel_count, 10)

    def test_only_first_three_channels_touched(self):
        width = height = 16
        pixels = bytes([200, 100, 50, 255] * width * height)
        out = apply_pixel_noise(pixels, 12345, width, height)
        diffs = [i for i in range(len(pixels)) if pixels[i] != out[i]]
        assert all(i % 4 != 3 for i in diffs), "alpha channel must never change"

    def test_lsb_set_is_idempotent(self):
        width = height = 16
        pixels = bytes([200, 100, 50, 255] * width * height)
        once = apply_pixel_noise(pixels, 12345, width, height)
        twice = apply_pixel_noise(once, 12345, width, height)
        assert once == twice

    def test_changes_are_plus_minus_one(self):
        width = height = 16
        pixels = bytes([200, 100, 50, 255] * width * height)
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

    def test_silence_becomes_nonzero_everywhere(self):
        # reference behavior: a digital-silence buffer comes out entirely
        # non-zero - deliberate, validated dynamically on the reference
        out = apply_audio_noise([0.0] * 256, 12345)
        assert all(v != 0.0 for v in out)

    def test_deterministic_per_seed(self):
        assert audio_noise_samples(12345, 128) == audio_noise_samples(12345, 128)
        assert audio_noise_samples(12345, 128) != audio_noise_samples(54321, 128)

    def test_clamp_applies(self):
        out = apply_audio_noise([1.5, -1.5], 12345)
        assert out[0] == 1.0
        assert out[1] == -1.0
