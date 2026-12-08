"""Bit-exact python oracle for the Layer-3 coalesced-event fabrication
(issue #195), mirroring chromium-patches/patches/stealth_coalescing.h.

The reference binary's exact LCG interleaving is not fully recoverable from
disassembly; the implementation fixes a deterministic two-stream scheme and
this oracle mirrors it exactly. Validation targets are the spec's measurable
invariants: count distribution 3..5, lerp fractions, +-0.15px jitter bounds,
prior-16ms timestamp spread, per-seed-per-movement determinism.
"""

import struct

MASK = 0xFFFFFFFF


def superfast_hash(data: bytes) -> int:
    """Paul Hsieh's SuperFastHash, endianness-explicit little-endian."""
    length = len(data)
    if length == 0:
        return 0
    h = length & MASK
    blocks = length >> 2
    rem = length & 3
    pos = 0
    for _ in range(blocks):
        lo = data[pos] | (data[pos + 1] << 8)
        hi = data[pos + 2] | (data[pos + 3] << 8)
        h = (h + lo) & MASK
        tmp = ((hi << 11) & MASK) ^ h
        h = ((h << 16) & MASK) ^ tmp
        pos += 4
        h = (h + (h >> 11)) & MASK
    tail = data[pos:]
    if rem == 3:
        lo = tail[0] | (tail[1] << 8)
        h = (h + lo) & MASK
        h ^= (h << 16) & MASK
        # signed-char sign extension, faithful to the original
        b = tail[2] - 256 if tail[2] >= 128 else tail[2]
        h ^= (b << 18) & MASK
        h = (h + (h >> 11)) & MASK
    elif rem == 2:
        lo = tail[0] | (tail[1] << 8)
        h = (h + lo) & MASK
        h ^= (h << 11) & MASK
        h = (h + (h >> 17)) & MASK
    elif rem == 1:
        b = tail[0] - 256 if tail[0] >= 128 else tail[0]
        h = (h + b) & MASK
        h ^= (h << 10) & MASK
        h = (h + (h >> 1)) & MASK
    h ^= (h << 3) & MASK
    h = (h + (h >> 5)) & MASK
    h ^= (h << 4) & MASK
    h = (h + (h >> 17)) & MASK
    h ^= (h << 25) & MASK
    h = (h + (h >> 6)) & MASK
    return h & MASK


def lcg_a(s: int) -> int:
    return (s * 1664525 + 1013904223) & MASK


def lcg_b(s: int) -> int:
    return (s * 389851817 + 1196976434) & MASK


def _f32(x: float) -> float:
    return struct.unpack("f", struct.pack("f", x))[0]


def jitter(state: int) -> float:
    rand16 = float(state >> 16)
    return _f32((rand16 * (1.0 / 65536.0) - 0.5) * 0.3)


def _seed_screen_x_term(screen_x: float) -> int:
    # C++: static_cast<int>(cur_screen.x() * 1000.0f) - a single-precision
    # multiply (correctly rounded; the f64 product of two f32 values is exact)
    # followed by truncation toward zero.
    return int(_f32(_f32(screen_x) * 1000.0))


def batch_count(seed: str, screen_x: float) -> int:
    """Total coalesced entries including the real event: 3..5."""
    a = superfast_hash((seed + "coalesced").encode())
    a ^= _seed_screen_x_term(screen_x) & MASK
    a = lcg_a(a)
    return 3 + (a % 3)


def fabricate(
    seed: str,
    prev_screen: tuple[float, float],
    cur_screen: tuple[float, float],
    cur_widget: tuple[float, float],
):
    """Fabricated interior entries for one pointermove, oldest first.

    Returns a list of dicts with screen_x/screen_y/widget_x/widget_y and
    back_us (microseconds before the real event timestamp). The real event
    itself is NOT included - it occupies the trailing entry natively.
    """
    a = superfast_hash((seed + "coalesced").encode())
    a ^= _seed_screen_x_term(cur_screen[0]) & MASK
    a = lcg_a(a)
    b = a
    count = 3 + (a % 3)

    dx = cur_screen[0] - prev_screen[0]
    dy = cur_screen[1] - prev_screen[1]
    offset_x = cur_screen[0] - cur_widget[0]
    offset_y = cur_screen[1] - cur_widget[1]

    out = []
    for i in range(count - 1):
        frac = (i + 1) / count
        a = lcg_a(a)
        jx = jitter(a)
        b = lcg_b(b)
        jy = jitter(b)
        sx = cur_screen[0] - dx * (1.0 - frac) + jx
        sy = cur_screen[1] - dy * (1.0 - frac) + jy
        out.append(
            {
                "screen_x": _f32(sx),
                "screen_y": _f32(sy),
                "widget_x": _f32(sx - offset_x),
                "widget_y": _f32(sy - offset_y),
                "frac": frac,
                "back_us": 16000 - int(frac * 16000.0),
            }
        )
    return out
