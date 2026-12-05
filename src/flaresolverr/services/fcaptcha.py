"""FCaptcha checkbox widget service.

FCaptcha (https://github.com/WebDecoy/FCaptcha) is a behavior-scored captcha
that renders an inline checkbox widget ([data-fcaptcha] -> .fcaptcha-checkbox).
It is not an interstitial page: a successful verification leaves a signed token
in a hidden `input[name="fcaptcha_token"]` (name configurable per widget) and
marks the checkbox `aria-checked="true"` / `.verified`.

Scope: only the rendered checkbox widget is solved here. Invisible-mode
sessions are application-driven - the site's own submit handler calls
FCaptcha.execute - so those are driven with request actions/sessions instead.
"""

import logging

logger = logging.getLogger(__name__)
import time
from typing import Any

from selenium.webdriver.common.by import By

from flaresolverr import utils
from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.services.base import ChallengeService

CHECKBOX_CSS = ".fcaptcha-checkbox[role='checkbox']"

# A real verification round-trip is a few hundred ms of signal collection plus
# one server call; this budget also covers the PoW solve the client does.
VERIFY_TIMEOUT_SECONDS = 30
# Retries beyond the second click repeat identical input and fail the same way.
MAX_CLICK_ATTEMPTS = 2

# Single round-trip visibility probe for an unsolved checkbox widget. Solved
# widgets (aria-checked/verified) do not count: they must not re-detect forever
# on every request to the page.
DETECT_SCRIPT = """
function isVisible(el) {
    if (!el) { return false; }
    var rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) { return false; }
    var style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
}
var checkboxes = document.querySelectorAll(".fcaptcha-checkbox[role='checkbox']");
for (var i = 0; i < checkboxes.length; i++) {
    var cb = checkboxes[i];
    if (!isVisible(cb)) { continue; }
    if (cb.getAttribute('aria-checked') === 'true') { continue; }
    if (cb.classList.contains('verified')) { continue; }
    return true;
}
return false;
"""

# Widget state probe: token (via FCaptcha.getResponse so custom
# responseFieldName widgets work, hidden input as fallback), checkbox state.
STATE_SCRIPT = """
function isVisible(el) {
    if (!el) { return false; }
    var rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) { return false; }
    var style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
}
var state = {token: null, checked: false, failed: false, loading: false};
var checkbox = null;
var checkboxes = document.querySelectorAll(".fcaptcha-checkbox[role='checkbox']");
for (var i = 0; i < checkboxes.length; i++) {
    if (isVisible(checkboxes[i])) { checkbox = checkboxes[i]; break; }
}
if (!checkbox) {
    checkboxes = document.querySelectorAll(".fcaptcha-checkbox[role='checkbox']");
    if (checkboxes.length) { checkbox = checkboxes[0]; }
}
var widget = checkbox ? checkbox.closest('.fcaptcha-widget') : null;
if (window.FCaptcha && widget && typeof FCaptcha.getResponse === 'function') {
    try { state.token = FCaptcha.getResponse(widget.id) || null; } catch (e) {}
}
if (!state.token) {
    var container = checkbox ? checkbox.closest('[data-fcaptcha]') : null;
    var input = container
        ? container.querySelector("input[name='fcaptcha_token']")
        : document.querySelector("input[name='fcaptcha_token']");
    if (input && input.value) { state.token = input.value; }
}
if (checkbox) {
    state.checked = checkbox.getAttribute('aria-checked') === 'true';
    state.failed = checkbox.classList.contains('failed');
    state.loading = checkbox.classList.contains('loading');
}
return state;
"""

# Cheap page-level presence probe. The widget renders asynchronously (script
# load -> FCaptcha.render/autoInit), so when FCaptcha exists but the checkbox
# is not rendered yet, detect() gives it a short grace period instead of
# reporting "no challenge". Pages without FCaptcha bail out here and never pay
# the render wait.
PRESENT_SCRIPT = """
return !!(
    window.FCaptcha ||
    document.querySelector("[data-fcaptcha]") ||
    document.querySelector(".fcaptcha-checkbox") ||
    document.querySelector("script[src*='fcaptcha']")
);
"""

# Grace-loop evidence probe: true while waiting for a checkbox to render is
# still worthwhile, false once waiting is certainly wasted. Checkbox widget
# instances expose their .checkbox element; InvisibleSession does not, which
# discriminates the two widget types in FCaptcha.widgets. Without this probe
# both invisible-only deployments (no checkbox ever renders) and already-solved
# widgets (nothing left to wait for) burned the full grace on every request.
KEEP_WAITING_SCRIPT = """
var widgets = (window.FCaptcha && FCaptcha.widgets) || null;
var hasMarkup = !!document.querySelector("[data-fcaptcha]");
if (!widgets || widgets.size === 0) {
    return hasMarkup || !!document.querySelector("script[src*='fcaptcha']");
}
var unsolvedCheckbox = false;
var sawCheckboxWidget = false;
widgets.forEach(function (w) {
    if (w && w.checkbox) {
        sawCheckboxWidget = true;
        var solved = w.checkbox.getAttribute('aria-checked') === 'true' ||
            w.checkbox.classList.contains('verified');
        if (!solved) { unsolvedCheckbox = true; }
    }
});
if (unsolvedCheckbox) { return true; }
return !sawCheckboxWidget && hasMarkup;
"""

RENDER_GRACE_SECONDS = 8


class FCaptchaService(ChallengeService):
    name = "fcaptcha"

    def detect(self, driver: BrowserContext) -> bool:
        try:
            if bool(driver.execute_script(DETECT_SCRIPT)):
                logger.info("Challenge detected. FCaptcha checkbox widget found.")
                return True
            if not driver.execute_script(PRESENT_SCRIPT):
                return False
            deadline = time.time() + RENDER_GRACE_SECONDS
            while time.time() < deadline:
                if driver.execute_script(DETECT_SCRIPT):
                    logger.info("Challenge detected. FCaptcha checkbox widget found.")
                    return True
                # Invisible-only deployments never render a checkbox and solved
                # widgets have nothing left to wait for - bail instead of
                # burning the full grace on every request.
                if not driver.execute_script(KEEP_WAITING_SCRIPT):
                    return False
                time.sleep(0.25)
            return False
        except Exception:  # noqa: BLE001
            logger.debug("FCaptcha detect failed (navigation in progress?), assuming not detected")
            return False

    def resolve(self, driver: BrowserContext) -> None:
        deadline = time.time() + VERIFY_TIMEOUT_SECONDS
        attempts = 0
        last_state: dict[str, Any] = {}
        while attempts < MAX_CLICK_ATTEMPTS and time.time() < deadline:
            checkbox = self._find_checkbox(driver)
            if checkbox is None:
                last_state = self._read_state(driver)
                if last_state.get("token"):
                    self._stash_token(driver, last_state["token"])
                    return
                raise RuntimeError("FCaptcha checkbox widget not found or not visible")
            utils._human_like_click(driver, checkbox)
            attempts += 1
            token, last_state = self._wait_for_token(driver, deadline)
            if token:
                self._stash_token(driver, token)
                return
            logger.debug("FCaptcha attempt %d did not verify (state=%s)", attempts, last_state)
        raise RuntimeError(f"FCaptcha verification did not produce a token (last state: {last_state})")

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

    def _find_checkbox(self, driver: BrowserContext):
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, CHECKBOX_CSS):
                try:
                    if el.is_displayed() and el.get_attribute("aria-checked") != "true":
                        return el
                except Exception as e:  # noqa: BLE001
                    logger.debug("Skipping unreadable FCaptcha checkbox candidate: %s", e)
        except Exception:  # noqa: BLE001
            return None
        return None

    def _read_state(self, driver: BrowserContext) -> dict[str, Any]:
        state = driver.execute_script(STATE_SCRIPT)
        return state if isinstance(state, dict) else {}

    def _wait_for_token(self, driver: BrowserContext, deadline: float) -> tuple[str | None, dict[str, Any]]:
        state: dict[str, Any] = {}
        while time.time() < deadline:
            state = self._read_state(driver)
            if state.get("token"):
                return state["token"], state
            if state.get("failed") and not state.get("loading"):
                return None, state
            time.sleep(0.4)
        return None, state

    @staticmethod
    def _stash_token(driver: BrowserContext, token: str) -> None:
        # Same pattern as _flaresolverr_raw_post_result: _build_challenge_result
        # picks this up into solution.fcaptcha_token.
        driver._flaresolverr_fcaptcha_token = token  # pyright: ignore[reportAttributeAccessIssue]
        logger.info("FCaptcha token obtained")
