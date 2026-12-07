"""Single-seed coherent hardware/OS identity profiles (issue #196).

One master seed per browser launch deterministically selects a mutually
consistent hardware profile: screen geometry, panel (taskbar) height and CPU
core count are drawn as one coherent combination instead of being spoofed
per-surface. The profile is propagated through native configuration channels:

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

    def __post_init__(self) -> None:
        if self.cores < 2:
            raise ValueError(f"{self.name}: cores must be >= 2")
        if self.avail_height < 600:
            raise ValueError(f"{self.name}: height - panel_height must be >= 600")
        if self.width < 1024:
            raise ValueError(f"{self.name}: width must be >= 1024")
        if self.panel_height < 0 or self.panel_height >= self.height:
            raise ValueError(f"{self.name}: panel_height out of range")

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
    StealthProfile("desktop-1080p-gnome-alt", 1920, 1080, panel_height=28, cores=8, ram_gb=16, panel_at_top=True),
    StealthProfile("desktop-1080p-tiling", 1920, 1080, panel_height=0, cores=8, ram_gb=16),
    StealthProfile("desktop-1080p-kde", 1920, 1080, panel_height=32, cores=12, ram_gb=32),
    StealthProfile("laptop-1366-tiling", 1366, 768, panel_height=0, cores=4, ram_gb=8),
    StealthProfile("laptop-1366-gnome", 1366, 768, panel_height=28, cores=4, ram_gb=8, panel_at_top=True),
    StealthProfile("laptop-1536-gnome", 1536, 864, panel_height=28, cores=8, ram_gb=16, panel_at_top=True),
    StealthProfile("desktop-1600-gnome", 1600, 900, panel_height=28, cores=8, ram_gb=16, panel_at_top=True),
    StealthProfile("desktop-1440x900-gnome", 1440, 900, panel_height=28, cores=8, ram_gb=8, panel_at_top=True),
    StealthProfile("desktop-1440p-tiling", 2560, 1440, panel_height=0, cores=16, ram_gb=32),
    StealthProfile("desktop-1440p-kde", 2560, 1440, panel_height=32, cores=12, ram_gb=32),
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


def cityhash64_libcxx(data: bytes) -> int:
    """libc++ CityHash64 for inputs up to 32 bytes (all seed+salt inputs)."""
    if len(data) <= 16:
        return _city_hash_len_0_to_16(data)
    if len(data) <= 32:
        return _city_hash_len_17_to_32(data)
    raise ValueError("inputs above 32 bytes are not part of the seed construction")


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
