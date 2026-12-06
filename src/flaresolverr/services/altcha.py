"""ALTCHA widget service.

ALTCHA (https://github.com/altcha-org/altcha) is a self-hosted proof-of-work
captcha: the `<altcha-widget>` web component fetches a signed challenge and
solves it locally in inline-blob workers (SHA-256/384/512, PBKDF2, and -
in extended builds - argon2id/scrypt). It is not an interstitial page: a
solved widget writes a base64 `{challenge, solution}` payload into a hidden
input inside the form (`input[name="altcha"]` by default; the input name is
configurable via the widget's `name` attribute).

Widget mechanics relevant here (verified against altcha 3.8.0):

- v3 renders into the light DOM (no shadow root) with the root div
  `.altcha[data-state]` exposing the state machine:
  unverified -> verifying -> verified, plus terminal error/expired states.
- The checkbox input lives inside the widget markup in the light DOM, so no
  shadow piercing is needed; some builds/configurations may still use a
  shadow root, which is probed as a fallback.
- The custom element exposes a programmatic `verify()` method - the fallback
  for hidden/floating display modes and backends without clickable access.
- v3 optionally collects a Human Interaction Signature (click/pointer/key
  samples, an `untrusted` synthetic-event counter, `navigator.webdriver`)
  when the server requests it. A real CDP click keeps `untrusted` at zero,
  so the human-like input path is preferred over synthetic clicks.

Like PrivateCaptcha, the proof-of-work is the proof: there is no behavioral
scoring gate beyond the optional HIS collection, so no movement warm-up is
needed.
"""

import logging

logger = logging.getLogger(__name__)
import time
from typing import Any

from selenium.webdriver.common.by import By

from flaresolverr import utils
from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.services.base import ChallengeService

# PoW solve time depends on server-side difficulty; the widget's own solve
# timeout defaults to 90s. Memory-bound algorithms (argon2id/scrypt) are
# slower per iteration but tuned to human-scale durations by the issuer.
SOLVE_TIMEOUT_SECONDS = 60
# Budget for the click-triggered attempt before the verify() fallback fires.
CLICK_TIMEOUT_SECONDS = 25
# The widget element is present in the server HTML immediately but upgrades
# asynchronously once its module script executes. Detection waits briefly for
# the upgrade marker (the rendered .altcha root) before giving up.
UPGRADE_GRACE_SECONDS = 4

# Detection probe: an upgraded, unsolved widget. The .altcha root only exists
# after the custom element upgrades and renders.
DETECT_SCRIPT = """
var root = document.querySelector('altcha-widget .altcha');
if (!root) { return false; }
var state = root.getAttribute('data-state');
if (state === 'verified' || state === 'error' || state === 'expired') { return false; }
return true;
"""

# Upgrade probe: is there a widget element at all (tag present but possibly
# not yet upgraded)? Used to decide whether the upgrade grace applies.
PRESENT_SCRIPT = """
return !!document.querySelector('altcha-widget');
"""

# Widget state probe: payload from the hidden input (the input name defaults
# to 'altcha' but is configurable via the widget's name attribute), plus the
# state machine value for terminal-state detection.
STATE_SCRIPT = """
var state = {payload: null, widgetState: null};
var w = document.querySelector('altcha-widget');
if (w) {
    var root = w.querySelector('.altcha');
    state.widgetState = root ? root.getAttribute('data-state') : null;
    var inputName = w.getAttribute('name') || 'altcha';
    var input = document.querySelector("input[name='" + inputName + "']");
    if (input && input.value) { state.payload = input.value; }
}
return state;
"""

# Programmatic verification trigger exposed on the custom element.
VERIFY_SCRIPT = """
var w = document.querySelector('altcha-widget');
if (!w || typeof w.verify !== 'function') { return false; }
w.verify();
return true;
"""


class AltchaService(ChallengeService):
    name = "altcha"

    def detect(self, driver: BrowserContext) -> bool:
        try:
            if bool(driver.execute_script(DETECT_SCRIPT)):
                logger.info("Challenge detected. ALTCHA widget found.")
                return True
            if not bool(driver.execute_script(PRESENT_SCRIPT)):
                return False
            # The widget element exists but has not upgraded yet (its module
            # script is still executing). Give it a short grace - unlike the
            # fcaptcha render grace this is cheap because upgrade is purely
            # local script execution.
            deadline = time.time() + UPGRADE_GRACE_SECONDS
            while time.time() < deadline:
                time.sleep(0.3)
                if bool(driver.execute_script(DETECT_SCRIPT)):
                    logger.info("Challenge detected. ALTCHA widget found (after upgrade grace).")
                    return True
                # Once upgraded, an already-solved or errored widget means
                # there is nothing to solve - do not burn the rest of the
                # grace.
                if bool(driver.execute_script("return !!document.querySelector('altcha-widget .altcha')")):
                    return False
            return False
        except Exception:  # noqa: BLE001
            logger.debug("ALTCHA detect failed (navigation in progress?), assuming not detected")
            return False

    def resolve(self, driver: BrowserContext) -> None:
        deadline = time.time() + SOLVE_TIMEOUT_SECONDS
        click_deadline = time.time() + CLICK_TIMEOUT_SECONDS
        # Prefer the real user path: a trusted click on the checkbox. This
        # matters when the deployment collects the Human Interaction
        # Signature - synthetic activation increments its untrusted counter.
        checkbox = self._find_checkbox(driver)
        if checkbox is not None:
            utils._human_like_click(driver, checkbox)
        else:
            # Hidden/floating display modes and auto variants use the
            # programmatic trigger the custom element exposes.
            logger.debug("ALTCHA checkbox not clickable, using verify()")
            self._verify(driver)
        payload = self._wait_for_payload(driver, click_deadline)
        if payload:
            self._stash_payload(driver, payload)
            return
        # The click attempt produced no payload (missed click, overlay) -
        # fire the programmatic trigger and wait out the remaining budget.
        if self._verify(driver):
            payload = self._wait_for_payload(driver, deadline)
            if payload:
                self._stash_payload(driver, payload)
                return
        raise RuntimeError("ALTCHA did not produce a solution payload")

    def get_debug_info(self, driver: BrowserContext, stealth_mode: str | None = None) -> dict[str, Any] | None:
        try:
            state = self._read_state(driver)
        except Exception:  # noqa: BLE001
            return None
        # Never leak the payload value into diagnostics.
        if state.get("payload"):
            state["payload"] = True
        state["service"] = self.name
        return state

    def _find_checkbox(self, driver: BrowserContext):
        """Locate the widget's checkbox input.

        v3 renders into the light DOM, so a plain descendant selector finds
        it. Older/alternate builds with a shadow root are probed as a
        fallback on selenium backends.
        """
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, "altcha-widget input[type='checkbox']"):
                try:
                    if el.is_displayed():
                        return el
                except Exception as e:  # noqa: BLE001
                    logger.debug("ALTCHA checkbox visibility probe failed: %s", e)
                    continue
        except Exception as e:  # noqa: BLE001
            logger.debug("ALTCHA light-DOM checkbox probe failed: %s", e)
        return self._find_shadow_checkbox(driver)

    def _find_shadow_checkbox(self, driver: BrowserContext):
        # Deferred import: the playwright/camoufox contexts have no
        # SeleniumElement, and the raw-element duck-typing below degrades to
        # None there anyway.
        from flaresolverr.backends.selenium_context import SeleniumElement

        try:
            for host in driver.find_elements(By.CSS_SELECTOR, "altcha-widget"):
                raw = getattr(host, "_element", host)
                try:
                    shadow = raw.shadow_root  # pyright: ignore[reportAttributeAccessIssue]
                except Exception as e:  # noqa: BLE001
                    logger.debug("ALTCHA shadow_root unavailable: %s", e)
                    continue
                try:
                    checkbox = shadow.find_element(By.CSS_SELECTOR, "input[type='checkbox']")
                    if checkbox.is_displayed():
                        return SeleniumElement(checkbox)
                except Exception as e:  # noqa: BLE001
                    logger.debug("ALTCHA shadow checkbox not usable: %s", e)
                    continue
        except Exception as e:  # noqa: BLE001
            logger.debug("ALTCHA shadow probe failed: %s", e)
        return None

    def _verify(self, driver: BrowserContext) -> bool:
        try:
            return bool(driver.execute_script(VERIFY_SCRIPT))
        except Exception:  # noqa: BLE001
            return False

    def _read_state(self, driver: BrowserContext) -> dict[str, Any]:
        state = driver.execute_script(STATE_SCRIPT)
        return state if isinstance(state, dict) else {}

    def _wait_for_payload(self, driver: BrowserContext, deadline: float) -> str | None:
        while time.time() < deadline:
            state = self._read_state(driver)
            if state.get("payload"):
                return state["payload"]
            # Terminal error/expired states never recover on their own - bail
            # out so the verify() fallback or the final raise happens without
            # burning the budget.
            if state.get("widgetState") in ("error", "expired"):
                return None
            time.sleep(0.5)
        return None

    @staticmethod
    def _stash_payload(driver: BrowserContext, payload: str) -> None:
        # Same pattern as _flaresolverr_raw_post_result: _build_challenge_result
        # picks this up into solution.altcha_payload.
        driver._flaresolverr_altcha_payload = payload  # pyright: ignore[reportAttributeAccessIssue]
        logger.info("ALTCHA payload obtained")
