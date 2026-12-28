import random
import threading

import pytest

from flaresolverr.backends.camoufox import CamoufoxBrowserContext
from flaresolverr.backends.playwright import PlaywrightBrowserContext
from flaresolverr.mouse_input import (
    MouseClickPlan,
    MouseSample,
    generate_mouse_click,
    play_mouse_click_with_cdp,
    play_mouse_click_with_mouse,
)

BOUNDS = (0.0, 0.0, 800.0, 600.0)
TARGET = (300.0, 200.0, 420.0, 240.0)

def test_generate_mouse_click_shape_and_bounds():
    plan = generate_mouse_click((50.0, 50.0), TARGET, (370.0, 220.0), BOUNDS, random.Random(1234))

    assert len(plan.samples) >= 10
    assert plan.samples[0].x == 50
    assert plan.samples[0].y == 50
    assert plan.samples[0].t == 0
    assert plan.samples[-1].x == 370
    assert plan.samples[-1].y == 220
    assert all(0 <= sample.x < 800 and 0 <= sample.y < 600 for sample in plan.samples)
    assert all(isinstance(sample.x, int) and isinstance(sample.y, int) for sample in plan.samples)
    assert all(b.t > a.t for a, b in zip(plan.samples, plan.samples[1:]))
    assert all((a.x, a.y) != (b.x, b.y) for a, b in zip(plan.samples, plan.samples[1:]))
    assert 300 <= plan.press_position[0] < 420
    assert 200 <= plan.press_position[1] < 240
    assert 300 <= plan.release_position[0] < 420
    assert 200 <= plan.release_position[1] < 240
    assert 0.05 <= plan.settle_delay <= 0.3
    assert 0.05 <= plan.hold_seconds <= 0.2

def test_generate_mouse_click_hover_corrections_are_bounded():
    class HoverExtremeRng:
        def __init__(self):
            self._rng = random.Random(99)
            self._hover = False
            self._corrections = 0

        def random(self):
            return self._rng.random()

        def uniform(self, a, b):
            return self._rng.uniform(a, b)

        def randrange(self, *args):
            return self._rng.randrange(*args)

        def randint(self, a, b):
            self._hover = True
            return 3

        def choice(self, seq):
            return self._rng.choice(seq)

        def gauss(self, mu, sigma):
            if not self._hover:
                return self._rng.gauss(mu, sigma)
            self._corrections += 1
            values = (-100.0, -100.0, 100.0, -100.0, 100.0, 100.0)
            return values[(self._corrections - 1) % len(values)]

    plan = generate_mouse_click((20, 20), (100, 50, 400, 115), (130, 82), BOUNDS, HoverExtremeRng())
    tx, ty = plan.press_position
    corrections = plan.samples[-4:-1]

    assert len(corrections) == 3
    assert all(abs(sample.x - tx) <= 4 and abs(sample.y - ty) <= 4 for sample in corrections)

def test_hold_after_adjustment_starts_after_mouse_move():
    clock = _Clock()

    class SlowMouse(_FakeMouse):
        def move(self, x, y):
            super().move(x, y)
            if self.downs:
                clock.now += 0.025

    mouse = SlowMouse()
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0), MouseSample(20, 20, 0.01)),
        settle_delay=0.0,
        hold_before_adjust=0.01,
        hold_after_adjust=0.04,
        release_position=(21, 20),
    )

    assert play_mouse_click_with_mouse(mouse, plan, clock.time, clock.sleep) == (21, 20)
    assert clock.now == pytest.approx(0.085)

def test_generate_mouse_click_stationary():
    plan = generate_mouse_click((100.0, 100.0), (90, 90, 110, 110), (100, 100), BOUNDS, random.Random(2))

    assert len(plan.samples) == 1
    assert plan.samples[0] == MouseSample(100, 100, 0.0)
    assert plan.press_position == (100, 100)
    assert 90 <= plan.release_position[0] < 110
    assert 90 <= plan.release_position[1] < 110

def test_generate_mouse_click_clips_target_to_viewport():
    plan = generate_mouse_click((10, 10), (-50, -20, 30, 40), (20, 20), BOUNDS, random.Random(3))

    assert plan.press_position == (20, 20)
    assert all(0 <= sample.x < 800 and 0 <= sample.y < 600 for sample in plan.samples)

def test_generate_mouse_click_rejects_empty_target_intersection():
    with pytest.raises(ValueError, match="no integer"):
        generate_mouse_click((10, 10), (0.1, 0.1, 0.9, 0.9), (0.5, 0.5), BOUNDS, random.Random(4))

class _FakeMouse:
    def __init__(self, fail_after_press=False):
        self.calls = []
        self.fail_after_press = fail_after_press
        self.downs = 0

    def move(self, x, y):
        if self.fail_after_press and self.downs:
            raise RuntimeError("move failed while pressed")
        self.calls.append(("move", x, y))

    def down(self):
        self.downs += 1
        self.calls.append(("down",))

    def up(self):
        self.calls.append(("up",))

class _Clock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

def test_play_mouse_click_with_mouse_uses_deadlines_and_release_position():
    clock = _Clock()
    mouse = _FakeMouse()
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0), MouseSample(20, 20, 0.02), MouseSample(30, 30, 0.04)),
        settle_delay=0.01,
        hold_before_adjust=0.01,
        hold_after_adjust=0.02,
        release_position=(31, 30),
    )

    result = play_mouse_click_with_mouse(mouse, plan, clock.time, clock.sleep)

    assert result == (31, 30)
    assert mouse.calls == [
        ("move", 10, 10),
        ("move", 20, 20),
        ("move", 30, 30),
        ("down",),
        ("move", 31, 30),
        ("up",),
    ]
    assert clock.now == pytest.approx(0.08)

def test_play_mouse_click_with_mouse_releases_on_interrupt():
    clock = _Clock()
    mouse = _FakeMouse(fail_after_press=True)
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0), MouseSample(20, 20, 0.01)),
        settle_delay=0.0,
        hold_before_adjust=0.0,
        hold_after_adjust=0.01,
        release_position=(21, 20),
    )

    with pytest.raises(RuntimeError, match="move failed"):
        play_mouse_click_with_mouse(mouse, plan, clock.time, clock.sleep)

    assert mouse.calls[-1] == ("up",)

class _FakeCdpDriver:
    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def execute_cdp_cmd(self, method, params):
        self.calls.append((method, dict(params)))
        if self.fail_on and params.get("type") == self.fail_on:
            raise RuntimeError("dispatch failed")

def test_play_mouse_click_with_cdp_serializes_integer_events():
    clock = _Clock()
    driver = _FakeCdpDriver()
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0), MouseSample(20, 20, 0.01)),
        settle_delay=0.0,
        hold_before_adjust=0.01,
        hold_after_adjust=0.01,
        release_position=(21, 20),
    )

    result = play_mouse_click_with_cdp(driver, plan, clock.time, clock.sleep)

    assert result == (21, 20)
    assert [call[1]["type"] for call in driver.calls] == ["mouseMoved", "mouseMoved", "mousePressed", "mouseMoved", "mouseReleased"]
    assert all(isinstance(call[1]["x"], int) and isinstance(call[1]["y"], int) for call in driver.calls)
    press = driver.calls[2][1]
    held_move = driver.calls[3][1]
    release = driver.calls[-1][1]
    assert press["clickCount"] == 1
    assert press["buttons"] == 1
    assert press["force"] == 0.5
    assert held_move["button"] == "left"
    assert held_move["buttons"] == 1
    assert held_move["force"] == 0.5
    assert release["clickCount"] == 1
    assert release["buttons"] == 0
    assert release["force"] == 0.0
    assert "clickCount" not in driver.calls[0][1]

def test_cdp_hold_after_adjustment_starts_after_dispatch():
    clock = _Clock()

    class SlowCdpDriver(_FakeCdpDriver):
        def execute_cdp_cmd(self, method, params):
            was_pressed = any(call[1].get("type") == "mousePressed" for call in self.calls)
            super().execute_cdp_cmd(method, params)
            if was_pressed and params.get("type") == "mouseMoved":
                clock.now += 0.025

    driver = SlowCdpDriver()
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0), MouseSample(20, 20, 0.01)),
        settle_delay=0.0,
        hold_before_adjust=0.01,
        hold_after_adjust=0.04,
        release_position=(21, 20),
    )

    assert play_mouse_click_with_cdp(driver, plan, clock.time, clock.sleep) == (21, 20)
    assert clock.now == pytest.approx(0.085)

def test_play_mouse_click_with_cdp_releases_on_interrupt():
    clock = _Clock()
    driver = _FakeCdpDriver(fail_on="mouseMoved")
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0),),
        settle_delay=0.0,
        hold_before_adjust=0.0,
        hold_after_adjust=0.0,
        release_position=(11, 10),
    )

    # The first move fails before the button is pressed, so there is no cleanup.
    with pytest.raises(RuntimeError, match="dispatch failed"):
        play_mouse_click_with_cdp(driver, plan, clock.time, clock.sleep)
    assert [call[1]["type"] for call in driver.calls] == ["mouseMoved"]

    clock = _Clock()

    class PressThenFailDriver(_FakeCdpDriver):
        def execute_cdp_cmd(self, method, params):
            if params.get("type") == "mouseMoved" and any(c[1].get("type") == "mousePressed" for c in self.calls):
                self.calls.append((method, dict(params)))
                raise RuntimeError("dispatch failed")
            self.calls.append((method, dict(params)))

    driver = PressThenFailDriver()
    with pytest.raises(RuntimeError, match="dispatch failed"):
        play_mouse_click_with_cdp(driver, plan, clock.time, clock.sleep)
    assert driver.calls[-1][1]["type"] == "mouseReleased"

class _ImmediateExecutor:
    def submit(self, func, *args, **kwargs):
        return func(*args, **kwargs)

class _FakePage:
    def __init__(self, mouse):
        self.mouse = mouse

@pytest.mark.parametrize("context_cls", [PlaywrightBrowserContext, CamoufoxBrowserContext])
def test_playwright_family_play_mouse_click_single_operation(context_cls):
    mouse = _FakeMouse()
    context = object.__new__(context_cls)
    context._executor = _ImmediateExecutor()
    context._page = _FakePage(mouse)
    context._page_lock = threading.Lock()
    plan = MouseClickPlan(
        samples=(MouseSample(10, 10, 0.0), MouseSample(20, 20, 0.001)),
        settle_delay=0.0,
        hold_before_adjust=0.0,
        hold_after_adjust=0.0,
        release_position=(20, 20),
    )

    assert context.play_mouse_click(plan) == (20, 20)
    assert mouse.calls == [("move", 10, 10), ("move", 20, 20), ("down",), ("up",)]
