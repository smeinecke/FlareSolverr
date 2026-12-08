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
    """Canvas/WebGL pixel noise candidate positions and target LSBs.

    Returns a list of (x, y, bit0, bit1, bit2) tuples, one per iteration
    (up to min(pixel_count, 10), duplicates possible by construction).
    These are the candidates - content-aware gating happens in
    apply_pixel_noise against the live buffer. v2 draws up to
    min(pixel_count, 40) candidates; the application cap of 10 is
    enforced in apply_pixel_noise.
    """
    pixel_count = width * height
    seed_str = str(seed)
    lo = _lo32(cityhash64_libcxx((seed_str + "_pos").encode()))
    out = []
    for i in range(min(pixel_count, 40)):
        d = _noise_step(i, lo)
        pos = d % pixel_count
        x = pos % width
        y = pos // width
        h2 = cityhash64_libcxx((seed_str + "_" + str(x) + "_" + str(y)).encode())
        out.append((x, y, h2 & 1, (h2 >> 1) & 1, (h2 >> 2) & 1))
    return out


def _is_flat(data: bytearray, x: int, y: int, width: int, height: int) -> bool:
    """True when the pixel at (x, y) is byte-identical (all 4 channels) to
    every in-bounds 4-neighbor - mirrors the C++ flatness gate exactly."""
    center = (y * width + x) * 4
    cvals = data[center:center + 4]
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        nx, ny = x + dx, y + dy
        if nx < 0 or ny < 0 or nx >= width or ny >= height:
            continue
        base = (ny * width + nx) * 4
        if data[base:base + 4] != cvals:
            return False
    return True


def apply_pixel_noise(pixels: bytes, seed: int, width: int, height: int) -> bytes:
    """Apply the content-aware LSB-set noise to a packed RGBA byte buffer.

    Flat positions are skipped - the check runs against the live buffer in
    iteration order, so an earlier noise application can unflatten a later
    candidate's neighborhood exactly as in the C++ implementation.
    """
    if width < 8 or height < 8:
        return bytes(pixels)
    data = bytearray(pixels)
    applied = 0
    for x, y, b0, b1, b2 in noise_positions(seed, width, height):
        if applied >= 10:
            break
        if _is_flat(data, x, y, width, height):
            continue
        applied += 1
        base = (y * width + x) * 4
        data[base] = (data[base] & 0xFE) | b0
        data[base + 1] = (data[base + 1] & 0xFE) | b1
        data[base + 2] = (data[base + 2] & 0xFE) | b2
    return bytes(data)


def measure_text_factor(seed: int) -> float:
    """Per-seed constant measureText width factor."""
    h = cityhash64_libcxx((str(seed) + "clientrects_noise_x").encode())
    return 1.0 + (_lo32(h) / 4294967295.0 - 0.5) * 1e-5


def rect_shift_units(seed: int, orig_x: float = 0.5, orig_y: float = 0.5) -> tuple[int, int]:
    """Signed shift units in {-4..-1, +1..+4} for x and y, or (0, 0) when the
    original position is exactly integer on both axes (v2 fraction gate).
    The hash key includes the floored integer parts, so independent positions
    no longer share one uniform shift."""

    import math

    if float(orig_x) == math.floor(orig_x) and float(orig_y) == math.floor(orig_y):
        return 0, 0
    pos_key = "_" + str(math.floor(orig_x)) + "_" + str(math.floor(orig_y))

    def units(axis: str) -> int:
        v = cityhash64_libcxx((str(seed) + "offset_" + axis + pos_key).encode()) & 7
        return v + (1 if v >= 4 else 0) - 4

    return units("x"), units("y")


def rect_shift_px(seed: int, orig_x: float = 0.5, orig_y: float = 0.5) -> tuple[float, float]:
    ux, uy = rect_shift_units(seed, orig_x, orig_y)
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
    """Noise + clamp applied to a sample series. Exactly-zero samples stay
    exactly zero (v2 silence preservation); the noise series still advances
    over them, mirroring the C++ index arithmetic."""
    noise = audio_noise_samples(seed, len(samples))
    out = []
    for s, n in zip(samples, noise):
        if s == 0.0:
            out.append(s)
            continue
        # the browser buffer holds float32 values: round the input operand
        # first, then the exact float64 sum rounds correctly to f32
        v = _f32(_f32(s) + n)
        out.append(-1.0 if v < -1.0 else (1.0 if v > 1.0 else v))
    return out
