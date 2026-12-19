"""Cloudflare challenge service."""

import logging

logger = logging.getLogger(__name__)
import time
from typing import Any

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.services.base import ChallengeService, _wait_for_redirect
from flaresolverr.turnstile_click import click_turnstile
from flaresolverr.utils import (
    _human_like_click,
    _random_delay,
    collect_failure_evidence,
    get_config_browser_wait_timeout,
    get_config_challenge_probe_grace,
)

HARD_BLOCK_TEXT = "Incompatible browser extension or network configuration"

CLOUDFLARE_TITLES = [
    "Just a moment...",
    "Nur einen Moment…",
]

CLOUDFLARE_SELECTORS = [
    "#cf-challenge-running",
    ".ray_id",
    ".attack-box",
    "#cf-please-wait",
    "#challenge-spinner",
    "#trk_jschal_js",
    "#turnstile-wrapper",
    ".lds-ring",
    "td.info #js_info",
    "div.vc div.text-box h2",
]

# Selector list matching any member: detection costs one WebDriver round trip
# instead of one per selector on clean pages, where every selector misses.
CLOUDFLARE_SELECTOR_LIST = ", ".join(CLOUDFLARE_SELECTORS)

# Single round-trip DOM probe for the visible challenge state.
# All checks are visibility-aware: hidden template markup (which always
# contains strings like "Verification successful. Waiting for") does not
# count — only rendered, non-zero-size, non-display:none elements.
CHALLENGE_PROBE_SCRIPT = """
function isVisible(el) {
    if (!el) { return false; }
    var rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) { return false; }
    var style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
}
function hasVisibleLeafText(marker) {
    var els = document.querySelectorAll('div, span, p, h1, h2, h3, td, section');
    for (var i = 0; i < els.length; i++) {
        var el = els[i];
        if (el.children.length === 0 && el.textContent.indexOf(marker) !== -1 && isVisible(el)) {
            return true;
        }
    }
    return false;
}
var verifyButton = document.querySelector("input[type='button'][value='Verify you are human']");
var challengeIframes = document.querySelectorAll(
    "iframe[src*='challenges.cloudflare.com'], iframe[src*='turnstile']"
);
var visibleIframe = false;
for (var i = 0; i < challengeIframes.length; i++) {
    if (isVisible(challengeIframes[i])) { visibleIframe = true; break; }
}
var wrapper = document.getElementById('turnstile-wrapper');
var wrapperHasControl = !!(wrapper && isVisible(wrapper) && wrapper.querySelector('iframe, input'));
var iframeSrcs = [];
var allIframes = document.querySelectorAll('iframe');
for (var j = 0; j < allIframes.length && j < 5; j++) {
    iframeSrcs.push(allIframes[j].getAttribute('src') || '(no src)');
}
// window.frames counts every top-level child frame — including widgets
// mounted inside closed shadow roots, which DOM queries cannot see
// (observed on Camoufox/Firefox managed challenges).
var hiddenFrameCount = Math.max(
    0, window.frames.length - document.querySelectorAll('iframe, frame').length
);
return {
    verifyButton: !!(verifyButton && isVisible(verifyButton)),
    challengeIframe: visibleIframe,
    turnstileWrapperWithControl: wrapperHasControl,
    verifyingTextVisible: hasVisibleLeafText('Verifying you are human'),
    successTextVisible: hasVisibleLeafText('Verification successful'),
    iframeSrcs: iframeSrcs,
    hiddenFrameCount: hiddenFrameCount
};
"""


class CloudflareService(ChallengeService):
    name = "cloudflare"
    # Written by _should_attempt_verify_click; resolve() reads it to track the
    # bare-probe streak for the no-marker keyboard fallback.
    _last_probe_state: dict[str, Any] | None = None

    def detect(self, driver: BrowserContext) -> bool:
        try:
            page_title = (driver.title or "").strip()
        except Exception:  # noqa: BLE001
            logger.debug("Cloudflare detect: failed to read title during navigation")
            return False
        for title in CLOUDFLARE_TITLES:
            if title.lower() == page_title.lower():
                logger.info("Challenge detected. Title found: " + page_title)
                return True
        try:
            found_elements = driver.find_elements(By.CSS_SELECTOR, CLOUDFLARE_SELECTOR_LIST)
        except Exception:  # noqa: BLE001
            logger.debug("Cloudflare detect: failed to query selector during navigation")
            return False
        if len(found_elements) == 0:
            return False
        # Identify the matching selector for the log. This only runs on actual
        # challenge pages, where the extra round trips are irrelevant compared
        # to the resolve time.
        matched = None
        for selector in CLOUDFLARE_SELECTORS:
            try:
                if len(driver.find_elements(By.CSS_SELECTOR, selector)) > 0:
                    matched = selector
                    break
            except Exception:  # noqa: BLE001
                logger.debug("Cloudflare detect: selector re-query failed during navigation")
                continue
        logger.info("Challenge detected. Selector found: " + (matched or CLOUDFLARE_SELECTOR_LIST))
        return True

    def resolve(self, driver: BrowserContext) -> None:
        html_element = self._get_html_element(driver)
        if html_element is None:
            return
        browser_wait_timeout = get_config_browser_wait_timeout()
        attempt = 0
        resolve_start = time.time()
        last_verify_click_ts = 0.0
        click_cooldown_seconds = 10.0
        # Challenge state probing forces synchronous layout and walks the whole
        # DOM on the challenge page every poll — measured to stall Turnstile's
        # automatic verification (challenge never resolved while probing ran,
        # resolved in ~4s without it). Give auto-verification an undisturbed
        # window before probing or clicking; interactive challenges wait for
        # input anyway, so the delay costs nothing there.
        probe_grace_seconds = get_config_challenge_probe_grace()
        # After the grace window the probe still forces layout on the live
        # challenge page; rate-limit it so a slow auto-verify is not kept
        # stalled by per-second DOM walks.
        last_probe_ts = 0.0
        probe_interval_seconds = 5.0
        # Streak of consecutive probes that found no marker at all. Engines
        # that hide the widget in a closed shadow root without exposing it via
        # window.frames (Camoufox on Firefox >=156) show zero markers — after
        # the first bare probe we allow the keyboard click path anyway; on a
        # confirmed CF challenge page TAB+SPACE is inert when no widget exists.
        no_marker_streak = 0
        # Number of verify-click attempts; the tab count cycles 1-3 per attempt
        # since other focusable elements may precede the checkbox.
        verify_click_attempts = 0

        while True:
            attempt += 1
            try:
                for title in CLOUDFLARE_TITLES:
                    logger.debug("Waiting for title (attempt " + str(attempt) + "): " + title)
                    if not driver.wait_for_title_not(title, browser_wait_timeout):
                        raise TimeoutError("Timed out waiting for Cloudflare title to change")
                for selector in CLOUDFLARE_SELECTORS:
                    logger.debug("Waiting for selector (attempt " + str(attempt) + "): " + selector)
                    if not driver.wait_for_absence(By.CSS_SELECTOR, selector, browser_wait_timeout):
                        raise TimeoutError("Timed out waiting for Cloudflare selector to disappear")
                break
            except Exception:  # noqa: BLE001
                logger.debug("Timeout waiting for selector")
                page_source = ""
                try:
                    page_source = driver.page_source
                except Exception:  # noqa: BLE001
                    logger.debug("Could not read page source during navigation")
                if HARD_BLOCK_TEXT in page_source:
                    raise RuntimeError("Cloudflare hard block: Incompatible browser extension or network configuration")
                now = time.time()
                if now - resolve_start < probe_grace_seconds:
                    logger.debug(
                        "Skipping challenge-state probe: grace period (%.1fs remaining)",
                        probe_grace_seconds - (now - resolve_start),
                    )
                elif now - last_probe_ts < probe_interval_seconds:
                    logger.debug(
                        "Skipping challenge-state probe: probe backoff (%.1fs remaining)",
                        probe_interval_seconds - (now - last_probe_ts),
                    )
                else:
                    last_probe_ts = now
                    if self._should_attempt_verify_click(driver, allow_no_marker_click=no_marker_streak >= 2):
                        no_marker_streak = 0
                        if now - last_verify_click_ts >= click_cooldown_seconds:
                            # Focus stays inside the widget after an attempt, so
                            # TAB would move past the checkbox on retries. Reset
                            # to the page top first and vary the tab count.
                            verify_click_attempts += 1
                            # Prefer a trusted CDP mouse click on the widget
                            # checkbox; fall back to the TAB+SPACE keyboard
                            # path when no Turnstile iframe is reachable.
                            if not click_turnstile(driver, ready_timeout=3):
                                self._reset_focus(driver)
                                self._click_verify(driver, num_tabs=(verify_click_attempts - 1) % 3 + 1)
                            else:
                                time.sleep(3)
                            last_verify_click_ts = now
                            # Dispatch alone is not activation — re-probe so the log
                            # records whether the click actually changed state.
                            try:
                                after = self._probe_challenge_state(driver)
                                if isinstance(after, dict):
                                    if after.get("successTextVisible"):
                                        logger.info("Verify click produced a visible success state")
                                    elif after.get("verifyButton") or after.get("challengeIframe"):
                                        logger.debug("Verify click dispatched; interactive control still present")
                                    else:
                                        logger.debug("Verify click dispatched; control gone, waiting for transition")
                            except Exception:  # noqa: BLE001
                                logger.debug("Post-click state probe failed")
                        else:
                            remaining = click_cooldown_seconds - (now - last_verify_click_ts)
                            logger.debug("Skipping verify click due to cooldown (%.1fs remaining)", remaining)
                    else:
                        state = getattr(self, "_last_probe_state", None)
                        if isinstance(state, dict) and not self._state_has_any_marker(state):
                            no_marker_streak += 1
                            logger.debug(
                                "Skipping verify click: no challenge markers (bare-probe streak %d)",
                                no_marker_streak,
                            )
                        else:
                            no_marker_streak = 0
                            logger.debug("Skipping verify click: challenge appears to be in automatic verification mode")
                html_element = self._get_html_element(driver)
                if html_element is None:
                    continue

        _wait_for_redirect(driver, html_element, browser_wait_timeout)

    def get_debug_info(self, driver: BrowserContext, stealth_mode: str | None = None) -> dict[str, Any] | None:
        """Collect a bounded failure record for Cloudflare challenge timeouts.

        Includes the generic browser/response evidence plus Cloudflare-specific
        state from window._cf_chl_opt and the rendered iframe/error elements.
        Cookie values and POST bodies are never included.
        """
        info = collect_failure_evidence(driver, stealth_mode=stealth_mode)

        def _safe(fn, default=None):
            try:
                return fn()
            except Exception:  # noqa: BLE001
                return default

        cf_opt = _safe(lambda: driver.execute_script("return window._cf_chl_opt || null"))
        if isinstance(cf_opt, dict):
            info["cfChallenge"] = {
                "cType": cf_opt.get("cType"),
                "cRay": cf_opt.get("cRay"),
                "cNounce": cf_opt.get("cNounce"),
                "cvId": cf_opt.get("cvId"),
                "md": cf_opt.get("md"),
            }
        iframe_srcs = _safe(lambda: [f.get_attribute("src") for f in driver.find_elements(By.TAG_NAME, "iframe")], [])
        info["iframes"] = [src for src in (iframe_srcs or []) if src][:10]
        info["visibleErrorText"] = _safe(
            lambda: driver.execute_script(
                """
                var texts = [];
                var walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
                var node;
                while (node = walker.nextNode()) {
                    var t = node.textContent.trim();
                    if (t.length > 4 && t.length < 200 && node.parentElement && node.parentElement.offsetParent !== null) {
                        texts.push(t);
                    }
                    if (texts.length >= 15) break;
                }
                return texts;
                """
            ),
            [],
        )
        info["challengePresent"] = _safe(lambda: self.detect(driver), None)
        return info

    def _probe_challenge_state(self, driver: BrowserContext) -> dict[str, Any] | None:
        """Evaluate the visible challenge DOM state in one round-trip."""
        return driver.execute_script(CHALLENGE_PROBE_SCRIPT)

    @staticmethod
    def _state_has_any_marker(state: dict[str, Any]) -> bool:
        """True when the probe saw anything at all — interactive controls,
        shadow-hidden frames, or auto-verification/success text."""
        return any(
            state.get(key)
            for key in (
                "verifyButton",
                "challengeIframe",
                "turnstileWrapperWithControl",
                "hiddenFrameCount",
                "verifyingTextVisible",
                "successTextVisible",
            )
        )

    def _should_attempt_verify_click(self, driver: BrowserContext, allow_no_marker_click: bool = False) -> bool:
        try:
            state = self._probe_challenge_state(driver)
        except Exception as e:  # noqa: BLE001
            logger.debug("_should_attempt_verify_click: exception %s", e)
            self._last_probe_state = None
            return False
        self._last_probe_state = state
        if not isinstance(state, dict):
            return False

        # A visible success state means the challenge already passed — never click.
        if state.get("successTextVisible"):
            logger.debug("_should_attempt_verify_click: False (visible success state)")
            return False

        # A rendered interactive control means the challenge wants a click.
        if state.get("verifyButton") or state.get("challengeIframe") or state.get("turnstileWrapperWithControl"):
            logger.debug("_should_attempt_verify_click: True (interactive control present)")
            return True

        # A top-level frame with no matching DOM element is a widget mounted
        # inside a shadow root (Camoufox/Firefox managed challenge): invisible
        # to DOM probes but still an interactive control reachable via TAB+SPACE.
        if state.get("hiddenFrameCount"):
            logger.debug(
                "_should_attempt_verify_click: True (shadow-hidden top-level frame, count=%s)",
                state.get("hiddenFrameCount"),
            )
            return True

        # Visible "Verifying..." text with no control = automatic managed
        # challenge; blind clicks would hit arbitrary page elements.
        if state.get("verifyingTextVisible"):
            logger.debug("_should_attempt_verify_click: False (automatic verification in progress)")
            return False

        # Zero markers on a confirmed Cloudflare challenge page: the widget may
        # live in a closed shadow root that neither DOM queries nor
        # window.frames expose (Camoufox on Firefox >=156 no longer reports
        # shadow frames there). The caller enables this after auto-verify had
        # an undisturbed probe cycle; TAB+SPACE is inert when no widget exists.
        if allow_no_marker_click:
            logger.debug(
                "_should_attempt_verify_click: True (no markers; keyboard fallback). iframes=%s hiddenFrames=%s",
                state.get("iframeSrcs"),
                state.get("hiddenFrameCount"),
            )
            return True

        logger.debug(
            "_should_attempt_verify_click: False (no markers). iframes=%s hiddenFrames=%s",
            state.get("iframeSrcs"),
            state.get("hiddenFrameCount"),
        )
        return False

    def _reset_focus(self, driver: BrowserContext) -> None:
        # Move the keyboard focus to the top of the page, so the next TAB
        # reaches the first focusable element (usually the Cloudflare checkbox).
        try:
            driver.switch_to_default_content()
            driver.execute_script("""
                let old = document.getElementById('__focus_helper');
                if (old) old.remove();

                let el = document.createElement('button');
                el.id = '__focus_helper';
                el.style.position = 'fixed';
                el.style.top = '0';
                el.style.left = '0';
                el.style.opacity = '0.01';
                el.style.pointerEvents = 'none';
                document.body.prepend(el);
                el.focus();
            """)
        except Exception:  # noqa: BLE001
            logger.debug("Unable to reset the focus on the page.")

    def _click_verify(self, driver: BrowserContext, num_tabs: int = 1) -> None:
        try:
            logger.debug("Try to find the Cloudflare verify checkbox...")
            actions = driver.action_chain()
            actions.pause(_random_delay(4.0, 6.0))
            for _ in range(num_tabs):
                actions.send_keys(Keys.TAB).pause(_random_delay(0.08, 0.15))
            actions.pause(_random_delay(0.8, 1.2))
            actions.send_keys(Keys.SPACE).perform()
            logger.debug(f"Cloudflare verify checkbox clicked after {num_tabs} tabs!")
        except Exception:  # noqa: BLE001
            logger.debug("Cloudflare verify checkbox not found on the page.")
        finally:
            driver.switch_to_default_content()

        try:
            logger.debug("Try to find the Cloudflare 'Verify you are human' button...")
            button = driver.find_element(
                by=By.XPATH,
                value="//input[@type='button' and @value='Verify you are human']",
            )
            if button:
                _human_like_click(driver, button)
                logger.debug("The Cloudflare 'Verify you are human' button found and clicked!")
        except Exception:  # noqa: BLE001
            logger.debug("The Cloudflare 'Verify you are human' button not found on the page.")

        time.sleep(_random_delay(1.5, 2.5))
