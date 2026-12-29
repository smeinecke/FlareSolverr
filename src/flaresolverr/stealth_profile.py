"""Single-seed coherent hardware/OS identity profiles (issue #196).

One master seed per browser launch deterministically selects a mutually
consistent hardware profile: screen geometry, panel (taskbar) height, CPU
core count and input polling rate are drawn as one coherent combination
instead of being spoofed per-surface. The profile is propagated through
native configuration channels:

- ``--window-size`` and CDP ``Emulation.setDeviceMetricsOverride`` carry the
  window/screen geometry (screen dims are physical; window dims fit the work
  area so ``innerHeight <= availHeight`` like a real maximized browser).
- CPU affinity carries the core count, so ``navigator.hardwareConcurrency``
  is the real, worker-inherited value rather than a patched number.
- ``--stealth-screen-avail-size`` (Patch 18) carries the work-area size for
  ``screen.availWidth/availHeight``, the one surface with no config channel.
- ``--stealth-profile-seed`` carries the master seed into the browser so
  seed-derived native surfaces (Patch 17 storage quota, later noise patches)
  can derive their values in C++.
- ``--stealth-mouse-poll-rate`` (Patch 22) carries the selected input polling
  rate when coalesced-event virtualization is enabled.

deviceMemory needs no patch: Chromium caps it at 8 by design and every pool
profile carries a RAM class of 8 GiB or more, so the natural value is the
coherent one. GPU identity is deliberately not spoofed (Patch 3 lesson).
"""

import logging
import os
import random
import secrets
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Valid seed range: the reference browser generates an unsigned 64-bit seed
# when the operator does not pin one. Five-digit seeds (the reference
# wrapper's 10000-99999 pinning range) remain valid inputs.
SEED_MAX = (1 << 64) - 1


@dataclass(frozen=True)
class StealthProfile:
    """One coherent hardware configuration drawn by the master seed."""

    name: str
    width: int
    height: int
    panel_height: int
    cores: int
    ram_gb: int  # informational; does not drive any surface (see module docstring)
    color_depth: int = 24
    panel_at_top: bool = False
    mouse_poll_hz: int = 125

    def __post_init__(self) -> None:
        if self.cores < 2:
            raise ValueError(f"{self.name}: cores must be >= 2")
        if self.avail_height < 600:
            raise ValueError(f"{self.name}: height - panel_height must be >= 600")
        if self.width < 1024:
            raise ValueError(f"{self.name}: width must be >= 1024")
        if self.panel_height < 0 or self.panel_height >= self.height:
            raise ValueError(f"{self.name}: panel_height out of range")
        if self.mouse_poll_hz not in (125, 250, 500, 1000):
            raise ValueError(f"{self.name}: mouse_poll_hz must be one of 125/250/500/1000")

    @property
    def avail_width(self) -> int:
        """Work-area width; horizontal panels are not modeled."""
        return self.width

    @property
    def avail_height(self) -> int:
        """Work-area height: screen height minus the top/bottom panel."""
        return self.height - self.panel_height

    @property
    def avail_left(self) -> int:
        """Work-area x origin: zero while horizontal panels are not modeled."""
        return 0

    @property
    def avail_top(self) -> int:
        """Work-area y origin: the panel height for a top panel, else 0.

        A GNOME-style top bar pushes the work area down by its own height;
        a KDE-style bottom panel leaves the origin at zero while only the
        height shrinks. Measured on a real paneled desktop (issue #200
        audit): mate-panel 48px top reservation exposes availTop = 48.
        """
        return self.panel_height if self.panel_at_top else 0


# Weighted pool of Linux-desktop-shaped fixed combinations. Weights sum to
# 100; 1920x1080 dominates at 55% roughly in line with desktop fleet share.
# Panel heights follow common Linux desktops: GNOME top bar ~27-28px, KDE
# default panel ~32px, tiling/minimal window managers have none.
PROFILE_POOL: tuple[StealthProfile, ...] = (
    StealthProfile("desktop-1080p-gnome", 1920, 1080, panel_height=27, cores=8, ram_gb=16, panel_at_top=True),
    StealthProfile("desktop-1080p-gnome-alt", 1920, 1080, panel_height=28, cores=8, ram_gb=16, panel_at_top=True, mouse_poll_hz=250),
    StealthProfile("desktop-1080p-tiling", 1920, 1080, panel_height=0, cores=8, ram_gb=16),
    StealthProfile("desktop-1080p-kde", 1920, 1080, panel_height=32, cores=12, ram_gb=32, mouse_poll_hz=250),
    StealthProfile("laptop-1366-tiling", 1366, 768, panel_height=0, cores=4, ram_gb=8),
    StealthProfile("laptop-1366-gnome", 1366, 768, panel_height=28, cores=4, ram_gb=8, panel_at_top=True),
    StealthProfile("laptop-1536-gnome", 1536, 864, panel_height=28, cores=8, ram_gb=16, panel_at_top=True),
    StealthProfile("desktop-1600-gnome", 1600, 900, panel_height=28, cores=8, ram_gb=16, panel_at_top=True),
    StealthProfile("desktop-1440x900-gnome", 1440, 900, panel_height=28, cores=8, ram_gb=8, panel_at_top=True),
    StealthProfile("desktop-1440p-tiling", 2560, 1440, panel_height=0, cores=16, ram_gb=32, mouse_poll_hz=500),
    StealthProfile("desktop-1440p-kde", 2560, 1440, panel_height=32, cores=12, ram_gb=32, mouse_poll_hz=1000),
)

PROFILE_WEIGHTS: tuple[int, ...] = (20, 15, 12, 8, 8, 5, 8, 7, 5, 6, 6)

# Fallback for code paths that cannot carry a selected profile: matches the
# long-standing behavior (1920x1080, no panel deduction) most closely.
DEFAULT_PROFILE = PROFILE_POOL[2]  # desktop-1080p-tiling

# Browser UI height: the vertical space the tab strip and omnibox toolbar
# occupy in a real browser window, so a maximized browser's layout viewport
# is outer minus this value. Measured on stock Chrome 143 linux/CSD in the
# issue #200 audit: exactly 87px in both a maximized 1920x1001 window and an
# ordinary 900x700 window (inner 914 vs 613). Headless chromium natively
# deducts a fictional 143px instead; the pipeline must size the viewport to
# the real-browser value.
BROWSER_UI_HEIGHT_PX = 87

if len(PROFILE_POOL) != len(PROFILE_WEIGHTS):
    raise RuntimeError("PROFILE_POOL and PROFILE_WEIGHTS length mismatch")
if sum(PROFILE_WEIGHTS) != 100:
    raise RuntimeError("PROFILE_WEIGHTS must sum to 100")


def parse_seed(raw: str) -> int | None:
    """Parse a seed string, returning None when invalid."""
    try:
        seed = int(raw.strip(), 10)
    except (ValueError, AttributeError):
        return None
    if seed < 0 or seed > SEED_MAX:
        return None
    return seed


def select_profile(seed: int) -> StealthProfile:
    """Deterministically select a pool profile for the given seed."""
    rng = random.Random(seed)  # nosec B311 - deterministic selection is the design goal
    return rng.choices(PROFILE_POOL, weights=PROFILE_WEIGHTS, k=1)[0]  # nosec B311


def resolve_stealth_profile(seed: int | None = None) -> tuple[StealthProfile, int]:
    """Resolve the (profile, seed) pair for one browser launch.

    Precedence: explicit argument, then the STEALTH_PROFILE_SEED environment
    variable, then a freshly generated random uint64 seed. An invalid env
    value warns and falls back to random.
    """
    if seed is None:
        env_raw = os.environ.get("STEALTH_PROFILE_SEED", "").strip()
        if env_raw:
            seed = parse_seed(env_raw)
            if seed is None:
                logger.warning(
                    "STEALTH_PROFILE_SEED %r is not a valid uint64 seed; using a random seed.",
                    env_raw,
                )
    if seed is None:
        seed = secrets.randbits(64)
    return select_profile(seed), seed


# ---------------------------------------------------------------------------
# libc++ CityHash64 reference implementation (std::__murmur2_or_cityhash
# <uint64_t, 64>). This mirrors the C++ derivation compiled into the custom
# Chromium binary so tests can validate byte-exact behavior across the
# Python/C++ boundary. Only inputs up to 32 bytes are needed: the master
# seed is a uint64 (at most 20 decimal digits) and the longest domain salt
# is 12 bytes, so 32 bytes is the construction maximum.
# ---------------------------------------------------------------------------

_CITY_MASK = (1 << 64) - 1
_CITY_K0 = 0xC3A5C85C97CB3127
_CITY_K1 = 0xB492B66FBE98F273
_CITY_K2 = 0x9AE16A3B2F90404F
_CITY_K3 = 0xC949D7C7509E6557


def _city_u64(v: int) -> int:
    return v & _CITY_MASK


def _city_rotate(val: int, shift: int) -> int:
    val &= _CITY_MASK
    if shift == 0:
        return val
    return ((val >> shift) | (val << (64 - shift))) & _CITY_MASK


def _city_shift_mix(val: int) -> int:
    return (val ^ (val >> 47)) & _CITY_MASK


def _city_hash_len_16(u: int, v: int) -> int:
    mul = 0x9DDFEA08EB382D69
    a = _city_u64((u ^ v) * mul)
    a ^= a >> 47
    b = _city_u64((v ^ a) * mul)
    b ^= b >> 47
    b = _city_u64(b * mul)
    return b


def _city_load64(data: bytes, off: int) -> int:
    return int.from_bytes(data[off : off + 8], "little")


def _city_load32(data: bytes, off: int) -> int:
    return int.from_bytes(data[off : off + 4], "little")


def _city_hash_len_0_to_16(data: bytes) -> int:
    length = len(data)
    if length > 8:
        a = _city_load64(data, 0)
        b = _city_load64(data, length - 8)
        return _city_hash_len_16(a, _city_rotate(_city_u64(b + length), length)) ^ b
    if length >= 4:
        a = _city_load32(data, 0)
        b = _city_load32(data, length - 4)
        return _city_hash_len_16(_city_u64(length + (a << 3)), b)
    if length > 0:
        a = data[0]
        b = data[length >> 1]
        c = data[length - 1]
        y = a + (b << 8)
        z = length + (c << 2)
        return _city_u64(_city_shift_mix(_city_u64(y * _CITY_K2) ^ _city_u64(z * _CITY_K3)) * _CITY_K2)
    return _CITY_K2


def _city_hash_len_17_to_32(data: bytes) -> int:
    length = len(data)
    a = _city_u64(_city_load64(data, 0) * _CITY_K1)
    b = _city_load64(data, 8)
    c = _city_u64(_city_load64(data, length - 8) * _CITY_K2)
    d = _city_u64(_city_load64(data, length - 16) * _CITY_K0)
    return _city_hash_len_16(
        _city_u64(_city_rotate(_city_u64(a - b), 43) + _city_rotate(c, 30) + d),
        _city_u64(a + _city_rotate(b ^ _CITY_K3, 20) - c + length),
    )


def _city_rotate_by_at_least_1(val: int, shift: int) -> int:
    val &= _CITY_MASK
    return ((val >> shift) | (val << (64 - shift))) & _CITY_MASK


def _city_weak_hash_len_32_with_seeds_values(w: int, x: int, y: int, z: int, a: int, b: int) -> tuple[int, int]:
    a = _city_u64(a + w)
    b = _city_rotate(_city_u64(b + a + z), 21)
    c = a
    a = _city_u64(a + x)
    a = _city_u64(a + y)
    b = _city_u64(b + _city_rotate(a, 44))
    return _city_u64(a + z), _city_u64(b + c)


def _city_weak_hash_len_32_with_seeds(data: bytes, off: int, a: int, b: int) -> tuple[int, int]:
    return _city_weak_hash_len_32_with_seeds_values(
        _city_load64(data, off),
        _city_load64(data, off + 8),
        _city_load64(data, off + 16),
        _city_load64(data, off + 24),
        a,
        b,
    )


def _city_hash_len_33_to_64(data: bytes) -> int:
    length = len(data)
    z = _city_load64(data, 24)
    a = _city_u64(_city_load64(data, 0) + _city_u64(length + _city_load64(data, length - 16)) * _CITY_K0)
    b = _city_rotate(_city_u64(a + z), 52)
    c = _city_rotate(a, 37)
    a = _city_u64(a + _city_load64(data, 8))
    c = _city_u64(c + _city_rotate(a, 7))
    a = _city_u64(a + _city_load64(data, 16))
    vf = _city_u64(a + z)
    vs = _city_u64(b + _city_rotate(a, 31) + c)
    a = _city_u64(_city_load64(data, 16) + _city_load64(data, length - 32))
    z = _city_u64(z + _city_load64(data, length - 8))
    b = _city_rotate(_city_u64(a + z), 52)
    c = _city_rotate(a, 37)
    a = _city_u64(a + _city_load64(data, length - 24))
    c = _city_u64(c + _city_rotate(a, 7))
    a = _city_u64(a + _city_load64(data, length - 16))
    wf = _city_u64(a + z)
    ws = _city_u64(b + _city_rotate(a, 31) + c)
    r = _city_shift_mix(_city_u64(_city_u64(vf + ws) * _CITY_K2 + _city_u64(wf + vs) * _CITY_K0))
    return _city_u64(_city_shift_mix(_city_u64(_city_u64(r * _CITY_K0) + vs)) * _CITY_K2)


def cityhash64_libcxx(data: bytes) -> int:
    """libc++ CityHash64 (``std::__murmur2_or_cityhash<uint64_t, 64>``).

    Verbatim transcription of the LLVM libc++ implementation (ABI version 2,
    which chromium selects via ``_LIBCPP_ABI_VERSION 2`` - this enables the
    fixed len-4-to-8 path). Validated byte-exact against the reference binary
    on the len 9-32 classes (quota/canvas/measureText/rects surfaces) and
    against a standalone build of the verbatim libc++ source for all length
    classes including 33-64 and 65+.
    """
    length = len(data)
    if length <= 32:
        if length <= 16:
            return _city_hash_len_0_to_16(data)
        return _city_hash_len_17_to_32(data)
    if length <= 64:
        return _city_hash_len_33_to_64(data)

    x = _city_load64(data, length - 40)
    y = _city_u64(_city_load64(data, length - 16) + _city_load64(data, length - 56))
    z = _city_hash_len_16(_city_u64(_city_load64(data, length - 48) + length), _city_load64(data, length - 24))
    v = _city_weak_hash_len_32_with_seeds(data, length - 64, length, z)
    w = _city_weak_hash_len_32_with_seeds(data, length - 32, _city_u64(y + _CITY_K1), x)
    x = _city_u64(x * _CITY_K1 + _city_load64(data, 0))

    remaining = (length - 1) & ~63
    offset = 0
    while remaining != 0:
        x = _city_u64(_city_rotate(_city_u64(x + y + v[0] + _city_load64(data, offset + 8)), 37) * _CITY_K1)
        y = _city_u64(_city_rotate(_city_u64(y + v[1] + _city_load64(data, offset + 48)), 42) * _CITY_K1)
        x ^= w[1]
        y = _city_u64(y + v[0] + _city_load64(data, offset + 40))
        z = _city_u64(_city_rotate(_city_u64(z + w[0]), 33) * _CITY_K1)
        v = _city_weak_hash_len_32_with_seeds(data, offset, _city_u64(v[1] * _CITY_K1), _city_u64(x + w[0]))
        w = _city_weak_hash_len_32_with_seeds(data, offset + 32, _city_u64(z + w[1]), _city_u64(y + _city_load64(data, offset + 16)))
        z, x = x, z
        offset += 64
        remaining -= 64
    return _city_hash_len_16(
        _city_u64(_city_hash_len_16(v[0], w[0]) + _city_shift_mix(y) * _CITY_K1 + z),
        _city_u64(_city_hash_len_16(v[1], w[1]) + x),
    )


def seed_derived_quota_bytes(seed: int) -> int:
    """Reference-compatible seed-derived storage quota in bytes.

    Mirrors the C++ derivation in the custom binary's storage_manager.cc:
    city64(str(seed) + "storagequota"), low 32 bits, scaled into the
    reference's 400-600MiB range. Verified byte-exact against the reference
    binary: seed 12345 -> 527953376, seed 54321 -> 594197555.
    """
    digest = cityhash64_libcxx(str(seed).encode("ascii") + b"storagequota")
    h32 = digest & 0xFFFFFFFF
    return 419430400 + (h32 * 209715200 >> 32)
