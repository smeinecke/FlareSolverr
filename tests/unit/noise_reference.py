"""Python reference implementations of the Patch 21 noise constructions.

These mirror the C++ helpers in chromium-patches/patches/stealth_noise.h
exactly (same constants, same arithmetic widths) and exist for two reasons:

1. Regression-anchoring the constructions against the values measured on the
   reference binary (issue #204 consolidated spec).
2. Predicting expected browser outputs in runtime validation, so the dev
   binary's behavior can be compared bit-exactly against the design.

The city64 primitive is validated independently against a standalone build
of the verbatim libc++ source (see TestCityHash64Reference oracle vectors).
"""

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from flaresolverr.stealth_profile import cityhash64_libcxx

LCG_MUL = 0x17385CA9
LCG_ADD = 0x47502932
MASK32 = 0xFFFFFFFF


def _lo32(h: int) -> int:
    return h & MASK32


def _noise_step(i: int, lo: int) -> int:
    return ((i ^ lo) * LCG_MUL + LCG_ADD) & MASK32


def noise_positions(seed: int, width: int, height: int) -> list[tuple[int, int, int, int, int]]:
    """Canvas/WebGL pixel noise positions and target LSBs.

    Returns a list of (x, y, bit0, bit1, bit2) tuples, one per iteration
    (up to min(pixel_count, 10), duplicates possible by construction).
    """
    pixel_count = width * height
    seed_str = str(seed)
    lo = _lo32(cityhash64_libcxx((seed_str + "_pos").encode()))
    out = []
    for i in range(min(pixel_count, 10)):
        d = _noise_step(i, lo)
        pos = d % pixel_count
        x = pos % width
        y = pos // width
        h2 = cityhash64_libcxx((seed_str + "_" + str(x) + "_" + str(y)).encode())
        out.append((x, y, h2 & 1, (h2 >> 1) & 1, (h2 >> 2) & 1))
    return out


def apply_pixel_noise(pixels: bytes, seed: int, width: int, height: int) -> bytes:
    """Apply the LSB-set noise to a tightly packed RGBA byte buffer."""
    if width < 8 or height < 8:
        return bytes(pixels)
    data = bytearray(pixels)
    for x, y, b0, b1, b2 in noise_positions(seed, width, height):
        base = (y * width + x) * 4
        data[base] = (data[base] & 0xFE) | b0
        data[base + 1] = (data[base + 1] & 0xFE) | b1
        data[base + 2] = (data[base + 2] & 0xFE) | b2
    return bytes(data)


def measure_text_factor(seed: int) -> float:
    """Per-seed constant measureText width factor."""
    h = cityhash64_libcxx((str(seed) + "clientrects_noise_x").encode())
    return 1.0 + (_lo32(h) / 4294967295.0 - 0.5) * 1e-5


def rect_shift_units(seed: int) -> tuple[int, int]:
    """Signed shift units in {-4..-1, +1..+4} for x and y."""

    def units(axis: str) -> int:
        v = cityhash64_libcxx((str(seed) + "offset_" + axis).encode()) & 7
        return v + (1 if v >= 4 else 0) - 4

    return units("x"), units("y")


def rect_shift_px(seed: int) -> tuple[float, float]:
    ux, uy = rect_shift_units(seed)
    return ux / 64.0, uy / 64.0


def _f32(value: float) -> float:
    """Round-trip through float32 precision."""
    return struct.unpack("f", struct.pack("f", value))[0]


def audio_noise_samples(seed: int, count: int) -> list[float]:
    """The per-sample noise series (float32 arithmetic), before clamping."""
    lo = _lo32(cityhash64_libcxx((str(seed) + "audio").encode()))
    out = []
    inv = _f32(2.3283064365386962890625e-10)  # 2^-32 as float32
    for i in range(count):
        d = _noise_step(i & MASK32, lo)
        noise = _f32(_f32(_f32(float(d)) * inv - _f32(0.5)) * _f32(1e-5))
        out.append(noise)
    return out


def apply_audio_noise(samples: list[float], seed: int) -> list[float]:
    """Noise + clamp applied to a sample series."""
    noise = audio_noise_samples(seed, len(samples))
    out = []
    for s, n in zip(samples, noise):
        v = _f32(s + n)
        out.append(-1.0 if v < -1.0 else (1.0 if v > 1.0 else v))
    return out
