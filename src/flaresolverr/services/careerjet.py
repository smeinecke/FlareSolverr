"""Careerjet hidden captcha challenge service.

The Careerjet interstitial is not a Cloudflare challenge: the page loads
https://captcha.careerjet.net/v1/api.js and calls
cj_captcha_trigger(site_key, 'cj_captcha_callback'), which mounts a hidden
sandboxed iframe producing a verification token. cj_captcha_callback posts
it to /bi-verifycc; on success the page reloads onto the real site.

Some variants gate the hidden captcha behind a Cloudflare Turnstile widget
(.cf-turnstile): its cf_callback posts /bi-verify first and only then calls
cj_captcha_trigger. resolve() therefore clicks a rendered Turnstile checkbox
(after a grace period for auto-verification) and otherwise just waits for
the chain to reload the page.

A denied token leaves the interstitial in place with the #birp container
populated - reported as a failed challenge instead of being returned as a
successful response (upstream FlareSolverr#1823).
"""

import logging
import time
from typing import Any

from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.services.base import ChallengeService
from flaresolverr.turnstile_click import click_turnstile
from flaresolverr.utils import collect_failure_evidence, get_config_challenge_probe_grace

logger = logging.getLogger(__name__)

# Single round-trip DOM probe for the interstitial state. Detection markers
# are the api.js script tag, the hidden captcha iframe and the inline
# cj_captcha_callback hook - each only exists on the interstitial page.
STATE_PROBE_SCRIPT = """
var responseInput = document.querySelector('input[name="cf-turnstile-response"]');
var birp = document.getElementById('birp');
return {
  apiScript: !!document.querySelector('script[src*="captcha.careerjet.net"]'),
  hiddenFrame: !!document.querySelector('iframe[src*="captcha.careerjet.net"]'),
  callbackHook: typeof window.cj_captcha_callback === 'function',
  turnstilePresent: !!document.querySelector('.cf-turnstile'),
  turnstileSolved: !!(responseInput && responseInput.value),
  turnstileFailed: !!document.querySelector('.cf-turnstile .alert-error, .cf-turnstile .alert'),
  rejected: !!(birp && birp.children.length > 0)
};
"""

# The whole chain (Turnstile verify -> /bi-verify -> hidden iframe ->
# /bi-verifycc -> reload) finished in <15s in live tests; the outer request
# timeout bounds it further, this just produces a useful error earlier.
RESOLVE_TIMEOUT_SECONDS = 45
# A /bi-verifycc 403 populates #birp with the report-problem UI. The same
# response can eval a retry of the hidden captcha (json.c), so a populated
# #birp is not immediately terminal - but if it persists the verdict is final.
REJECTION_GRACE_SECONDS = 15
CLICK_COOLDOWN_SECONDS = 8.0
POLL_SECONDS = 0.5
# A reload (success or the 409 expired-challenge retry) leaves a window where
# the probe evaluates on the new document before its body is parsed - zero
# markers without the challenge being cleared. Only treat the interstitial as
# gone when probes stay markerless for this span.
CLEAR_CONFIRM_SECONDS = 1.5


class CareerjetService(ChallengeService):
    name = "careerjet"

    def detect(self, driver: BrowserContext) -> bool:
        state = self._probe(driver)
        return state is not None and self._has_markers(state)

    def resolve(self, driver: BrowserContext) -> None:
        deadline = time.monotonic() + RESOLVE_TIMEOUT_SECONDS
        # Turnstile auto-verification stalls under DOM probing/clicks; give it
        # the same undisturbed window the Cloudflare resolver grants.
        grace_end = time.monotonic() + get_config_challenge_probe_grace()
        last_click_ts = 0.0
        rejected_since: float | None = None
        clear_since: float | None = None
        while True:
            now = time.monotonic()
            state = self._probe(driver)
            if now >= deadline:
                detail = "token rejected by captcha.careerjet.net" if rejected_since is not None else "verification flow did not complete"
                raise RuntimeError(f"Careerjet captcha not cleared within {RESOLVE_TIMEOUT_SECONDS}s ({detail})")
            if state is not None and not self._has_markers(state):
                if clear_since is not None and now - clear_since >= CLEAR_CONFIRM_SECONDS:
                    # Interstitial markers durably gone - the post-verification
                    # reload landed on the real page.
                    return
                if clear_since is None:
                    clear_since = now
                time.sleep(POLL_SECONDS)
                continue
            if state is None:
                # Navigation in progress - likely the post-verify reload. The
                # clear-confirmation window is kept: probe errors neither prove
                # nor disprove which page the reload is bringing up.
                time.sleep(POLL_SECONDS)
                continue
            # Markers present again (e.g. the 409 reload served a fresh
            # interstitial) - any pending clear confirmation is void.
            clear_since = None
            if state["rejected"]:
                if rejected_since is None:
                    rejected_since = now
                    logger.info("Careerjet captcha token rejected; allowing a retry window")
                elif now - rejected_since >= REJECTION_GRACE_SECONDS:
                    raise RuntimeError("Careerjet captcha token rejected by captcha.careerjet.net")
            else:
                # A retry cleared the rejection state - keep waiting it out.
                rejected_since = None
            if (
                state["turnstilePresent"]
                and not state["turnstileSolved"]
                and not state["turnstileFailed"]
                and now >= grace_end
                and now - last_click_ts >= CLICK_COOLDOWN_SECONDS
            ):
                logger.debug("Careerjet: attempting Turnstile checkbox click")
                try:
                    if click_turnstile(driver, ready_timeout=3):
                        time.sleep(2)
                except Exception:  # noqa: BLE001
                    logger.debug("Careerjet: turnstile click attempt failed")
                last_click_ts = now
            time.sleep(POLL_SECONDS)

    def get_debug_info(self, driver: BrowserContext, stealth_mode: str | None = None) -> dict[str, Any] | None:
        info = collect_failure_evidence(driver, stealth_mode=stealth_mode)
        state = self._probe(driver)
        info["challengePresent"] = state is not None and self._has_markers(state)
        if state is not None:
            info["careerjetChallenge"] = state
        return info

    @staticmethod
    def _has_markers(state: dict[str, Any]) -> bool:
        return any(state.get(key) for key in ("apiScript", "hiddenFrame", "callbackHook"))

    def _probe(self, driver: BrowserContext) -> dict[str, Any] | None:
        try:
            state = driver.execute_script(STATE_PROBE_SCRIPT)
        except Exception:  # noqa: BLE001
            logger.debug("Careerjet probe failed (navigation in progress?)")
            return None
        if not isinstance(state, dict):
            return None
        return state
