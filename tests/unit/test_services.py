from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from selenium.common import WebDriverException

from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.services.base import ChallengeService
from flaresolverr.services.brave import BraveService
from flaresolverr.services.careerjet import CareerjetService
from flaresolverr.services.cloudflare import CloudflareService
from flaresolverr.services.ddos_guard import DDoSGuardManualCaptchaError, DDoSGuardService, _wait_for_title_change
from flaresolverr.services.fcaptcha import FCaptchaService
from flaresolverr.services.manager import ServiceManager
from flaresolverr.backends.selenium_context import SeleniumElement
from flaresolverr.services.powblock import PowBlockService
from flaresolverr.services.privatecaptcha import PrivateCaptchaService


def _make_driver(title="Some Page", find_elements=None, **kwargs):
    """Create a MagicMock driver with common attrs pre-set."""
    driver = MagicMock()
    driver.title = title
    if find_elements is not None:
        driver.find_elements.return_value = find_elements
    for k, v in kwargs.items():
        setattr(driver, k, v)
    return driver


def _patch_page_source_error(driver):
    """Simulate navigation-in-progress error on page_source access."""
    type(driver).page_source = PropertyMock(side_effect=WebDriverException("aborted by navigation"))


class _BraveDriverMock:
    """Minimal mock driver with rotating page_source for Brave tests."""

    def __init__(self, page_sources):
        self._page_sources = list(page_sources)
        self._idx = 0
        self.current_url = "https://search.brave.com/captcha"
        self._find_elements = MagicMock(return_value=[])
        self._html_element = MagicMock()

    @property
    def page_source(self):
        val = self._page_sources[min(self._idx, len(self._page_sources) - 1)]
        self._idx += 1
        return val

    def find_element(self, by, value):
        return self._html_element

    def find_elements(self, by, value):
        return self._find_elements(by, value)


class _FakeService(ChallengeService):
    name = "fake"

    def detect(self, driver: BrowserContext) -> bool:
        return True

    def resolve(self, driver: BrowserContext) -> None:
        pass


class TestChallengeService:
    def test_service_has_name(self):
        svc = _FakeService()
        assert svc.name == "fake"


class TestServiceManager:
    def test_register_and_get_service(self):
        mgr = ServiceManager()
        svc = _FakeService()
        mgr.register(svc)
        assert mgr.get_service("fake") is svc
        assert mgr.get_service("missing") is None

    def test_detect_returns_none_when_no_services(self):
        mgr = ServiceManager()
        mock_driver = MagicMock()
        assert mgr.detect(mock_driver, ["fake"]) is None

    def test_detect_returns_first_matching_service(self):
        mgr = ServiceManager()

        class SvcA(ChallengeService):
            name = "a"

            def detect(self, driver):
                return False

            def resolve(self, driver):
                pass

        class SvcB(ChallengeService):
            name = "b"

            def detect(self, driver):
                return True

            def resolve(self, driver):
                pass

        mgr.register(SvcA())
        mgr.register(SvcB())
        mock_driver = MagicMock()
        assert mgr.detect(mock_driver, ["a", "b"]) == "b"

    def test_detect_skips_disabled_services(self):
        mgr = ServiceManager()
        svc = _FakeService()
        mgr.register(svc)
        mock_driver = MagicMock()
        assert mgr.detect(mock_driver, ["other"]) is None

    def test_detect_warns_on_unregistered_enabled_service(self, caplog):
        mgr = ServiceManager()
        mock_driver = MagicMock()
        with caplog.at_level("WARNING"):
            result = mgr.detect(mock_driver, ["missing"])
        assert result is None
        assert "not registered" in caplog.text

    def test_resolve_calls_service_resolve(self):
        mgr = ServiceManager()
        svc = _FakeService()
        mgr.register(svc)
        mock_driver = MagicMock()
        mgr.resolve(mock_driver, "fake")
        # No exception means resolve was called (FakeService.resolve is a no-op)

    def test_resolve_raises_on_missing_service(self):
        mgr = ServiceManager()
        mock_driver = MagicMock()
        with pytest.raises(Exception, match="not found"):
            mgr.resolve(mock_driver, "missing")


class TestCloudflareService:
    @pytest.fixture
    def svc(self):
        return CloudflareService()

    def test_name(self, svc):
        assert svc.name == "cloudflare"

    def test_detect_by_title(self, svc):
        driver = _make_driver(title="Just a moment...", find_elements=[])
        assert svc.detect(driver) is True

    def test_detect_by_selector(self, svc):
        driver = _make_driver(find_elements=[MagicMock()])
        assert svc.detect(driver) is True

    def test_detect_no_challenge(self, svc):
        driver = _make_driver(find_elements=[])
        assert svc.detect(driver) is False

    def test_detect_clean_page_uses_single_batched_query(self, svc):
        driver = _make_driver(find_elements=[])
        svc.detect(driver)
        assert driver.find_elements.call_count == 1
        selector = driver.find_elements.call_args[0][1]
        assert "#cf-challenge-running" in selector
        assert "#turnstile-wrapper" in selector
        assert ", " in selector

    def test_detect_identifies_matching_selector_on_hit(self, svc, caplog):
        import logging as pylog

        def side_effect(by, value):
            # Batched list hits; individual lookup only matches one selector.
            if ", " in value:
                return [MagicMock()]
            return [MagicMock()] if value == "#turnstile-wrapper" else []

        driver = _make_driver()
        driver.find_elements.side_effect = side_effect
        with caplog.at_level(pylog.INFO):
            assert svc.detect(driver) is True
        assert "Selector found: #turnstile-wrapper" in caplog.text

    def test_detect_query_exception_returns_false(self, svc):
        driver = _make_driver()
        driver.find_elements.side_effect = WebDriverException("aborted by navigation")
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.cloudflare.time.sleep")
    @patch("flaresolverr.services.cloudflare._random_delay", return_value=0.01)
    def test_resolve_clicks_verify_and_waits(self, mock_delay, mock_sleep, svc):
        driver = MagicMock()
        driver.title = "Just a moment..."
        driver.page_source = ""
        driver.find_elements.return_value = []

        # Make wait_for_title_not return False once, then True
        call_count = [0]

        def side_effect(title, timeout):
            call_count[0] += 1
            return not call_count[0] <= 2

        driver.wait_for_title_not.side_effect = side_effect
        driver.wait_for_absence.return_value = True

        svc.resolve(driver)
        assert driver.wait_for_title_not.call_count >= 2

    def _single_timeout_resolve(self, svc, monkeypatch, grace: str):
        """Run resolve() with exactly one wait timeout cycle, then success."""
        driver = MagicMock()
        driver.title = "Just a moment..."
        driver.page_source = ""
        driver.find_elements.return_value = []

        calls = [0]

        def title_side_effect(title, timeout):
            calls[0] += 1
            return calls[0] != 1

        driver.wait_for_title_not.side_effect = title_side_effect
        driver.wait_for_absence.return_value = True

        monkeypatch.setenv("CHALLENGE_PROBE_GRACE", grace)
        probe = MagicMock(return_value=False)
        monkeypatch.setattr(svc, "_should_attempt_verify_click", probe)
        svc.resolve(driver)
        return probe

    def test_resolve_skips_probe_during_grace_period(self, svc, monkeypatch):
        """The challenge-state probe forces layout + a full DOM walk, which
        stalls Turnstile auto-verification — it must not run during grace."""
        probe = self._single_timeout_resolve(svc, monkeypatch, "9999")
        probe.assert_not_called()

    def test_resolve_probes_after_grace_period(self, svc, monkeypatch):
        """Once the grace window elapses, probing resumes so interactive
        challenges can still be detected and clicked."""
        probe = self._single_timeout_resolve(svc, monkeypatch, "0")
        probe.assert_called_once()

    @staticmethod
    def _probe_driver(state):
        """Driver mock whose execute_script returns a canned challenge probe."""
        driver = MagicMock()

        def execute_script(script, *args):
            return state

        driver.execute_script = execute_script
        return driver

    def test_click_suppressed_by_hidden_success_template(self, svc):
        """Hidden 'Verification successful' template text must not suppress clicks
        when a real interactive control is rendered."""
        driver = self._probe_driver(
            {
                "verifyButton": False,
                "challengeIframe": True,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": False,
                "successTextVisible": False,
                "iframeSrcs": ["https://challenges.cloudflare.com/x"],
            }
        )
        assert svc._should_attempt_verify_click(driver) is True

    def test_click_suppressed_on_visible_success(self, svc):
        """A *visible* success state means the challenge passed — never click."""
        driver = self._probe_driver(
            {
                "verifyButton": True,
                "challengeIframe": True,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": False,
                "successTextVisible": True,
                "iframeSrcs": [],
            }
        )
        assert svc._should_attempt_verify_click(driver) is False

    def test_click_on_verify_button(self, svc):
        driver = self._probe_driver(
            {
                "verifyButton": True,
                "challengeIframe": False,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": False,
                "successTextVisible": False,
                "iframeSrcs": [],
            }
        )
        assert svc._should_attempt_verify_click(driver) is True

    def test_no_click_on_automatic_challenge(self, svc):
        """Visible 'Verifying...' text with no control = managed challenge; no blind clicks."""
        driver = self._probe_driver(
            {
                "verifyButton": False,
                "challengeIframe": False,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": True,
                "successTextVisible": False,
                "iframeSrcs": [],
            }
        )
        assert svc._should_attempt_verify_click(driver) is False

    def test_no_click_without_markers(self, svc):
        driver = self._probe_driver(
            {
                "verifyButton": False,
                "challengeIframe": False,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": False,
                "successTextVisible": False,
                "iframeSrcs": [],
                "hiddenFrameCount": 0,
            }
        )
        assert svc._should_attempt_verify_click(driver) is False

    def test_click_without_markers_when_keyboard_fallback_enabled(self, svc):
        """Engines that hide the widget from both DOM and window.frames
        (Camoufox on Firefox >=156) produce a bare probe — after auto-verify
        had an undisturbed cycle the resolver may still try TAB+SPACE."""
        driver = self._probe_driver(
            {
                "verifyButton": False,
                "challengeIframe": False,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": False,
                "successTextVisible": False,
                "iframeSrcs": [],
                "hiddenFrameCount": 0,
            }
        )
        assert svc._should_attempt_verify_click(driver, allow_no_marker_click=True) is True

    def test_no_marker_fallback_never_clicks_during_verifying_or_success(self, svc):
        for extra in ("verifyingTextVisible", "successTextVisible"):
            driver = self._probe_driver(
                {
                    "verifyButton": False,
                    "challengeIframe": False,
                    "turnstileWrapperWithControl": False,
                    "verifyingTextVisible": False,
                    "successTextVisible": False,
                    "iframeSrcs": [],
                    "hiddenFrameCount": 0,
                    extra: True,
                }
            )
            assert svc._should_attempt_verify_click(driver, allow_no_marker_click=True) is False

    def test_click_on_shadow_hidden_frame(self, svc):
        """A frame in window.frames with no DOM iframe element is a widget in a
        closed shadow root — observed on Camoufox's managed challenge, where
        querySelectorAll('iframe') is empty but window.frames.length == 1."""
        driver = self._probe_driver(
            {
                "verifyButton": False,
                "challengeIframe": False,
                "turnstileWrapperWithControl": False,
                "verifyingTextVisible": False,
                "successTextVisible": False,
                "iframeSrcs": [],
                "hiddenFrameCount": 1,
            }
        )
        assert svc._should_attempt_verify_click(driver) is True

    def test_click_suppressed_on_probe_error(self, svc):
        driver = MagicMock()
        driver.execute_script.side_effect = RuntimeError("driver dead")
        assert svc._should_attempt_verify_click(driver) is False


class TestDDoSGuardService:
    @pytest.fixture
    def svc(self):
        return DDoSGuardService()

    def test_name(self, svc):
        assert svc.name == "ddos_guard"

    def test_detect_by_title(self, svc):
        driver = _make_driver(title="DDoS-Guard")
        assert svc.detect(driver) is True

    def test_detect_no_challenge(self, svc):
        driver = _make_driver()
        assert svc.detect(driver) is False

    def test_detect_by_challenge_script(self, svc):
        driver = _make_driver(title="Loading")
        driver.find_elements.side_effect = lambda _by, selector: [object()] if "ddos-guard/js-challenge" in selector else []
        assert svc.detect(driver) is True

    def test_detect_by_manual_captcha_script(self, svc):
        driver = _make_driver(title="Loading")
        driver.find_elements.side_effect = lambda _by, selector: [object()] if "ddg-captcha-page" in selector else []
        assert svc.detect(driver) is True

    def test_resolve_raises_on_manual_captcha(self, svc):
        driver = _make_driver(title="DDOS-GUARD")
        driver.find_elements.side_effect = lambda _by, selector: [object()] if "ddg-captcha-page" in selector else []
        with pytest.raises(DDoSGuardManualCaptchaError, match="manual captcha"):
            svc.resolve(driver)

    def test_has_selector_uses_single_batched_query(self, svc):
        driver = _make_driver(find_elements=[])
        assert svc._has_selector(driver, ["a", "b", "c"]) is False
        assert driver.find_elements.call_count == 1
        assert driver.find_elements.call_args[0][1] == "a, b, c"

    def test_title_wait_is_case_insensitive(self):
        assert _wait_for_title_change(_make_driver(title="DDOS-GUARD"), "DDoS-Guard", timeout=0.01) is False
        assert _wait_for_title_change(_make_driver(title="Solved"), "DDoS-Guard", timeout=0.01) is True

    def test_resolve_waits_for_redirect(self, svc):
        driver = MagicMock()
        type(driver).title = PropertyMock(side_effect=["DDoS-Guard", "Some Page"])
        driver.current_url = "https://example.com"
        driver.page_source = "<html><body>ok</body></html>"
        driver.find_elements.return_value = []

        svc.resolve(driver)
        assert driver.wait_for_staleness.call_count >= 1


class TestBraveService:
    @pytest.fixture
    def svc(self):
        return BraveService()

    def test_name(self, svc):
        assert svc.name == "brave"

    def test_detect_by_url_and_text(self, svc):
        driver = _make_driver(
            current_url="https://search.brave.com/captcha",
            page_source="Brave Search decided to schedule a captcha",
        )
        assert svc.detect(driver) is True

    def test_detect_no_brave_text(self, svc):
        driver = _make_driver(
            current_url="https://search.brave.com/",
            page_source='<script>"page":"/captcha"</script>',
        )
        assert svc.detect(driver) is False

    def test_detect_no_challenge(self, svc):
        driver = _make_driver(
            current_url="https://example.com",
            page_source="<html><body>ok</body></html>",
        )
        assert svc.detect(driver) is False

    def test_detect_navigation_error_returns_false(self, svc):
        driver = MagicMock()
        driver.current_url = "https://search.brave.com/captcha"
        _patch_page_source_error(driver)
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.brave.BraveService._find_clickable_verify_button")
    @patch("flaresolverr.services.brave.time.sleep")
    def test_resolve_clicks_and_waits(self, mock_sleep, mock_find, svc):
        driver = _BraveDriverMock(
            [
                "Brave Search decided to schedule a captcha",
                "Brave Search decided to schedule a captcha",
                "",
            ]
        )

        mock_button = MagicMock()
        mock_find.return_value = mock_button

        svc.resolve(driver)
        mock_button.click.assert_called()

    @patch("flaresolverr.services.brave.BraveService._find_clickable_verify_button")
    @patch("flaresolverr.services.brave.time.sleep")
    def test_resolve_clicks_visible_button(self, mock_sleep, mock_find, svc):
        driver = _BraveDriverMock(
            [
                "Brave Search decided to schedule a captcha",
                "",
            ]
        )

        mock_button = MagicMock()
        mock_button.is_displayed.return_value = True
        mock_button.get_attribute.return_value = None
        mock_find.return_value = mock_button

        svc.resolve(driver)
        mock_button.click.assert_called_once()

    def test_resolve_navigation_error_breaks_loop(self, svc):
        driver = MagicMock()
        driver.current_url = "https://search.brave.com/captcha"
        _patch_page_source_error(driver)
        # Should break the loop instead of propagating the exception
        svc.resolve(driver)

    def test_page_has_captcha_navigation_error_returns_false(self, svc):
        driver = MagicMock()
        _patch_page_source_error(driver)
        assert svc._page_has_captcha(driver) is False


class TestPowBlockService:
    @pytest.fixture
    def svc(self):
        return PowBlockService()

    @staticmethod
    def _challenge(difficulty=4, algo=256):
        return {"token": "QUJD" * 20, "difficulty": difficulty, "algo": algo}

    @staticmethod
    def _probe_driver(probe_values):
        """Driver mock whose execute_script returns queued challenge probes."""
        driver = MagicMock()
        driver.execute_script.side_effect = list(probe_values)
        return driver

    def test_name(self, svc):
        assert svc.name == "powblock"

    def test_detect_with_challenge_markup(self, svc):
        driver = self._probe_driver([self._challenge()])
        assert svc.detect(driver) is True

    def test_detect_no_challenge(self, svc):
        driver = self._probe_driver([None])
        assert svc.detect(driver) is False

    def test_detect_bad_token_rejected(self, svc):
        driver = self._probe_driver([{"token": "not base64 !!!", "difficulty": 20, "algo": 256}])
        assert svc.detect(driver) is False

    def test_detect_probe_error_returns_false(self, svc):
        driver = MagicMock()
        driver.execute_script.side_effect = WebDriverException("aborted by navigation")
        assert svc.detect(driver) is False

    def test_mine_finds_valid_nonce(self, svc):
        challenge = self._challenge(difficulty=12)
        driver = MagicMock()
        nonce = svc._mine(driver, challenge["token"], challenge["difficulty"], challenge["algo"])
        assert nonce is not None
        digest = __import__("hashlib").sha256((challenge["token"] + str(nonce)).encode("ascii")).digest()
        bits = 0
        for b in digest:
            if b == 0:
                bits += 8
            else:
                bits += 8 - b.bit_length()
                break
        assert bits >= 12

    def test_mine_aborts_when_challenge_gone(self, svc, monkeypatch):
        # Difficulty 31 needs ~2G hashes; the disappearance poll must abort.
        monkeypatch.setattr("flaresolverr.services.powblock.MINE_POLL_HASHES", 1000)
        monkeypatch.setattr(svc, "_read_challenge", lambda d: None)
        driver = MagicMock()
        assert svc._mine(driver, "token", 31, 256) is None

    def test_mine_aborts_on_deadline(self, svc, monkeypatch):
        monkeypatch.setattr("flaresolverr.services.powblock.MINE_POLL_HASHES", 1000)
        monkeypatch.setattr("flaresolverr.services.powblock.MINE_TIMEOUT_SECONDS", 0)
        driver = MagicMock()
        with pytest.raises(TimeoutError, match="mining exceeded"):
            svc._mine(driver, "token", 31, 512)

    def test_resolve_mines_and_submits(self, svc):
        challenge = self._challenge(difficulty=8)
        driver = self._probe_driver([challenge, None])
        driver.current_url = "https://mangadex.org/edge/challenge?src=QUJD"
        svc.resolve(driver)
        submitted = driver.get.call_args[0][0]
        assert "src=QUJD" in submitted
        assert "powblock=" in submitted
        assert f"pbchal={challenge['token']}" in submitted

    def test_resolve_returns_when_already_gone(self, svc):
        driver = self._probe_driver([None])
        svc.resolve(driver)
        driver.get.assert_not_called()

    def test_resolve_raises_after_max_attempts(self, svc, monkeypatch):
        monkeypatch.setattr(svc, "_mine", lambda d, t, diff, a: 0)
        driver = self._probe_driver([self._challenge()] * 20)
        driver.current_url = "https://example.org/challenge"
        with pytest.raises(RuntimeError, match="still present"):
            svc.resolve(driver)

    def test_resolve_raises_on_extreme_difficulty(self, svc):
        driver = self._probe_driver([self._challenge(difficulty=40)])
        with pytest.raises(RuntimeError, match="exceeds supported maximum"):
            svc.resolve(driver)

    def test_resolve_aborted_submission_navigation_is_not_an_error(self, svc, monkeypatch):
        # On real-browser backends the challenge page's own JS can solve and
        # navigate at the same time our verify goto fires; the abort means a
        # concurrent navigation won, so the next probe decides.
        monkeypatch.setattr(svc, "_mine", lambda d, t, diff, a: 7)
        monkeypatch.setattr("flaresolverr.services.powblock.wait_for_page_stable", lambda *a, **k: None)
        driver = self._probe_driver([self._challenge(), None])
        driver.current_url = "https://edge.example/challenge?src=QUJD"
        driver.get.side_effect = Exception("Page.goto: NS_BINDING_ABORTED; maybe frame was detached?")
        svc.resolve(driver)
        assert driver.get.call_count == 1

    def test_resolve_retries_after_aborted_submission(self, svc, monkeypatch):
        monkeypatch.setattr(svc, "_mine", lambda d, t, diff, a: 7)
        monkeypatch.setattr("flaresolverr.services.powblock.wait_for_page_stable", lambda *a, **k: None)
        driver = self._probe_driver([self._challenge(), self._challenge(), None])
        driver.current_url = "https://edge.example/challenge?src=QUJD"
        driver.get.side_effect = [
            Exception("Page.goto: net::ERR_ABORTED; maybe frame was detached?"),
            None,
        ]
        svc.resolve(driver)
        assert driver.get.call_count == 2

    def test_resolve_non_abort_get_error_propagates(self, svc, monkeypatch):
        monkeypatch.setattr(svc, "_mine", lambda d, t, diff, a: 7)
        driver = self._probe_driver([self._challenge()])
        driver.current_url = "https://edge.example/challenge?src=QUJD"
        driver.get.side_effect = Exception("Page.goto: net::ERR_CONNECTION_REFUSED")
        with pytest.raises(Exception, match="ERR_CONNECTION_REFUSED"):
            svc.resolve(driver)

    def test_build_verify_url_strips_old_params(self, svc):
        url = svc._build_verify_url(
            "https://edge.example/challenge?src=QUJD&powblock=1&pbchal=old#frag",
            42,
            "tok/en+1=",
        )
        assert url == "https://edge.example/challenge?src=QUJD&powblock=42&pbchal=tok/en+1=#frag"

    def test_build_verify_url_encodes_other_params_but_not_token(self, svc):
        url = svc._build_verify_url("https://edge.example/ch?a b=c/d", 7, "T+/=")
        assert "a+b=c%2Fd" in url
        assert url.endswith("powblock=7&pbchal=T+/=")


class TestFCaptchaService:
    @pytest.fixture
    def svc(self):
        return FCaptchaService()

    @staticmethod
    def _driver(states):
        """Driver mock whose execute_script returns queued probe states."""
        driver = MagicMock()
        queue = list(states)

        def execute_script(script, *_args):
            if "scrollIntoView" in script:
                return None
            return queue.pop(0) if queue else {}

        driver.execute_script.side_effect = execute_script
        return driver

    @staticmethod
    def _checkbox(displayed=True, checked="false"):
        el = MagicMock()
        el.is_displayed.return_value = displayed
        el.get_attribute.return_value = checked
        return el

    def test_name(self, svc):
        assert svc.name == "fcaptcha"

    def test_detect_true(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = True
        assert svc.detect(driver) is True

    def test_detect_false(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = False
        assert svc.detect(driver) is False

    @staticmethod
    def _probe_driver(detect_states, present=True, keep_waiting=True):
        """Driver mock answering the fcaptcha probe scripts by identity."""
        from flaresolverr.services import fcaptcha as fcaptcha_mod

        driver = MagicMock()
        detect_queue = list(detect_states)

        def execute_script(script, *_args):
            if script == fcaptcha_mod.DETECT_SCRIPT:
                return detect_queue.pop(0) if detect_queue else False
            if script == fcaptcha_mod.PRESENT_SCRIPT:
                return present
            if script == fcaptcha_mod.KEEP_WAITING_SCRIPT:
                return keep_waiting
            return False

        driver.execute_script.side_effect = execute_script
        return driver

    @patch("flaresolverr.services.fcaptcha.time.sleep")
    def test_detect_waits_for_async_widget_render(self, mock_sleep, svc):
        # The widget is rendered by JS after the page loads - the first probe
        # must not permanently miss it while FCaptcha is present.
        driver = self._probe_driver([False, False, True], present=True, keep_waiting=True)
        assert svc.detect(driver) is True

    @patch("flaresolverr.services.fcaptcha.RENDER_GRACE_SECONDS", 0.01)
    @patch("flaresolverr.services.fcaptcha.time.sleep")
    def test_detect_times_out_grace_when_widget_never_renders(self, mock_sleep, svc):
        # Checkbox-capable evidence keeps the grace alive, but the widget
        # never renders - the grace expires and detect reports no challenge.
        driver = self._probe_driver([False], present=True, keep_waiting=True)
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.fcaptcha.time.sleep")
    def test_detect_bails_early_on_invisible_only_widgets(self, mock_sleep, svc):
        # Invisible-only deployments never render a checkbox: detect must not
        # burn the full render grace once the evidence probe says so.
        driver = self._probe_driver([False], present=True, keep_waiting=False)
        assert svc.detect(driver) is False
        # DETECT + PRESENT + one grace iteration (DETECT + KEEP_WAITING)
        assert driver.execute_script.call_count == 4
        mock_sleep.assert_not_called()

    def test_detect_swallows_navigation_errors(self, svc):
        driver = _make_driver()
        driver.execute_script.side_effect = WebDriverException("aborted by navigation")
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.fcaptcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_clicks_and_stashes_token(self, mock_click, mock_sleep, svc):
        driver = self._driver(
            [
                {"loading": True, "checked": False, "failed": False},
                {"token": "tok-abc", "checked": True, "failed": False, "loading": False},
            ]
        )
        checkbox = self._checkbox()
        driver.find_elements.return_value = [checkbox]

        svc.resolve(driver)

        mock_click.assert_called_once_with(driver, checkbox)
        assert driver._flaresolverr_fcaptcha_token == "tok-abc"

    @patch("flaresolverr.services.fcaptcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_retries_once_on_failed_state_then_raises(self, mock_click, mock_sleep, svc):
        driver = self._driver([{"failed": True, "checked": False, "loading": False}] * 4)
        driver.find_elements.return_value = [self._checkbox()]

        with pytest.raises(RuntimeError, match="did not produce a token"):
            svc.resolve(driver)

        assert mock_click.call_count == 2

    @patch("flaresolverr.services.fcaptcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_raises_when_no_checkbox_and_no_token(self, mock_click, mock_sleep, svc):
        driver = self._driver([{}])
        driver.find_elements.return_value = []

        with pytest.raises(RuntimeError, match="not found"):
            svc.resolve(driver)
        mock_click.assert_not_called()

    @patch("flaresolverr.services.fcaptcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_returns_early_when_widget_already_solved(self, mock_click, mock_sleep, svc):
        # Checkbox detached but token present (e.g. solved between detect and resolve).
        driver = self._driver([{"token": "tok-old", "checked": True}])
        driver.find_elements.return_value = []

        svc.resolve(driver)

        mock_click.assert_not_called()
        assert driver._flaresolverr_fcaptcha_token == "tok-old"

    def test_find_checkbox_skips_hidden_and_checked(self, svc):
        driver = _make_driver()
        hidden = self._checkbox(displayed=False)
        checked = self._checkbox(displayed=True, checked="true")
        visible = self._checkbox(displayed=True, checked="false")
        driver.find_elements.return_value = [hidden, checked, visible]

        assert svc._find_checkbox(driver) is visible

    def test_get_debug_info_masks_token(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = {"token": "secret-token", "checked": True}
        info = svc.get_debug_info(driver)
        assert info["token"] is True
        assert info["checked"] is True
        assert "secret-token" not in str(info)


class _VirtualTime:
    """Deterministic clock replacing the time module in timing-sensitive tests.

    time() reads the virtual clock; sleep() advances it by exactly the
    requested duration. Deadline-driven loops then execute the same number
    of iterations on every machine. The real-time budgets these tests use
    (fractions of a second) otherwise flake when a loaded CI runner stalls
    the polling thread past a deadline mid-iteration.
    """

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class TestPrivateCaptchaService:
    @pytest.fixture(autouse=True)
    def _virtual_clock(self, monkeypatch):
        monkeypatch.setattr("flaresolverr.services.privatecaptcha.time", _VirtualTime())

    @pytest.fixture
    def svc(self):
        return PrivateCaptchaService()

    @staticmethod
    def _driver(states):
        """Driver mock whose execute_script returns queued probe states."""
        driver = MagicMock()
        queue = list(states)

        def execute_script(script, *_args):
            if "scrollIntoView" in script:
                return None
            if "execute" in script:
                return True
            return queue.pop(0) if queue else {}

        driver.execute_script.side_effect = execute_script
        return driver

    @staticmethod
    def _host_with_checkbox(displayed=True):
        """private-captcha host whose shadow root yields a checkbox element."""
        checkbox = MagicMock()
        checkbox.is_displayed.return_value = displayed
        shadow = MagicMock()
        shadow.find_element.return_value = checkbox
        host = MagicMock()
        host._element.shadow_root = shadow
        return host, checkbox

    def test_name(self, svc):
        assert svc.name == "privatecaptcha"

    def test_detect_true(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = True
        assert svc.detect(driver) is True

    def test_detect_false(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = False
        assert svc.detect(driver) is False

    def test_detect_swallows_navigation_errors(self, svc):
        driver = _make_driver()
        driver.execute_script.side_effect = WebDriverException("aborted by navigation")
        assert svc.detect(driver) is False

    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_clicks_shadow_checkbox_and_stashes_token(self, mock_click, svc):
        driver = self._driver([{"token": "tok-pc", "widgetState": "verified"}])
        host, checkbox = self._host_with_checkbox()
        driver.find_elements.return_value = [host]

        svc.resolve(driver)

        clicked = mock_click.call_args[0][1]
        assert isinstance(clicked, SeleniumElement)
        assert clicked._element is checkbox
        assert driver._flaresolverr_privatecaptcha_token == "tok-pc"

    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_uses_execute_when_no_shadow_checkbox(self, mock_click, svc):
        driver = self._driver([{"token": "tok-exec", "widgetState": "verified"}])
        driver.find_elements.return_value = []

        svc.resolve(driver)

        mock_click.assert_not_called()
        assert driver._flaresolverr_privatecaptcha_token == "tok-exec"

    @patch("flaresolverr.services.privatecaptcha.CLICK_TIMEOUT_SECONDS", 0.3)
    @patch("flaresolverr.services.privatecaptcha.SOLVE_TIMEOUT_SECONDS", 1.0)
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_falls_back_to_execute_after_dead_click(self, mock_click, svc):
        # The click produces no token; only once execute() fires does the
        # widget verify - the fallback must deliver it within the total budget.
        driver = MagicMock()
        executed = {"fired": False}

        def execute_script(script, *_args):
            if "scrollIntoView" in script:
                return None
            if "execute" in script:
                executed["fired"] = True
                return True
            if executed["fired"]:
                return {"token": "tok-retry", "widgetState": "verified"}
            return {"widgetState": "inprogress"}

        driver.execute_script.side_effect = execute_script
        host, _checkbox = self._host_with_checkbox()
        driver.find_elements.return_value = [host]

        svc.resolve(driver)

        mock_click.assert_called_once()
        assert driver._flaresolverr_privatecaptcha_token == "tok-retry"

    @patch("flaresolverr.services.privatecaptcha.CLICK_TIMEOUT_SECONDS", 0.2)
    @patch("flaresolverr.services.privatecaptcha.SOLVE_TIMEOUT_SECONDS", 0.5)
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_raises_after_timeout_without_token(self, mock_click, svc):
        driver = self._driver([{}])
        driver.find_elements.return_value = []

        with pytest.raises(RuntimeError, match="did not produce a solution"):
            svc.resolve(driver)

    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_bails_out_of_wait_on_widget_error(self, mock_click, svc):
        # A terminal widget error must end the click-phase wait immediately so
        # the execute() retry fires instead of burning the whole budget.
        driver = MagicMock()
        states = []

        def execute_script(script, *_args):
            if "scrollIntoView" in script:
                return None
            if "execute" in script:
                return True
            return {"widgetState": "error", "error": 2}

        driver.execute_script.side_effect = execute_script
        host, _checkbox = self._host_with_checkbox()
        driver.find_elements.return_value = [host]

        with pytest.raises(RuntimeError, match="did not produce a solution"):
            svc.resolve(driver)
        # Two execute() attempts maximum (initial fallback-free path plus the
        # retry), and crucially the waits exited fast rather than polling on.
        mock_click.assert_called_once()

    def test_find_shadow_checkbox_skips_hidden(self, svc):
        driver = _make_driver()
        host, _checkbox = self._host_with_checkbox(displayed=False)
        driver.find_elements.return_value = [host]
        assert svc._find_shadow_checkbox(driver) is None

    def test_find_shadow_checkbox_none_without_shadow_support(self, svc):
        driver = _make_driver()
        host = MagicMock(spec=[])  # no _element attribute at all
        driver.find_elements.return_value = [host]
        assert svc._find_shadow_checkbox(driver) is None

    def test_get_debug_info_masks_token(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = {"token": "secret-token", "widgetState": "verified"}
        info = svc.get_debug_info(driver)
        assert info["token"] is True
        assert info["service"] == "privatecaptcha"
        assert "secret-token" not in str(info)


class TestMultiCaptchaResolution:
    """_evil_logic must solve every detected challenge, not just the first."""

    @staticmethod
    def _run_evil_logic(monkeypatch, detect_sequence):
        import flaresolverr.flaresolverr_service as service
        from flaresolverr.dtos import V1RequestBase

        driver = _make_driver()
        driver.current_url = "https://x.com"

        monkeypatch.setattr(service, "_navigate_request", lambda *a: None)
        monkeypatch.setattr(service, "_set_request_cookies", lambda *a: None)
        monkeypatch.setattr(service, "_raise_if_navigation_error", lambda *a: None)
        monkeypatch.setattr(service, "_raise_if_access_denied", lambda *a: None)
        monkeypatch.setattr(service, "_build_challenge_result", lambda *a: MagicMock())
        monkeypatch.setattr(service, "_apply_js_injection", lambda *a: [])
        monkeypatch.setattr(service, "_configure_blocked_media", lambda *a: None)
        monkeypatch.setattr(service, "_set_custom_headers", lambda *a: None)
        monkeypatch.setattr(service.utils, "wait_for_page_stable", lambda *a, **k: None)
        monkeypatch.setattr(service.utils, "get_performance_log", lambda *a: [])

        resolved = []
        queue = list(detect_sequence)

        def fake_detect(drv, enabled):
            return queue.pop(0) if queue else None

        monkeypatch.setattr(service.SERVICE_MANAGER, "detect", fake_detect)
        monkeypatch.setattr(
            service.SERVICE_MANAGER,
            "resolve",
            lambda drv, name: resolved.append(name),
        )

        req = V1RequestBase({"cmd": "request.get", "url": "https://x.com"})
        res = service._evil_logic(req, driver, "GET", ["cloudflare", "fcaptcha", "privatecaptcha"])
        return res, resolved

    def test_multiple_captchas_are_solved_in_sequence(self, monkeypatch):
        # Interstitial first, then an embedded widget on the final page: both
        # must be resolved.
        res, resolved = self._run_evil_logic(monkeypatch, ["cloudflare", "fcaptcha", None])
        assert resolved == ["cloudflare", "fcaptcha"]
        assert res.message == "Challenge solved!"

    def test_repeated_detection_does_not_resolve_twice(self, monkeypatch):
        # A service that re-detects without ever clearing must terminate the
        # loop instead of re-resolving until the request timeout.
        res, resolved = self._run_evil_logic(monkeypatch, ["fcaptcha", "fcaptcha"])
        assert resolved == ["fcaptcha"]

    def test_no_detection_keeps_not_detected_message(self, monkeypatch):
        res, resolved = self._run_evil_logic(monkeypatch, [None])
        assert resolved == []
        assert res.message == "Challenge not detected!"


class TestAltchaService:
    @pytest.fixture
    def svc(self):
        from flaresolverr.services.altcha import AltchaService

        return AltchaService()

    @staticmethod
    def _driver(states):
        """Driver mock whose execute_script returns queued probe states."""
        driver = MagicMock()
        queue = list(states)

        def execute_script(script, *_args):
            if "scrollIntoView" in script:
                return None
            if "verify" in script:
                return True
            return queue.pop(0) if queue else {}

        driver.execute_script.side_effect = execute_script
        return driver

    @staticmethod
    def _checkbox(displayed=True):
        checkbox = MagicMock()
        checkbox.is_displayed.return_value = displayed
        return checkbox

    def test_name(self, svc):
        assert svc.name == "altcha"

    def test_detect_true(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = True
        assert svc.detect(driver) is True

    def test_detect_false(self, svc):
        driver = _make_driver()
        driver.execute_script.return_value = False
        assert svc.detect(driver) is False

    def test_detect_swallows_navigation_errors(self, svc):
        driver = _make_driver()
        driver.execute_script.side_effect = WebDriverException("aborted by navigation")
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.altcha.time.sleep")
    def test_detect_waits_for_widget_upgrade(self, mock_sleep, svc):
        # The element is in the server HTML immediately but upgrades async:
        # detect must grace-wait for the .altcha root rather than missing it.
        from flaresolverr.services import altcha as altcha_mod

        driver = MagicMock()
        detect_queue = [False, False, True]

        def execute_script(script, *_args):
            if script == altcha_mod.DETECT_SCRIPT:
                return detect_queue.pop(0) if detect_queue else False
            if script == altcha_mod.PRESENT_SCRIPT:
                return True
            return False

        driver.execute_script.side_effect = execute_script
        assert svc.detect(driver) is True

    @patch("flaresolverr.services.altcha.UPGRADE_GRACE_SECONDS", 0.01)
    @patch("flaresolverr.services.altcha.time.sleep")
    def test_detect_bails_when_upgraded_and_nothing_to_solve(self, mock_sleep, svc):
        # Once the .altcha root exists but detect stays false (already solved
        # or terminal state), the grace must end immediately.
        from flaresolverr.services import altcha as altcha_mod

        driver = MagicMock()

        def execute_script(script, *_args):
            if script == altcha_mod.DETECT_SCRIPT:
                return False
            if script == altcha_mod.PRESENT_SCRIPT:
                return True
            return True  # upgraded probe: .altcha root exists

        driver.execute_script.side_effect = execute_script
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.altcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_clicks_checkbox_and_stashes_payload(self, mock_click, mock_sleep, svc):
        driver = self._driver([{"payload": "pay-altcha", "widgetState": "verified"}])
        driver.find_elements.return_value = [self._checkbox()]

        svc.resolve(driver)

        mock_click.assert_called_once()
        assert driver._flaresolverr_altcha_payload == "pay-altcha"

    @patch("flaresolverr.services.altcha.CLICK_TIMEOUT_SECONDS", 0.2)
    @patch("flaresolverr.services.altcha.SOLVE_TIMEOUT_SECONDS", 0.5)
    @patch("flaresolverr.services.altcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_falls_back_to_verify_when_click_yields_nothing(self, mock_click, mock_sleep, svc):
        # First wait expires without payload; the verify() retry then solves.
        driver = self._driver([{}, {}, {"payload": "pay-retry", "widgetState": "verified"}])
        driver.find_elements.return_value = [self._checkbox()]

        svc.resolve(driver)

        mock_click.assert_called_once()
        assert driver._flaresolverr_altcha_payload == "pay-retry"

    @patch("flaresolverr.services.altcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_uses_verify_when_no_checkbox_clickable(self, mock_click, mock_sleep, svc):
        driver = self._driver([{"payload": "pay-hidden", "widgetState": "verified"}])
        driver.find_elements.return_value = []

        svc.resolve(driver)

        mock_click.assert_not_called()
        assert driver._flaresolverr_altcha_payload == "pay-hidden"

    @patch("flaresolverr.services.altcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_bails_out_of_wait_on_widget_error(self, mock_click, mock_sleep, svc):
        driver = self._driver([{"widgetState": "error"}] * 30)
        driver.find_elements.return_value = [self._checkbox()]

        with pytest.raises(RuntimeError, match="did not produce a solution"):
            svc.resolve(driver)

    @patch("flaresolverr.services.altcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_bails_out_of_wait_on_widget_expired(self, mock_click, mock_sleep, svc):
        driver = self._driver([{"widgetState": "expired"}] * 30)
        driver.find_elements.return_value = [self._checkbox()]

        with pytest.raises(RuntimeError, match="did not produce a solution"):
            svc.resolve(driver)

    @patch("flaresolverr.services.altcha.CLICK_TIMEOUT_SECONDS", 0.2)
    @patch("flaresolverr.services.altcha.SOLVE_TIMEOUT_SECONDS", 0.5)
    @patch("flaresolverr.services.altcha.time.sleep")
    @patch("flaresolverr.utils._human_like_click")
    def test_resolve_raises_after_timeout_without_payload(self, mock_click, mock_sleep, svc):
        driver = self._driver([{}])
        driver.find_elements.return_value = []

        with pytest.raises(RuntimeError, match="did not produce a solution"):
            svc.resolve(driver)

    def test_checkbox_skips_hidden_elements(self, svc):
        # Hidden light-DOM checkboxes are skipped; the shadow fallback finds
        # no altcha-widget hosts, so the search comes up empty.
        driver = _make_driver()

        def find_elements(_by, selector):
            if selector == "altcha-widget input[type='checkbox']":
                return [self._checkbox(displayed=False)]
            return []

        driver.find_elements.side_effect = find_elements
        assert svc._find_checkbox(driver) is None

    def test_debug_info_masks_payload(self, svc):
        driver = self._driver([{"payload": "secret", "widgetState": "verified"}])
        info = svc.get_debug_info(driver)
        assert info["payload"] is True
        assert info["service"] == "altcha"


class TestCareerjetService:
    @pytest.fixture
    def svc(self):
        return CareerjetService()

    @staticmethod
    def _state(
        apiScript=True,
        hiddenFrame=False,
        callbackHook=True,
        turnstilePresent=False,
        turnstileSolved=False,
        turnstileFailed=False,
        rejected=False,
    ):
        return {
            "apiScript": apiScript,
            "hiddenFrame": hiddenFrame,
            "callbackHook": callbackHook,
            "turnstilePresent": turnstilePresent,
            "turnstileSolved": turnstileSolved,
            "turnstileFailed": turnstileFailed,
            "rejected": rejected,
        }

    @pytest.fixture(autouse=True)
    def _instant_clear_confirm(self, monkeypatch):
        """Skip the 1.5s clear-confirmation window in tests that don't target it."""
        monkeypatch.setattr("flaresolverr.services.careerjet.CLEAR_CONFIRM_SECONDS", 0)

    @staticmethod
    def _probe_driver(probe_values):
        """Driver mock whose execute_script returns queued probe states,
        repeating the final state indefinitely. Exception values are raised."""
        driver = MagicMock()
        queue = list(probe_values)

        def next_state(script, *args):
            value = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(value, BaseException):
                raise value
            return value

        driver.execute_script.side_effect = next_state
        return driver

    def test_name(self, svc):
        assert svc.name == "careerjet"

    def test_detect_by_api_script(self, svc):
        driver = self._probe_driver([self._state()])
        assert svc.detect(driver) is True

    def test_detect_by_hidden_frame(self, svc):
        driver = self._probe_driver([self._state(apiScript=False, callbackHook=False, hiddenFrame=True)])
        assert svc.detect(driver) is True

    def test_detect_by_callback_hook(self, svc):
        driver = self._probe_driver([self._state(apiScript=False)])
        assert svc.detect(driver) is True

    def test_detect_no_challenge(self, svc):
        driver = self._probe_driver([self._state(apiScript=False, callbackHook=False)])
        assert svc.detect(driver) is False

    def test_detect_probe_error_returns_false(self, svc):
        driver = MagicMock()
        driver.execute_script.side_effect = WebDriverException("aborted by navigation")
        assert svc.detect(driver) is False

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_returns_when_markers_gone(self, mock_sleep, svc):
        """The post-verification reload lands on a page without markers."""
        driver = self._probe_driver([self._state(), self._state(apiScript=False, callbackHook=False)])
        svc.resolve(driver)

    @patch("flaresolverr.services.careerjet.click_turnstile", return_value=True)
    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_clicks_unsolved_turnstile(self, mock_sleep, mock_click, svc, monkeypatch):
        """The gated variant needs the Turnstile checkbox clicked before the
        hidden captcha chain can start (after the auto-verify grace window)."""
        monkeypatch.setenv("CHALLENGE_PROBE_GRACE", "0")
        driver = self._probe_driver(
            [
                self._state(turnstilePresent=True),
                self._state(apiScript=False, callbackHook=False),
            ]
        )
        svc.resolve(driver)
        mock_click.assert_called_once()

    @patch("flaresolverr.services.careerjet.click_turnstile", return_value=True)
    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_skips_click_during_grace(self, mock_sleep, mock_click, svc, monkeypatch):
        """Turnstile auto-verification must get an undisturbed window first."""
        monkeypatch.setenv("CHALLENGE_PROBE_GRACE", "9999")
        driver = self._probe_driver(
            [
                self._state(turnstilePresent=True),
                self._state(apiScript=False, callbackHook=False),
            ]
        )
        svc.resolve(driver)
        mock_click.assert_not_called()

    @patch("flaresolverr.services.careerjet.click_turnstile", return_value=True)
    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_does_not_click_solved_or_failed_turnstile(self, mock_sleep, mock_click, svc, monkeypatch):
        monkeypatch.setenv("CHALLENGE_PROBE_GRACE", "0")
        driver = self._probe_driver(
            [
                self._state(turnstilePresent=True, turnstileSolved=True),
                self._state(turnstilePresent=True, turnstileFailed=True),
                self._state(apiScript=False, callbackHook=False),
            ]
        )
        svc.resolve(driver)
        mock_click.assert_not_called()

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_survives_probe_error(self, mock_sleep, svc):
        """execute_script failing mid-reload is treated as a transition."""
        driver = self._probe_driver(
            [
                WebDriverException("no such execution context"),
                self._state(apiScript=False, callbackHook=False),
            ]
        )
        svc.resolve(driver)

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_raises_on_persistent_rejection(self, mock_sleep, svc, monkeypatch):
        """A populated #birp that outlives the retry window is a denied token,
        not a slow solve - raise instead of returning the interstitial."""
        monkeypatch.setattr("flaresolverr.services.careerjet.REJECTION_GRACE_SECONDS", -1)
        driver = self._probe_driver(
            [
                self._state(rejected=True),
                self._state(rejected=True),
            ]
        )
        with pytest.raises(RuntimeError, match="rejected"):
            svc.resolve(driver)

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_waits_out_transient_rejection(self, mock_sleep, svc):
        """The 403 path can eval a captcha retry - a rejection that clears is
        not terminal."""
        driver = self._probe_driver(
            [
                self._state(rejected=True),
                self._state(),
                self._state(apiScript=False, callbackHook=False),
            ]
        )
        svc.resolve(driver)

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_raises_on_timeout(self, mock_sleep, svc, monkeypatch):
        monkeypatch.setattr("flaresolverr.services.careerjet.RESOLVE_TIMEOUT_SECONDS", 0)
        driver = self._probe_driver([self._state()])
        with pytest.raises(RuntimeError, match="not cleared"):
            svc.resolve(driver)

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_resolve_does_not_return_on_marker_flicker(self, mock_sleep, svc):
        """The 409 expired-challenge path reloads the same interstitial. During
        the reload the probe can evaluate on the unparsed document (zero markers)
        - resolve must not treat that flicker as a cleared challenge."""
        driver = self._probe_driver(
            [
                self._state(apiScript=False, callbackHook=False),  # partial DOM mid-reload
                self._state(),  # reloaded fresh interstitial
                self._state(apiScript=False, callbackHook=False),  # real clear
            ]
        )
        svc.resolve(driver)
        # A premature return at the first markerless probe would consume only
        # one probe; the flicker reset must drive further probes.
        assert driver.execute_script.call_count >= 4

    @patch("flaresolverr.services.careerjet.time.sleep")
    def test_clear_requires_confirmation_window(self, mock_sleep, svc, monkeypatch):
        """The first markerless probe only starts the confirmation window."""
        monkeypatch.setattr("flaresolverr.services.careerjet.CLEAR_CONFIRM_SECONDS", 1.5)
        clock = [1000.0]
        monkeypatch.setattr("flaresolverr.services.careerjet.time.monotonic", lambda: clock[0])
        mock_sleep.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        driver = self._probe_driver([self._state(apiScript=False, callbackHook=False)])
        svc.resolve(driver)
        # t=1000.0 starts the window; polls at 0.5s steps reach 1.5s on the 4th probe.
        assert driver.execute_script.call_count == 4

    def test_get_debug_info(self, svc):
        driver = MagicMock()
        driver.execute_script.return_value = self._state(hiddenFrame=True)
        info = svc.get_debug_info(driver)
        assert info["challengePresent"] is True
        assert info["careerjetChallenge"]["hiddenFrame"] is True
