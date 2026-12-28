import logging
from typing import Any

from selenium.common import TimeoutException
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.expected_conditions import (
    presence_of_element_located,
    staleness_of,
    title_is,
    visibility_of_element_located,
)
from selenium.webdriver.support.wait import WebDriverWait

from flaresolverr.backends.browser_context import ActionChainBuilder, BrowserContext, Element
from flaresolverr.mouse_input import MouseClickPlan

logger = logging.getLogger(__name__)


class SeleniumElement(Element):
    """Wraps a Selenium WebElement to satisfy the Element protocol."""

    def __init__(self, element) -> None:
        self._element = element

    def click(self) -> None:
        self._element.click()

    def clear(self) -> None:
        self._element.clear()

    def send_keys(self, text: str) -> None:
        self._element.send_keys(text)

    def get_attribute(self, name: str) -> str | None:
        return self._element.get_attribute(name)

    @property
    def text(self) -> str:
        return self._element.text

    @property
    def location(self) -> dict[str, int]:
        return self._element.location

    @property
    def size(self) -> dict[str, int]:
        return self._element.size

    def is_displayed(self) -> bool:
        return self._element.is_displayed()


class SeleniumActionChainBuilder(ActionChainBuilder):
    """Wraps Selenium ActionChains."""

    def __init__(self, driver: WebDriver) -> None:
        self._actions = ActionChains(driver, duration=0)

    def _unwrap(self, element: Element | None):
        if element is None:
            return None
        if isinstance(element, SeleniumElement):
            return element._element
        raise TypeError(f"Expected SeleniumElement, got {type(element).__name__}")

    def move_to_element(self, element: Element) -> "SeleniumActionChainBuilder":
        unwrapped = self._unwrap(element)
        if unwrapped is None:
            raise ValueError("move_to_element requires a non-None element")
        self._actions.move_to_element(unwrapped)
        return self

    def move_by_offset(self, x: int, y: int) -> "SeleniumActionChainBuilder":
        self._actions.move_by_offset(x, y)
        return self

    def move_to_element_with_offset(self, element: Element, xoffset: int, yoffset: int) -> "SeleniumActionChainBuilder":
        unwrapped = self._unwrap(element)
        if unwrapped is None:
            raise ValueError("move_to_element_with_offset requires a non-None element")
        self._actions.move_to_element_with_offset(unwrapped, xoffset, yoffset)
        return self

    def pause(self, seconds: float) -> "SeleniumActionChainBuilder":
        self._actions.pause(seconds)
        return self

    def click(self, element: Element | None = None) -> "SeleniumActionChainBuilder":
        self._actions.click(self._unwrap(element))
        return self

    def click_and_hold(self) -> "SeleniumActionChainBuilder":
        self._actions.click_and_hold()
        return self

    def release(self) -> "SeleniumActionChainBuilder":
        self._actions.release()
        return self

    def send_keys(self, *keys: str) -> "SeleniumActionChainBuilder":
        for key in keys:
            self._actions.send_keys(key)
        return self

    def perform(self) -> None:
        self._actions.perform()


class SeleniumBrowserContext(BrowserContext):
    """Wraps a Selenium WebDriver to satisfy the BrowserContext protocol."""

    def __init__(self, driver: WebDriver) -> None:
        self._driver = driver

    def get(self, url: str) -> None:
        self._driver.get(url)

    def execute_script(self, script: str, *args: Any) -> Any:
        unwrapped = [a._element if isinstance(a, SeleniumElement) else a for a in args]
        return self._driver.execute_script(script, *unwrapped)

    def find_element(self, by: str, value: str) -> Element:
        return SeleniumElement(self._driver.find_element(by, value))

    def find_elements(self, by: str, value: str) -> list[Element]:
        return [SeleniumElement(el) for el in self._driver.find_elements(by, value)]

    @property
    def page_source(self) -> str:
        return self._driver.page_source

    @property
    def title(self) -> str:
        return self._driver.title

    @property
    def current_url(self) -> str:
        return self._driver.current_url

    def add_cookie(self, cookie: dict[str, Any]) -> None:
        self._driver.add_cookie(cookie)

    def delete_cookie(self, name: str) -> None:
        self._driver.delete_cookie(name)

    def get_cookies(self) -> list[dict[str, Any]]:
        return self._driver.get_cookies()

    def delete_all_cookies(self) -> None:
        self._driver.delete_all_cookies()

    @property
    def capabilities(self) -> dict[str, Any]:
        return dict(self._driver.capabilities or {})

    def set_script_timeout(self, seconds: float) -> None:
        self._driver.set_script_timeout(seconds)

    def get_log(self, log_type: str) -> list[dict[str, Any]]:
        return self._driver.get_log(log_type)

    def get_screenshot_as_base64(self) -> str:
        return self._driver.get_screenshot_as_base64()

    def switch_to_default_content(self) -> None:
        self._driver.switch_to.default_content()

    def get_alert_text(self) -> str:
        return self._driver.switch_to.alert.text

    def dismiss_alert(self) -> None:
        self._driver.switch_to.alert.dismiss()

    def close(self) -> None:
        self._driver.close()

    def quit(self) -> None:
        self._driver.quit()

    def execute_cdp_cmd(self, method: str, params: dict[str, Any]) -> Any:
        return self._driver.execute_cdp_cmd(method, params)

    def action_chain(self) -> ActionChainBuilder:
        return SeleniumActionChainBuilder(self._driver)

    @property
    def _flaresolverr_mouse_pos(self):
        return getattr(self._driver, "_flaresolverr_mouse_pos", None)

    @_flaresolverr_mouse_pos.setter
    def _flaresolverr_mouse_pos(self, value) -> None:
        self._driver._flaresolverr_mouse_pos = value  # type: ignore[attr-defined]

    def play_mouse_click(self, plan: MouseClickPlan) -> tuple[int, int]:
        """Queue the complete click as one zero-duration W3C action submission."""
        actions = SeleniumActionChainBuilder(self._driver)._actions
        pointer = actions.w3c_actions.pointer_action
        previous_t = plan.samples[0].t
        pointer.move_to_location(plan.samples[0].x, plan.samples[0].y)
        for sample in plan.samples[1:]:
            pointer.pause(max(0.0, sample.t - previous_t))
            pointer.move_to_location(sample.x, sample.y)
            previous_t = sample.t
        pointer.pause(plan.settle_delay)
        pointer.pointer_down()
        if plan.release_position != plan.press_position:
            pointer.pause(plan.hold_before_adjust)
            pointer.move_to_location(*plan.release_position)
            pointer.pause(plan.hold_after_adjust)
        else:
            pointer.pause(plan.hold_seconds)
        pointer.pointer_up()
        try:
            actions.perform()
        except Exception:
            try:
                ActionChains(self._driver, duration=0).release().perform()
            except Exception as cleanup_error:  # noqa: BLE001
                logger.debug("mouse release cleanup failed after action error: %s", cleanup_error)
            raise
        return plan.release_position

    def wait_for_presence(self, by: str, value: str, timeout: float) -> Element:
        return SeleniumElement(WebDriverWait(self._driver, timeout).until(presence_of_element_located((by, value))))

    def wait_for_absence(self, by: str, value: str, timeout: float) -> bool:
        WebDriverWait(self._driver, timeout).until_not(presence_of_element_located((by, value)))
        return True

    def wait_for_visibility(self, by: str, value: str, timeout: float) -> Element:
        return SeleniumElement(WebDriverWait(self._driver, timeout).until(visibility_of_element_located((by, value))))

    def wait_for_title(self, title: str, timeout: float) -> bool:
        try:
            WebDriverWait(self._driver, timeout).until(title_is(title))
            return True
        except TimeoutException:
            return False

    def wait_for_title_not(self, title: str, timeout: float) -> bool:
        try:
            WebDriverWait(self._driver, timeout).until_not(title_is(title))
            return True
        except TimeoutException:
            return False

    def wait_for_staleness(self, element: Element, timeout: float) -> bool:
        if not isinstance(element, SeleniumElement):
            raise TypeError(f"Expected SeleniumElement, got {type(element).__name__}")
        WebDriverWait(self._driver, timeout).until(staleness_of(element._element))
        return True

    def get_user_agent(self) -> str:
        from flaresolverr import utils

        return utils.get_user_agent(self._driver)

    def apply_user_agent_override(self, user_agent: str) -> None:
        from flaresolverr import utils

        utils.apply_user_agent_override(self._driver, user_agent)

    def apply_proxy(self, proxy: dict[str, Any] | None) -> None:
        from flaresolverr import utils

        if hasattr(self._driver, "_proxy_ext_id"):
            utils.apply_proxy_to_session(self._driver, proxy)
            return
        raise NotImplementedError("Dynamic proxy switching is not supported by this backend. Destroy and recreate the session to change the proxy.")
