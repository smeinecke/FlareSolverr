"""PrivateCaptcha widget service.

PrivateCaptcha (https://github.com/PrivateCaptcha/PrivateCaptcha) is a
proof-of-work captcha: the widget fetches a signed puzzle (blake2b or argon2id)
and solves it locally in WASM workers. It is not an interstitial page: a solved
widget writes the solution token into a hidden input inside the widget container
(`input[name="private-captcha-solution"]`, or `g-recaptcha-response` in
reCAPTCHA compat mode) and exposes it via `privateCaptcha.getResponse()`.

The widget itself renders a `<private-captcha>` custom element with an open
shadow root containing `input#pc-checkbox`. Client-side anti-automation is
limited to puzzle-fetch hints (`navigator.webdriver`, cdc_* properties,
`HeadlessChrome` UA, untrusted activation events) - a real CDP click on the
checkbox produces a clean activation. Solving is purely local, so the token
produced via the documented `privateCaptcha.autoWidget.execute()` API is
identical to a click-triggered one; execute() is the fallback for backends
without shadow-root access and for hidden-display widgets.

Unlike FCaptcha, there is no behavioral scoring: the puzzle is the proof, so no
mouse-movement warm-up is needed.
"""

import logging

logger = logging.getLogger(__name__)
import time
from typing import Any

from selenium.webdriver.common.by import By

from flaresolverr import utils
from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.services.base import ChallengeService

# PoW solve time depends on server-side adaptive difficulty; the live demo
# solves in ~5s but hard puzzles can take much longer.
SOLVE_TIMEOUT_SECONDS = 60
# Budget for the click-triggered attempt before the execute() fallback fires.
# execute() does not restart an in-progress solve (it only finalizes progress
# in that state), so firing it mid-flight is harmless when the click did start
# the workers.
CLICK_TIMEOUT_SECONDS = 25

# Detection probe: a constructed widget (custom element or API instance) that
# is not already verified. Solved widgets do not re-detect on later requests.
DETECT_SCRIPT = """
var w = window.privateCaptcha && window.privateCaptcha.autoWidget;
if (!document.querySelector('private-captcha') && !w) { return false; }
if (w) {
    if (w._state === 'verified') { return false; }
    try { if (w.solution && w.solution()) { return false; } } catch (e) {}
}
return true;
"""

# Widget state probe: solution token via the public API first (covers custom
# solutionField names), then the known hidden inputs. Widget internals are read
# only for progress reporting.
STATE_SCRIPT = """
var state = {token: null, widgetState: null, error: null, progress: null};
var w = window.privateCaptcha && window.privateCaptcha.autoWidget;
if (w) {
    try { state.token = (typeof w.solution === 'function' && w.solution()) || null; } catch (e) {}
    state.widgetState = w._state || null;
    state.error = w._errorCode || null;
    state.progress = w._lastProgress;
}
if (!state.token) {
    var input = document.querySelector(
        ".private-captcha input[name='private-captcha-solution'], " +
        "input[name='private-captcha-solution'], input[name='g-recaptcha-response']");
    if (input && input.value) { state.token = input.value; }
}
return state;
"""

EXECUTE_SCRIPT = """
var w = window.privateCaptcha && window.privateCaptcha.autoWidget;
if (!w || typeof w.execute !== 'function') { return false; }
w.execute();
return true;
"""


class PrivateCaptchaService(ChallengeService):
    name = "privatecaptcha"

    def detect(self, driver: BrowserContext) -> bool:
        try:
            if bool(driver.execute_script(DETECT_SCRIPT)):
                logger.info("Challenge detected. PrivateCaptcha widget found.")
                return True
            return False
        except Exception:  # noqa: BLE001
            logger.debug("PrivateCaptcha detect failed (navigation in progress?), assuming not detected")
            return False

    def resolve(self, driver: BrowserContext) -> None:
        deadline = time.time() + SOLVE_TIMEOUT_SECONDS
        click_deadline = time.time() + CLICK_TIMEOUT_SECONDS
        # Prefer the real user path: a trusted click on the shadow-DOM checkbox
        # sets _userStarted and finalizes work under every start/display mode.
        checkbox = self._find_shadow_checkbox(driver)
        if checkbox is not None:
            utils._human_like_click(driver, checkbox)
        else:
            # Hidden-display widgets and backends without shadow-root support
            # use the documented programmatic trigger instead.
            logger.debug("PrivateCaptcha checkbox not clickable, using execute()")
            self._execute(driver)
        token = self._wait_for_token(driver, click_deadline)
        if token:
            self._stash_token(driver, token)
            return
        # The click attempt produced no solution (missed click, overlay) - fire
        # the programmatic trigger and wait out the remaining budget.
        if self._execute(driver):
            token = self._wait_for_token(driver, deadline)
            if token:
                self._stash_token(driver, token)
                return
        raise RuntimeError("PrivateCaptcha did not produce a solution token")

    def get_debug_info(self, driver: BrowserContext, stealth_mode: str | None = None) -> dict[str, Any] | None:
        try:
            state = self._read_state(driver)
        except Exception:  # noqa: BLE001
            return None
        # Never leak the token value into diagnostics.
        if state.get("token"):
            state["token"] = True
        state["service"] = self.name
        return state

    def _find_shadow_checkbox(self, driver: BrowserContext):
        """Locate input#pc-checkbox inside the <private-captcha> shadow root.

        Shadow piercing is a selenium-only feature; on backends that do not
        expose it (playwright/camoufox) this returns None and resolve() falls
        back to the execute() API.
        """
        # Deferred import: the playwright/camoufox contexts have no
        # SeleniumElement, and the raw-element duck-typing below degrades to
        # None there anyway.
        from flaresolverr.backends.selenium_context import SeleniumElement

        try:
            hosts = driver.find_elements(By.CSS_SELECTOR, "private-captcha")
            logger.debug("PrivateCaptcha shadow probe: %d host elements", len(hosts))
            for host in hosts:
                raw = getattr(host, "_element", host)
                try:
                    shadow = raw.shadow_root  # pyright: ignore[reportAttributeAccessIssue]
                except Exception as e:  # noqa: BLE001
                    logger.debug("PrivateCaptcha shadow_root unavailable: %s", e)
                    continue
                try:
                    checkbox = shadow.find_element(By.CSS_SELECTOR, "input#pc-checkbox")
                except Exception as e:  # noqa: BLE001
                    logger.debug("PrivateCaptcha checkbox not found in shadow root: %s", e)
                    continue
                try:
                    if checkbox.is_displayed():
                        return SeleniumElement(checkbox)
                    logger.debug("PrivateCaptcha checkbox present but not displayed")
                except Exception as e:  # noqa: BLE001
                    logger.debug("PrivateCaptcha checkbox visibility probe failed: %s", e)
                    continue
        except Exception as e:  # noqa: BLE001
            logger.debug("PrivateCaptcha shadow probe failed: %s", e)
            return None
        return None

    def _execute(self, driver: BrowserContext) -> bool:
        try:
            return bool(driver.execute_script(EXECUTE_SCRIPT))
        except Exception:  # noqa: BLE001
            return False

    def _read_state(self, driver: BrowserContext) -> dict[str, Any]:
        state = driver.execute_script(STATE_SCRIPT)
        return state if isinstance(state, dict) else {}

    def _wait_for_token(self, driver: BrowserContext, deadline: float) -> str | None:
        while time.time() < deadline:
            state = self._read_state(driver)
            if state.get("token"):
                return state["token"]
            # STATE_ERROR (puzzle fetch failure, worker failure) never recovers
            # on its own - bail out so the execute() fallback or the final
            # raise happens without burning the budget. Zero puzzles are not
            # affected: they short-circuit to verified without entering the
            # error state.
            if state.get("widgetState") == "error":
                return None
            time.sleep(0.5)
        return None

    @staticmethod
    def _stash_token(driver: BrowserContext, token: str) -> None:
        # Same pattern as _flaresolverr_raw_post_result: _build_challenge_result
        # picks this up into solution.privatecaptcha_token.
        driver._flaresolverr_privatecaptcha_token = token  # pyright: ignore[reportAttributeAccessIssue]
        logger.info("PrivateCaptcha token obtained")
