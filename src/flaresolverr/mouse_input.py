"""Shared human-shaped mouse click plans and playback helpers.

The plan is transport-neutral: callers generate integer viewport positions with
relative deadlines, then each browser backend serializes or dispatches that one
description using its native input mechanism.
"""

import logging
import math
import random
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

Rect = tuple[float, float, float, float]
Point = tuple[float, float]

_DEFAULT_RNG = random.SystemRandom()
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MouseSample:
    """One pointermove sample in integer viewport CSS pixels."""

    x: int
    y: int
    t: float


@dataclass(frozen=True)
class MouseClickPlan:
    """A complete click: timed moves, settle delay, optional held move, release."""

    samples: tuple[MouseSample, ...]
    settle_delay: float
    hold_before_adjust: float
    hold_after_adjust: float
    release_position: tuple[int, int]

    def __post_init__(self) -> None:
        if not self.samples:
            raise ValueError("mouse click plan requires at least one movement sample")
        previous_t = self.samples[0].t
        if previous_t < 0:
            raise ValueError("mouse sample timestamps cannot be negative")
        for sample in self.samples[1:]:
            if sample.t <= previous_t:
                raise ValueError("mouse sample timestamps must be strictly increasing")
            previous_t = sample.t
        if self.settle_delay < 0 or self.hold_before_adjust < 0 or self.hold_after_adjust < 0:
            raise ValueError("mouse click delays cannot be negative")

    @property
    def press_position(self) -> tuple[int, int]:
        last = self.samples[-1]
        return last.x, last.y

    @property
    def hold_seconds(self) -> float:
        return self.hold_before_adjust + self.hold_after_adjust


def wait_until(deadline: float, clock: Callable[[], float] = time.perf_counter, sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait for an absolute deadline without accumulating earlier call latency."""
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return
        sleep(min(remaining, 0.005))


def play_mouse_click_with_mouse(
    mouse,
    plan: MouseClickPlan,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, int]:
    """Play a plan through an object exposing Playwright-style mouse methods."""
    started = clock()
    pressed = False
    try:
        for sample in plan.samples:
            wait_until(started + sample.t, clock, sleep)
            mouse.move(sample.x, sample.y)
        wait_until(started + plan.samples[-1].t + plan.settle_delay, clock, sleep)
        mouse.down()
        pressed = True
        pressed_at = clock()
        release = plan.release_position
        if release != plan.press_position:
            wait_until(pressed_at + plan.hold_before_adjust, clock, sleep)
            mouse.move(release[0], release[1])
            adjusted_at = clock()
            wait_until(adjusted_at + plan.hold_after_adjust, clock, sleep)
        else:
            wait_until(pressed_at + plan.hold_seconds, clock, sleep)
        mouse.up()
        pressed = False
        return release
    finally:
        if pressed:
            try:
                mouse.up()
            except Exception as cleanup_error:  # noqa: BLE001
                logger.debug("mouse release cleanup failed after playback error: %s", cleanup_error)


def play_mouse_click_with_cdp(
    driver,
    plan: MouseClickPlan,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, int]:
    """Play a plan through CDP ``Input.dispatchMouseEvent`` commands."""

    def dispatch(event_type: str, x: int, y: int, held: bool = False) -> None:
        params: dict[str, Any] = {"type": event_type, "x": int(x), "y": int(y)}
        if event_type == "mousePressed":
            params.update({"button": "left", "buttons": 1, "clickCount": 1, "force": 0.5})
        elif event_type == "mouseReleased":
            params.update({"button": "left", "buttons": 0, "clickCount": 1, "force": 0.0})
        elif held:
            params.update({"button": "left", "buttons": 1, "force": 0.5})
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", params)

    started = clock()
    pressed = False
    try:
        for sample in plan.samples:
            wait_until(started + sample.t, clock, sleep)
            dispatch("mouseMoved", sample.x, sample.y)
        wait_until(started + plan.samples[-1].t + plan.settle_delay, clock, sleep)
        press = plan.press_position
        dispatch("mousePressed", press[0], press[1])
        pressed = True
        pressed_at = clock()
        release = plan.release_position
        if release != press:
            wait_until(pressed_at + plan.hold_before_adjust, clock, sleep)
            dispatch("mouseMoved", release[0], release[1], held=True)
            adjusted_at = clock()
            wait_until(adjusted_at + plan.hold_after_adjust, clock, sleep)
        else:
            wait_until(pressed_at + plan.hold_seconds, clock, sleep)
        dispatch("mouseReleased", release[0], release[1])
        pressed = False
        return release
    finally:
        if pressed:
            try:
                release = plan.release_position
                dispatch("mouseReleased", release[0], release[1])
            except Exception as cleanup_error:  # noqa: BLE001
                logger.debug("CDP mouse release cleanup failed after playback error: %s", cleanup_error)


def _integer_bounds(rect: Rect, bounds: Rect) -> tuple[int, int, int, int]:
    """Intersect rect with bounds and return inclusive integer bounds."""
    left = max(rect[0], bounds[0])
    top = max(rect[1], bounds[1])
    right = min(rect[2], bounds[2])
    bottom = min(rect[3], bounds[3])
    low_x = math.ceil(left)
    low_y = math.ceil(top)
    high_x = math.ceil(right) - 1
    high_y = math.ceil(bottom) - 1
    if low_x > high_x or low_y > high_y:
        raise ValueError("target rectangle has no integer viewport position")
    return low_x, low_y, high_x, high_y


def _clamp_int(value: float, low: int, high: int) -> int:
    return max(low, min(high, round(value)))


def _minimum_jerk(u: float) -> float:
    return u * u * u * (10.0 - 15.0 * u + 6.0 * u * u)


def _fitts_duration_ms(distance: float, width: float, rng: Any) -> float:
    base = 309.0 + 112.0 * math.log2(distance / max(width, 1.0) + 1.0)
    return max(80.0, min(1400.0, base * math.exp(rng.gauss(0.0, 0.25))))


def _dedupe_samples(raw_samples: Iterable[tuple[float, float, float]], bounds: Rect) -> list[MouseSample]:
    samples: list[MouseSample] = []
    previous_xy: tuple[int, int] | None = None
    previous_t = 0.0
    for x, y, t in raw_samples:
        ix = _clamp_int(x, math.ceil(bounds[0]), math.ceil(bounds[2]) - 1)
        iy = _clamp_int(y, math.ceil(bounds[1]), math.ceil(bounds[3]) - 1)
        t = max(float(t), previous_t + (0.001 if samples else 0.0))
        if previous_xy == (ix, iy):
            continue
        samples.append(MouseSample(ix, iy, t))
        previous_xy = (ix, iy)
        previous_t = t
    return samples


def generate_mouse_click(
    start: Point,
    target_rect: Rect,
    target_point: Point,
    bounds: Rect,
    rng: Any | None = None,
) -> MouseClickPlan:
    """Generate a timed human-shaped click plan.

    ``target_rect`` is the visible clickable rectangle. ``target_point`` is the
    selected point inside it. ``bounds`` is the visible viewport rectangle. All
    rectangles use exclusive right/bottom edges.
    """
    if rng is None:
        rng = _DEFAULT_RNG
    target_bounds = _integer_bounds(target_rect, bounds)
    tx = _clamp_int(target_point[0], target_bounds[0], target_bounds[2])
    ty = _clamp_int(target_point[1], target_bounds[1], target_bounds[3])
    sx = _clamp_int(start[0], math.ceil(bounds[0]), math.ceil(bounds[2]) - 1)
    sy = _clamp_int(start[1], math.ceil(bounds[1]), math.ceil(bounds[3]) - 1)

    distance = math.hypot(tx - sx, ty - sy)
    width = max(4.0, min(target_bounds[2] - target_bounds[0] + 1, target_bounds[3] - target_bounds[1] + 1))
    raw_samples: list[tuple[float, float, float]] = [(float(sx), float(sy), 0.0)]

    if distance >= 1.0:
        duration_ms = _fitts_duration_ms(distance, width, rng)
        steps = max(2, min(90, math.ceil(duration_ms / 16.6667)))
        duration_s = duration_ms / 1000.0
        ux = (tx - sx) / distance
        uy = (ty - sy) / distance
        px = -uy
        py = ux

        overshoot = 0.0
        if distance > 20.0 and rng.random() < 0.65:
            overshoot = min(12.0, max(1.0, min(4.0, distance * 0.08) + rng.uniform(0.0, 3.0)))
            primary_end_x = tx + ux * overshoot + px * rng.gauss(0.0, 1.0)
            primary_end_y = ty + uy * overshoot + py * rng.gauss(0.0, 1.0)
        else:
            miss = min(4.0, max(0.5, min(distance * 0.08, width * 0.25)))
            primary_end_x = tx - ux * miss + px * rng.gauss(0.0, min(1.0, miss * 0.4))
            primary_end_y = ty - uy * miss + py * rng.gauss(0.0, min(1.0, miss * 0.4))
        correction_x = tx - primary_end_x
        correction_y = ty - primary_end_y
        correction_start = rng.uniform(0.58, 0.78)
        bow_scale = min(10.0, max(0.0, distance * 0.035))
        bow = rng.uniform(-1.0, 1.0) * bow_scale
        speed_px_s = distance / max(duration_s, 0.001)
        noise_sigma = min(0.9, 0.05 + speed_px_s * 0.00012)

        hesitation_index = 0
        hesitation = 0.0
        if distance > 80.0 and rng.random() < 0.18:
            hesitation_index = rng.randrange(max(1, steps // 3), max(2, steps - 1))
            hesitation = rng.uniform(0.02, 0.06)

        previous_t = 0.0
        for i in range(1, steps + 1):
            u = i / steps
            primary = _minimum_jerk(u)
            correction_u = 0.0 if u <= correction_start else min(1.0, (u - correction_start) / (1.0 - correction_start))
            correction = _minimum_jerk(correction_u)
            x = sx + (primary_end_x - sx) * primary + correction_x * correction
            y = sy + (primary_end_y - sy) * primary + correction_y * correction
            lateral = math.sin(math.pi * u) * bow
            x += px * lateral + rng.gauss(0.0, noise_sigma)
            y += py * lateral + rng.gauss(0.0, noise_sigma)
            t = duration_s * u
            if i < steps:
                t += rng.gauss(0.0, 0.0007)
            if hesitation_index and i >= hesitation_index:
                t += hesitation
            t = max(t, previous_t + 0.001)
            previous_t = t
            raw_samples.append((x, y, t))

        # Short hover corrections inside the target before the press.
        last_t = raw_samples[-1][2]
        for _ in range(rng.randint(1, 3)):
            last_t += rng.uniform(0.025, 0.07)
            spread_x = min(4.0, max(0.6, (target_bounds[2] - target_bounds[0] + 1) / 6.0))
            spread_y = min(4.0, max(0.6, (target_bounds[3] - target_bounds[1] + 1) / 6.0))
            offset_x = max(-spread_x, min(spread_x, rng.gauss(0.0, spread_x)))
            offset_y = max(-spread_y, min(spread_y, rng.gauss(0.0, spread_y)))
            hx = _clamp_int(tx + offset_x, target_bounds[0], target_bounds[2])
            hy = _clamp_int(ty + offset_y, target_bounds[1], target_bounds[3])
            raw_samples.append((float(hx), float(hy), last_t))
        last_t += rng.uniform(0.015, 0.05)
        raw_samples.append((float(tx), float(ty), last_t))

    samples = _dedupe_samples(raw_samples, bounds)
    if not samples or samples[0].t != 0.0:
        samples.insert(0, MouseSample(sx, sy, 0.0))
    if samples[-1].x != tx or samples[-1].y != ty:
        samples.append(MouseSample(tx, ty, samples[-1].t + 0.001))

    release = (tx, ty)
    if rng.random() < 0.75:
        candidates = [
            (tx + dx, ty + dy)
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, 1), (-1, 1), (1, -1))
            if target_bounds[0] <= tx + dx <= target_bounds[2] and target_bounds[1] <= ty + dy <= target_bounds[3]
        ]
        if candidates:
            release = rng.choice(candidates)

    return MouseClickPlan(
        samples=tuple(samples),
        settle_delay=rng.uniform(0.08, 0.22),
        hold_before_adjust=rng.uniform(0.02, 0.05),
        hold_after_adjust=rng.uniform(0.04, 0.09),
        release_position=release,
    )
