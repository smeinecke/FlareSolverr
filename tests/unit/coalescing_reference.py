"""Python oracle for the stateful Patch 22 coalescing model (issue #280).

Mirrors chromium-patches/patches/stealth_coalescing.h for the deterministic
parts of the model: poll-rate selection, stream restart, document-relative
polling-grid phase, sample counts, grid timestamps and integer-rounded
interior positions. The real Kalman predictor stays C++-only; browser
integration tests validate its DOM-visible shape separately.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

MASK = 0xFFFFFFFF
MAX_CONTINUOUS_GAP_US = 35_000
RESUME_DOUBLE_SAMPLE_PROBABILITY = 0.08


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


def lcg(state: int) -> int:
    return (state * 1664525 + 1013904223) & MASK


def _f32(x: float) -> float:
    return struct.unpack("f", struct.pack("f", x))[0]


def _llround_to_ms(timestamp_us: int | float) -> int:
    """std::llround semantics for the non-negative TimeTicks values used here."""
    return int(math.floor(timestamp_us / 1000.0 + 0.5)) * 1000


@dataclass(frozen=True)
class RawMove:
    timestamp_us: int
    screen_x: float
    screen_y: float
    widget_x: float
    widget_y: float


@dataclass(frozen=True)
class Sample:
    timestamp_us: int
    screen_x: float
    screen_y: float
    widget_x: float
    widget_y: float


class VirtualMouseStream:
    """Stateful model owned by one PointerEventFactory instance."""

    def __init__(self, seed: str, poll_hz: int = 125, grid_epoch_us: int = 0):
        if poll_hz not in (125, 250, 500, 1000):
            raise ValueError("poll_hz must be one of 125/250/500/1000")
        self.poll_hz = poll_hz
        self.period_us = 1_000_000 // poll_hz
        self.grid_epoch_us = grid_epoch_us
        self.rng = superfast_hash((seed + "coalesced-v2").encode())
        self.reset()

    def reset(self) -> None:
        self.has_last_sample = False
        self.last_sample_time_us = 0
        self.last_sample_screen = (0.0, 0.0)
        self.grid_offset_us = 0

    def _next_unit(self) -> float:
        self.rng = lcg(self.rng)
        return (self.rng >> 8) * (1.0 / 16777216.0)

    def _next_jitter(self) -> float:
        return (self._next_unit() - 0.5) * 0.5

    def observe_boundary(self) -> None:
        """Non-mouse/non-move events terminate the virtual hardware stream."""
        self.reset()

    def observe_real_batch(self, samples: list[Sample]) -> None:
        """Natural multi-entry batches update the stream without rewriting it."""
        if not samples:
            return
        self.has_last_sample = True
        self.last_sample_time_us = samples[-1].timestamp_us
        self.last_sample_screen = (samples[-1].screen_x, samples[-1].screen_y)
        self.grid_offset_us = (self.last_sample_time_us - self.grid_epoch_us) % self.period_us

    def virtualize(
        self,
        move: RawMove,
        previous_screen: tuple[float, float],
        coalesced_events: list[Sample],
    ) -> list[Sample] | None:
        """Return the virtual coalesced batch for a singleton CDP move.

        ``None`` mirrors the C++ false path for already-coalesced input: the
        original batch is left alone and only the stream anchor is updated.
        """
        if len(coalesced_events) != 1:
            self.observe_real_batch(coalesced_events)
            return None

        current_screen = (move.screen_x, move.screen_y)
        offset_x = move.screen_x - move.widget_x
        offset_y = move.screen_y - move.widget_y

        continuous = False
        count = 1
        current_time_us = move.timestamp_us
        start_screen = previous_screen
        if self.has_last_sample:
            gap_us = max(0, move.timestamp_us - self.last_sample_time_us)
            if gap_us <= MAX_CONTINUOUS_GAP_US:
                continuous = True
                raw_index = math.floor((move.timestamp_us - self.grid_epoch_us - self.grid_offset_us) / self.period_us)
                last_index = math.floor((self.last_sample_time_us - self.grid_epoch_us - self.grid_offset_us) / self.period_us)
                grid_samples = raw_index - last_index
                if grid_samples >= 1:
                    count = int(grid_samples)
                    current_time_us = self.grid_epoch_us + self.grid_offset_us + raw_index * self.period_us
                else:
                    count = 1
                    current_time_us = self.last_sample_time_us
                start_screen = self.last_sample_screen

        if not continuous:
            count = 2 if self._next_unit() < RESUME_DOUBLE_SAMPLE_PROBABILITY else 1
            self._next_unit()
            current_time_us = self.grid_epoch_us + _llround_to_ms(move.timestamp_us - self.grid_epoch_us)
            if self.has_last_sample and current_time_us <= self.last_sample_time_us:
                current_time_us = self.last_sample_time_us + self.period_us
            self.grid_offset_us = (current_time_us - self.grid_epoch_us) % self.period_us

        dx = move.screen_x - start_screen[0]
        dy = move.screen_y - start_screen[1]
        out: list[Sample] = []
        for i in range(1, count + 1):
            timestamp_us = current_time_us - (count - i) * self.period_us
            if i == count:
                screen_x, screen_y = current_screen
            else:
                fraction = i / count
                screen_x = round(start_screen[0] + dx * fraction + self._next_jitter())
                screen_y = round(start_screen[1] + dy * fraction + self._next_jitter())
            out.append(
                Sample(
                    timestamp_us=timestamp_us,
                    screen_x=_f32(screen_x),
                    screen_y=_f32(screen_y),
                    widget_x=_f32(screen_x - offset_x),
                    widget_y=_f32(screen_y - offset_y),
                )
            )

        self.has_last_sample = True
        self.last_sample_time_us = current_time_us
        self.last_sample_screen = current_screen
        return out
