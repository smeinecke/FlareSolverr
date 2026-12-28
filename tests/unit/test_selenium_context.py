"""Regression tests for the Selenium BrowserContext adapter."""

from flaresolverr.backends.selenium_context import SeleniumActionChainBuilder, SeleniumBrowserContext
from flaresolverr.mouse_input import MouseClickPlan, MouseSample

class _RecordingDriver:
    def __init__(self) -> None:
        self.commands = []

    def execute(self, command, params):
        self.commands.append((command, params))

def test_action_chain_serializes_zero_duration_pointer_moves():
    """Issue #280: Selenium defaults pointerMove to 250ms on top of our pauses."""
    driver = _RecordingDriver()

    builder = SeleniumActionChainBuilder(driver)
    builder.move_by_offset(10, 20).pause(0.025).click_and_hold().release().perform()

    assert len(driver.commands) == 1
    command, payload = driver.commands[0]
    assert command == "actions"
    pointer = next(source for source in payload["actions"] if source["type"] == "pointer")
    actions = pointer["actions"]
    assert [action["type"] for action in actions] == [
        "pointerMove",
        "pause",
        "pointerDown",
        "pointerUp",
    ]
    assert actions[0]["duration"] == 0
    assert actions[1]["duration"] == 25
    assert actions[2]["button"] == 0
    assert actions[3]["button"] == 0

def test_play_mouse_click_serializes_one_absolute_w3c_pointer_sequence():
    driver = _RecordingDriver()
    context = SeleniumBrowserContext(driver)
    plan = MouseClickPlan(
        samples=(MouseSample(10, 20, 0.0), MouseSample(30, 40, 0.03)),
        settle_delay=0.02,
        hold_before_adjust=0.015,
        hold_after_adjust=0.03,
        release_position=(31, 40),
    )

    assert context.play_mouse_click(plan) == (31, 40)
    assert len(driver.commands) == 1
    command, payload = driver.commands[0]
    assert command == "actions"
    assert len(payload["actions"]) == 1
    pointer = payload["actions"][0]
    assert pointer["type"] == "pointer"
    actions = pointer["actions"]
    assert [action["type"] for action in actions] == [
        "pointerMove",
        "pause",
        "pointerMove",
        "pause",
        "pointerDown",
        "pause",
        "pointerMove",
        "pause",
        "pointerUp",
    ]
    assert actions[0]["duration"] == 0
    assert actions[0]["x"] == 10
    assert actions[0]["y"] == 20
    assert actions[1]["duration"] == 30
    assert actions[2]["x"] == 30
    assert actions[2]["y"] == 40
    assert actions[3]["duration"] == 20
    assert actions[5]["duration"] == 15
    assert actions[6]["x"] == 31
    assert actions[7]["duration"] == 30

def test_mouse_position_forwards_to_underlying_driver():
    driver = _RecordingDriver()
    first = SeleniumBrowserContext(driver)
    second = SeleniumBrowserContext(driver)

    first._flaresolverr_mouse_pos = (123, 45)

    assert driver._flaresolverr_mouse_pos == (123, 45)
    assert second._flaresolverr_mouse_pos == (123, 45)
