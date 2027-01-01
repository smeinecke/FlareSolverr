import json
import os
import tempfile
import time
from unittest.mock import MagicMock

import pytest

from flaresolverr import utils


def test_sanitize_user_agent_removes_headless_token():
    ua = "Mozilla/5.0 (...) HeadlessChrome/147.0.0.0 Safari/537.36"
    assert "HeadlessChrome/" not in utils.sanitize_user_agent(ua)
    assert "Chrome/147.0.0.0" in utils.sanitize_user_agent(ua)


def test_human_like_click_uses_viewport_coords_after_scroll():
    # Regression: element.location is document-space - an element below the
    # fold produced viewport-out-of-bounds mouse targets. The click must
    # scrollIntoView and measure via getBoundingClientRect instead.
    driver = MagicMock()
    in_view_rect = {"x": 300.0, "y": 200.0, "width": 120.0, "height": 40.0}
    scripts = []

    def exec_script(script, *_args):
        scripts.append(script)
        if "getBoundingClientRect" in script:
            return in_view_rect
        if "innerWidth" in script:
            return 800
        if "innerHeight" in script:
            return 600
        return None

    plans = []

    def play(plan):
        plans.append(plan)
        return plan.release_position

    driver.execute_script.side_effect = exec_script
    driver._flaresolverr_mouse_pos = None
    driver.play_mouse_click.side_effect = play

    element = MagicMock()
    element.location = {"x": 300, "y": 5000}
    element.size = {"width": 120, "height": 40}

    utils._human_like_click(driver, element)

    assert any("scrollIntoView" in s for s in scripts)
    assert any("getBoundingClientRect" in s for s in scripts)
    assert len(plans) == 1
    assert all(0 <= sample.x < 800 and 0 <= sample.y < 600 for sample in plans[0].samples)
    assert 300 <= plans[0].press_position[0] < 420
    assert 200 <= plans[0].press_position[1] < 240


def _make_click_driver(viewport=(800, 600), rect=None, mouse_pos=None):
    """Driver mock for _human_like_click geometry tests."""
    if rect is None:
        rect = {"x": 300.0, "y": 200.0, "width": 120.0, "height": 40.0}
    driver = MagicMock()
    plans = []

    def exec_script(script, *_args):
        if "getBoundingClientRect" in script:
            return rect
        if "innerWidth" in script:
            return viewport[0]
        if "innerHeight" in script:
            return viewport[1]
        return None

    def play(plan):
        plans.append(plan)
        return plan.release_position

    driver.execute_script.side_effect = exec_script
    driver._flaresolverr_mouse_pos = mouse_pos
    driver.play_mouse_click.side_effect = play
    return driver, plans


def test_human_like_click_stashes_mouse_position():
    driver, _plans = _make_click_driver()
    element = MagicMock()

    utils._human_like_click(driver, element)

    pos = driver._flaresolverr_mouse_pos
    assert pos is not None
    assert 0 <= pos[0] < 800
    assert 0 <= pos[1] < 600


def test_human_like_click_resumes_from_stashed_position():
    # With the pointer already near the target, the first move resumes instead
    # of teleporting to a viewport edge.
    driver, plans = _make_click_driver(mouse_pos=(380.0, 230.0))
    element = MagicMock()

    utils._human_like_click(driver, element)

    assert len(plans) == 1
    first = plans[0].samples[0]
    assert abs(first.x - 380.0) < 5
    assert abs(first.y - 230.0) < 5


def test_human_like_click_falls_back_to_edge_for_offscreen_stash():
    # A stash outside the viewport (window resized) must not resume there.
    driver, plans = _make_click_driver(mouse_pos=(5000.0, 5000.0))
    element = MagicMock()

    utils._human_like_click(driver, element)

    assert len(plans) == 1
    first = plans[0].samples[0]
    assert 0 <= first.x < 800
    assert 0 <= first.y < 600
    assert driver._flaresolverr_mouse_pos != (5000.0, 5000.0)


def test_human_like_click_clears_position_on_playback_failure():
    driver, _plans = _make_click_driver(mouse_pos=(380.0, 230.0))
    driver.play_mouse_click.side_effect = RuntimeError("input failed")
    element = MagicMock()

    with pytest.raises(RuntimeError, match="input failed"):
        utils._human_like_click(driver, element)

    assert driver._flaresolverr_mouse_pos is None


def test_sanitize_user_agent_keeps_regular_user_agent():
    ua = "Mozilla/5.0 (...) Chrome/147.0.0.0 Safari/537.36"
    assert utils.sanitize_user_agent(ua) == ua


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("text/html", False),
        ("text/plain", False),
        ("application/json", False),
        ("application/javascript", False),
        ("application/xml", False),
        ("application/xhtml+xml", False),
        ("application/ld+json", False),
        ("image/jpeg", True),
        ("image/png", True),
        ("application/pdf", True),
        ("application/octet-stream", True),
        ("audio/mpeg", True),
        ("video/mp4", True),
        ("", True),
        (None, True),
    ],
)
def test_is_binary_content_type(content_type, expected):
    assert utils.is_binary_content_type(content_type) is expected


def test_custom_chromium_detection_ignores_unrelated_opt_marker(monkeypatch, tmp_path) -> None:
    """A host-level /opt/chromium sentinel must not reclassify a stock browser."""
    monkeypatch.delenv("FLARESOLVERR_CUSTOM_CHROMIUM", raising=False)
    monkeypatch.setattr(utils, "_CUSTOM_CHROMIUM", None)
    monkeypatch.setattr(utils.platform, "machine", lambda: "x86_64")

    chrome = tmp_path / "stock-chrome" / "chrome"
    chrome.parent.mkdir()
    chrome.write_text("")
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: str(chrome))

    real_exists = os.path.exists

    def fake_exists(path):
        if path == "/opt/chromium/.stealth-patched":
            return True
        return real_exists(path)

    monkeypatch.setattr(os.path, "exists", fake_exists)

    assert utils._is_custom_chromium() is False


def test_custom_chromium_detection_accepts_adjacent_marker(monkeypatch, tmp_path) -> None:
    """The sentinel next to the actual browser remains authoritative."""
    monkeypatch.delenv("FLARESOLVERR_CUSTOM_CHROMIUM", raising=False)
    monkeypatch.setattr(utils, "_CUSTOM_CHROMIUM", None)
    monkeypatch.setattr(utils.platform, "machine", lambda: "x86_64")

    chrome = tmp_path / "custom-chrome" / "chrome"
    chrome.parent.mkdir()
    chrome.write_text("")
    (chrome.parent / ".stealth-patched").write_text("")
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: str(chrome))

    assert utils._is_custom_chromium() is True


def test_custom_chromium_manifest_ignores_unrelated_opt_manifest(monkeypatch, tmp_path) -> None:
    """A stale host manifest must not gate flags for a different browser."""
    chrome = tmp_path / "stock-chrome" / "chrome"
    chrome.parent.mkdir()
    chrome.write_text("")
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: str(chrome))
    monkeypatch.setattr(utils, "_CUSTOM_CHROMIUM_MANIFEST", None)

    real_open = open

    def fake_open(path, *args, **kwargs):
        if path == "/opt/chromium/.stealth-manifest.json":
            raise AssertionError("unrelated /opt/chromium manifest was read")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)

    assert utils._get_custom_chromium_manifest() == {}


def _make_ack_driver(ext_id: str = "abc123") -> MagicMock:
    """Return a MagicMock driver that simulates extension-page ACK polling."""
    driver = MagicMock()
    driver.current_url = "about:blank"
    driver._proxy_ext_id = ext_id

    def fake_get(url: str) -> None:
        driver.current_url = url

    driver.get = MagicMock(side_effect=fake_get)

    def fake_execute(script: str):
        if "chrome.runtime.id" in script:
            return ext_id
        if "chrome.runtime.sendMessage" in script:
            return None
        # polling for result
        return {"success": True}

    driver.execute_script = MagicMock(side_effect=fake_execute)
    return driver


def test_apply_proxy_to_session_navigates_to_extension_page(monkeypatch) -> None:
    """It should navigate to the extension's proxy.html page."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "http://proxy:8080"})

    driver.get.assert_called_once_with("chrome-extension://abc123/proxy.html")


def test_apply_proxy_to_session_uses_chrome_runtime_sendmessage(monkeypatch) -> None:
    """apply_proxy_to_session should use chrome.runtime.sendMessage from the extension page."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "http://proxy:8080"})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    assert '"mode": "fixed_servers"' in injected[0]


def test_apply_proxy_to_session_sends_direct_for_empty_proxy(monkeypatch) -> None:
    """Passing an empty proxy should send mode=direct to the extension."""
    driver = _make_ack_driver("abc123")

    utils.apply_proxy_to_session(driver, {"url": ""})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    assert '"mode": "direct"' in injected[0]


def test_apply_proxy_to_session_sends_auth_when_present(monkeypatch) -> None:
    """Authenticated proxies should include auth credentials in the payload."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "http://proxy:8080", "username": "user", "password": "pass"})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    script = injected[0]
    assert '"username": "user"' in script
    assert '"password": "pass"' in script
    assert '"mode": "fixed_servers"' in script


def test_apply_proxy_to_session_extracts_auth_from_url(monkeypatch) -> None:
    """Credentials embedded in the proxy URL should populate the auth payload."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "http://user:pass@proxy:8080"})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    assert '"username": "user"' in injected[0]
    assert '"password": "pass"' in injected[0]


def test_apply_proxy_to_session_url_auth_percent_decoded(monkeypatch) -> None:
    """Percent-encoded credentials in the URL must be decoded before use."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "http://us%40er:p%40ss%3A1@proxy:8080"})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    assert '"username": "us@er"' in injected[0]
    assert '"password": "p@ss:1"' in injected[0]


def test_apply_proxy_to_session_explicit_fields_win_over_url(monkeypatch) -> None:
    """Explicit username/password fields take precedence over URL userinfo."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "http://urluser:urlpass@proxy:8080", "username": "explicit", "password": "explicitpass"})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    assert '"username": "explicit"' in injected[0]
    assert '"password": "explicitpass"' in injected[0]


def test_apply_proxy_to_session_url_without_password(monkeypatch) -> None:
    """URL userinfo with only a username sends an empty password."""
    driver = _make_ack_driver("abc123")
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    utils.apply_proxy_to_session(driver, {"url": "socks5://user@proxy:1080"})

    injected = [c[0][0] for c in driver.execute_script.call_args_list if "chrome.runtime.sendMessage" in c[0][0]]
    assert len(injected) == 1
    assert '"username": "user"' in injected[0]
    assert '"password": ""' in injected[0]


def test_invalid_proxy_error_redacts_url_credentials() -> None:
    """Error messages must not leak credentials embedded in the proxy URL."""
    driver = _make_ack_driver("abc123")
    with pytest.raises(RuntimeError, match="cannot parse host/port") as exc_info:
        utils.apply_proxy_to_session(driver, {"url": "http://user:secretpass@"})
    assert "secretpass" not in str(exc_info.value)


def test_apply_proxy_to_session_raises_on_invalid_proxy() -> None:
    """An invalid proxy (missing schema) must raise RuntimeError."""
    driver = _make_ack_driver("abc123")
    with pytest.raises(RuntimeError, match="schema required"):
        utils.apply_proxy_to_session(driver, {"url": "proxy:8080"})


def test_apply_proxy_to_session_raises_on_extension_failure(monkeypatch) -> None:
    """If the extension reports failure, we must raise."""
    driver = MagicMock()
    driver.current_url = "about:blank"
    driver._proxy_ext_id = "abc123"

    def fake_get(url: str) -> None:
        driver.current_url = url

    driver.get = MagicMock(side_effect=fake_get)

    def fake_execute(script: str):
        if "chrome.runtime.id" in script:
            return "abc123"
        if "chrome.runtime.sendMessage" in script:
            return None
        return {"success": False, "error": "bg error"}

    driver.execute_script = fake_execute
    monkeypatch.setattr(utils, "_check_proxy_reachable", lambda url: None)

    with pytest.raises(RuntimeError, match="bg error"):
        utils.apply_proxy_to_session(driver, {"url": "http://proxy:8080"})


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ("", None),
        ("0", None),
        ("-1", None),
        ("abc", None),
        ("8080", 8080),
        ("12345", 12345),
    ],
)
def test_get_config_agent_check_port(monkeypatch, env, expected):
    monkeypatch.setenv("AGENT_CHECK_PORT", env)
    assert utils.get_config_agent_check_port() == expected


def test_get_config_agent_check_port_unset(monkeypatch):
    monkeypatch.delenv("AGENT_CHECK_PORT", raising=False)
    assert utils.get_config_agent_check_port() is None


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ("", "127.0.0.1"),
        ("0.0.0.0", "0.0.0.0"),
        ("10.0.0.1", "10.0.0.1"),
    ],
)
def test_get_config_agent_check_host(monkeypatch, env, expected):
    monkeypatch.setenv("AGENT_CHECK_HOST", env)
    assert utils.get_config_agent_check_host() == expected


def test_get_config_agent_check_host_unset(monkeypatch):
    monkeypatch.delenv("AGENT_CHECK_HOST", raising=False)
    assert utils.get_config_agent_check_host() == "127.0.0.1"


def test_cleanup_orphaned_temp_dirs_removes_old_dirs(monkeypatch) -> None:
    """Old temp dirs matching known prefixes should be removed."""
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setattr(utils.tempfile, "gettempdir", lambda: tmpdir)
    monkeypatch.setattr(utils, "_LAST_CLEANUP_TIME", 0.0)

    old_dir = os.path.join(tmpdir, "uc-chrome-old")
    os.makedirs(old_dir)
    # Set mtime to 10 minutes ago (past the 5-minute cutoff)
    os.utime(old_dir, (time.time() - 600, time.time() - 600))

    utils._cleanup_orphaned_temp_dirs()
    assert not os.path.exists(old_dir)


def test_cleanup_orphaned_temp_dirs_skips_recent_dirs(monkeypatch) -> None:
    """Recent temp dirs should not be removed to avoid deleting active sessions."""
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setattr(utils.tempfile, "gettempdir", lambda: tmpdir)
    monkeypatch.setattr(utils, "_LAST_CLEANUP_TIME", 0.0)

    recent_dir = os.path.join(tmpdir, "flaresolverr-chrome-active")
    os.makedirs(recent_dir)

    utils._cleanup_orphaned_temp_dirs()
    assert os.path.exists(recent_dir)


def test_cleanup_orphaned_temp_dirs_skips_locked_dirs(monkeypatch) -> None:
    """Dirs with a SingletonLock should not be removed even if old."""
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setattr(utils.tempfile, "gettempdir", lambda: tmpdir)
    monkeypatch.setattr(utils, "_LAST_CLEANUP_TIME", 0.0)

    locked_dir = os.path.join(tmpdir, "uc-chrome-locked")
    os.makedirs(locked_dir)
    open(os.path.join(locked_dir, "SingletonLock"), "w").close()
    os.utime(locked_dir, (time.time() - 600, time.time() - 600))

    utils._cleanup_orphaned_temp_dirs()
    assert os.path.exists(locked_dir)


def test_cleanup_orphaned_temp_dirs_runs_repeatedly(monkeypatch) -> None:
    """The cleanup function can be called multiple times and still cleans up."""
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setattr(utils.tempfile, "gettempdir", lambda: tmpdir)
    monkeypatch.setattr(utils, "_LAST_CLEANUP_TIME", 0.0)

    old_dir = os.path.join(tmpdir, "fspe-old")
    os.makedirs(old_dir)
    os.utime(old_dir, (time.time() - 600, time.time() - 600))

    utils._cleanup_orphaned_temp_dirs()
    assert not os.path.exists(old_dir)

    # Simulate 2 minutes passing so the rate limit allows another run
    monkeypatch.setattr(utils, "_LAST_CLEANUP_TIME", time.time() - 120)

    # Second call should still clean up a newly leaked dir
    new_old_dir = os.path.join(tmpdir, "fspe-older")
    os.makedirs(new_old_dir)
    os.utime(new_old_dir, (time.time() - 600, time.time() - 600))
    utils._cleanup_orphaned_temp_dirs()
    assert not os.path.exists(new_old_dir)


def test_cleanup_orphaned_temp_dirs_rate_limited(monkeypatch) -> None:
    """Cleanup should be skipped if called again within 60 seconds."""
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setattr(utils.tempfile, "gettempdir", lambda: tmpdir)
    monkeypatch.setattr(utils, "_LAST_CLEANUP_TIME", 0.0)

    old_dir = os.path.join(tmpdir, "fspe-old")
    os.makedirs(old_dir)
    os.utime(old_dir, (time.time() - 600, time.time() - 600))

    utils._cleanup_orphaned_temp_dirs()
    assert not os.path.exists(old_dir)

    # Create another old dir but call again immediately (within 60s)
    new_old_dir = os.path.join(tmpdir, "fspe-older")
    os.makedirs(new_old_dir)
    os.utime(new_old_dir, (time.time() - 600, time.time() - 600))
    utils._cleanup_orphaned_temp_dirs()
    assert os.path.exists(new_old_dir)


def test_get_webdriver_cleans_proxy_ext_dir_on_failure(monkeypatch) -> None:
    """If Chrome fails to start, the proxy extension temp dir must be removed."""
    tmpdir = tempfile.mkdtemp()
    ext_dir = os.path.join(tmpdir, "fspe-failtest")
    os.makedirs(ext_dir)
    monkeypatch.setattr(utils, "_build_stealth_extension_dir", lambda: (ext_dir, "extid"))
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
    monkeypatch.setattr(utils, "_configure_headless", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(utils, "_find_free_port", lambda: 9999)
    monkeypatch.setattr(utils, "_resolve_driver_paths", lambda: (None, None))
    import subprocess

    def failing_popen(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(subprocess, "Popen", failing_popen)

    # A proxy is required for the proxy-manager extension to be loaded.
    with pytest.raises(OSError, match="No space left on device"):
        utils.get_webdriver(proxy={"url": "http://127.0.0.1:9"})
    assert not os.path.exists(ext_dir)


def _make_performance_log_entry(method: str, params: dict) -> dict:
    return {"message": json.dumps({"message": {"method": method, "params": params}})}


def test_parse_performance_log_entries_extracts_method_and_params() -> None:
    logs = [
        _make_performance_log_entry("Network.requestWillBeSent", {"requestId": "1"}),
        _make_performance_log_entry("Network.responseReceived", {"requestId": "1"}),
    ]

    parsed = utils.parse_performance_log_entries(logs)

    assert len(parsed) == 2
    assert parsed[0]["method"] == "Network.requestWillBeSent"
    assert parsed[0]["params"]["requestId"] == "1"
    assert parsed[1]["method"] == "Network.responseReceived"


def test_parse_performance_log_entries_skips_malformed_entries() -> None:
    logs = [
        _make_performance_log_entry("Network.requestWillBeSent", {"requestId": "1"}),
        {"message": "not valid json"},
        {"message": json.dumps({"foo": "bar"})},
        {"foo": "bar"},
    ]

    parsed = utils.parse_performance_log_entries(logs)

    assert len(parsed) == 1
    assert parsed[0]["params"]["requestId"] == "1"


def test_get_performance_log_returns_empty_list_when_log_type_not_found() -> None:
    driver = MagicMock()
    driver.get_log.side_effect = Exception("log type 'performance' not found")

    assert utils.get_performance_log(driver) == []


def test_get_performance_log_re_raises_other_errors() -> None:
    driver = MagicMock()
    driver.get_log.side_effect = Exception("some other error")

    with pytest.raises(Exception, match="Error getting network logs"):
        utils.get_performance_log(driver)


def test_performance_logs_to_har_converts_request_response_and_finished() -> None:
    parsed = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "req1",
                "timestamp": 1000.0,
                "wallTime": 1700000000.0,
                "request": {
                    "method": "GET",
                    "url": "https://example.com/",
                    "headers": {"Accept": "text/html"},
                },
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "req1",
                "timestamp": 1001.0,
                "response": {
                    "status": 200,
                    "statusText": "OK",
                    "protocol": "h2",
                    "headers": {"Content-Type": "text/html"},
                    "mimeType": "text/html",
                },
            },
        },
        {
            "method": "Network.loadingFinished",
            "params": {
                "requestId": "req1",
                "timestamp": 1002.0,
            },
        },
    ]

    har = utils.performance_logs_to_har(parsed)

    assert har["log"]["version"] == "1.2"
    assert har["log"]["creator"]["name"] == "FlareSolverr"
    assert len(har["log"]["entries"]) == 1
    entry = har["log"]["entries"][0]
    assert entry["request"]["method"] == "GET"
    assert entry["request"]["url"] == "https://example.com/"
    assert entry["response"]["status"] == 200
    assert entry["response"]["content"]["mimeType"] == "text/html"
    assert entry["time"] == 2000.0


def test_performance_logs_to_har_includes_failed_requests_with_status_zero() -> None:
    parsed = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "req2",
                "timestamp": 2000.0,
                "wallTime": 1700000001.0,
                "request": {"method": "GET", "url": "https://blocked.example.com/", "headers": {}},
            },
        },
        {
            "method": "Network.loadingFailed",
            "params": {
                "requestId": "req2",
                "timestamp": 2001.0,
                "errorText": "net::ERR_BLOCKED_BY_CLIENT",
            },
        },
    ]

    har = utils.performance_logs_to_har(parsed)

    assert len(har["log"]["entries"]) == 1
    entry = har["log"]["entries"][0]
    assert entry["response"]["status"] == 0
    assert entry["response"]["statusText"] == "net::ERR_BLOCKED_BY_CLIENT"


def test_performance_logs_to_har_includes_requests_without_response() -> None:
    parsed = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "req3",
                "timestamp": 3000.0,
                "wallTime": 1700000002.0,
                "request": {"method": "GET", "url": "https://pending.example.com/", "headers": {}},
            },
        },
    ]

    har = utils.performance_logs_to_har(parsed)

    assert len(har["log"]["entries"]) == 1
    entry = har["log"]["entries"][0]
    assert entry["request"]["url"] == "https://pending.example.com/"
    assert entry["response"]["status"] == 0


def test_performance_logs_to_har_filters_internal_chrome_urls() -> None:
    parsed = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "ntp1",
                "timestamp": 1000.0,
                "wallTime": 1700000000.0,
                "request": {"method": "GET", "url": "chrome://new-tab-page/background.js", "headers": {}},
            },
        },
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "ext1",
                "timestamp": 1001.0,
                "wallTime": 1700000001.0,
                "request": {"method": "GET", "url": "chrome-extension://fake-id/script.js", "headers": {}},
            },
        },
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "real1",
                "timestamp": 1002.0,
                "wallTime": 1700000002.0,
                "request": {"method": "GET", "url": "https://example.com/", "headers": {}},
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "real1",
                "timestamp": 1003.0,
                "response": {"status": 200, "statusText": "OK", "headers": {}, "mimeType": "text/html"},
            },
        },
    ]

    har = utils.performance_logs_to_har(parsed)

    assert len(har["log"]["entries"]) == 1
    assert har["log"]["entries"][0]["request"]["url"] == "https://example.com/"


class TestChromeOptionsConsolidation:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        for var in [
            "CHROME_EXTRA_FLAGS",
            "STEALTH_OMIT_FLAGS",
            "CHROME_DISABLE_OPTIMIZATIONS",
            "CHROME_ENABLE_ZYGOTE",
            "MINIMAL_FINGERPRINT",
            "DISABLE_QUIC",
            "DISABLE_WEB_SECURITY",
        ]:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(utils, "_CUSTOM_CHROMIUM_MANIFEST", None)
        # Avoid spawning `chrome --version` for the --user-agent fallback path.
        # The full version is a realistic four-part build so tests can prove
        # UA product tokens stay reduced (Chrome/X.0.0.0) like real Chrome.
        monkeypatch.setattr(utils, "get_chrome_full_version", lambda: "151.0.8195.60")
        monkeypatch.setattr(utils, "get_chrome_major_version", lambda: "151")

    def _options(self, monkeypatch, stealth_mode="off", custom=False, patches=None):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: custom)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": list(patches or [])})
        return utils._build_chrome_options(stealth_mode)

    def test_single_disable_features_argument(self, monkeypatch):
        options = self._options(monkeypatch)
        disable_args = [a for a in options.arguments if a.startswith("--disable-features=")]
        assert len(disable_args) == 1
        features = disable_args[0].removeprefix("--disable-features=").split(",")
        for expected in [
            "MediaRouter",
            "OptimizationHints",
            "Translate",
            "LocalNetworkAccessChecks",
        ]:
            assert expected in features

    def test_disable_features_merges_all_sources(self, monkeypatch):
        monkeypatch.setenv("DISABLE_WEB_SECURITY", "true")
        monkeypatch.setenv("MINIMAL_FINGERPRINT", "false")
        options = self._options(monkeypatch)
        disable_args = [a for a in options.arguments if a.startswith("--disable-features=")]
        assert len(disable_args) == 1
        features = set(disable_args[0].removeprefix("--disable-features=").split(","))
        assert {"BlockInsecurePrivateNetworkRequests", "StrictOriginIsolation"} <= features

    def test_omit_flags_removes_stealth_switch(self, monkeypatch):
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-viewport-size")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["native-ua"])
        assert "--stealth-viewport-size" not in options.arguments
        assert "--stealth-no-media-devices" in options.arguments

    def test_native_ua_flag_from_manifest(self, monkeypatch):
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["native-ua"])
        assert "--stealth-native-ua" in options.arguments
        # Native UA makes the --user-agent fallback unnecessary.
        assert not [a for a in options.arguments if a.startswith("--user-agent=")]

    def test_native_ua_flag_absent_without_manifest(self, monkeypatch):
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert "--stealth-native-ua" not in options.arguments
        # Legacy fallback keeps --user-agent for binaries without Patch 6b.
        assert [a for a in options.arguments if a.startswith("--user-agent=")]

    def test_google_brand_flag_from_manifest(self, monkeypatch):
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["native-ua", "google-brand"])
        assert "--stealth-google-brand" in options.arguments

    def test_google_brand_flag_absent_without_manifest_patch(self, monkeypatch):
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["native-ua"])
        assert "--stealth-google-brand" not in options.arguments

    def test_google_brand_flag_omitted(self, monkeypatch):
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-google-brand")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["native-ua", "google-brand"])
        assert "--stealth-google-brand" not in options.arguments

    def test_user_agent_fallback_uses_reduced_version(self, monkeypatch):
        options = self._options(monkeypatch, stealth_mode="off", custom=True, patches=[])
        ua_args = [a for a in options.arguments if a.startswith("--user-agent=")]
        assert len(ua_args) == 1
        # Real Chrome has sent Chrome/X.0.0.0 since M101; the full build
        # version must never leak into the UA product token.
        assert "Chrome/151.0.0.0" in ua_args[0]
        assert "151.0.8195.60" not in ua_args[0]

    def test_extra_flags_added_once(self, monkeypatch):
        monkeypatch.setenv("CHROME_EXTRA_FLAGS", "--foo=1,--bar")
        options = self._options(monkeypatch)
        assert options.arguments.count("--foo=1") == 1
        assert "--bar" in options.arguments

    def test_extra_flags_whitespace_form_preserves_comma_values(self, monkeypatch):
        monkeypatch.setenv("CHROME_EXTRA_FLAGS", "--enable-features=Vulkan,DefaultANGLEVulkan --use-angle=vulkan")
        options = self._options(monkeypatch)
        assert "--enable-features=Vulkan,DefaultANGLEVulkan" in options.arguments
        assert "--use-angle=vulkan" in options.arguments

    def test_extra_flags_comma_values_do_not_need_whitespace(self, monkeypatch):
        monkeypatch.setenv("CHROME_EXTRA_FLAGS", "--enable-features=Vulkan,DefaultANGLEVulkan,--use-angle=vulkan")
        options = self._options(monkeypatch)
        assert "--enable-features=Vulkan,DefaultANGLEVulkan" in options.arguments
        assert "--use-angle=vulkan" in options.arguments

    def test_extra_flags_comma_delimiter_allows_space_before_next_switch(self, monkeypatch):
        monkeypatch.setenv("CHROME_EXTRA_FLAGS", "--foo=1, --bar")

        assert utils.get_config_chrome_extra_flags() == ["--foo=1", "--bar"]

    def test_extra_flags_quoted_comma_before_switch_remains_value(self, monkeypatch):
        monkeypatch.setenv("CHROME_EXTRA_FLAGS", "--js-flags='--foo,--bar' --use-angle=vulkan")

        assert utils.get_config_chrome_extra_flags() == ["--js-flags=--foo,--bar", "--use-angle=vulkan"]

    def test_no_zygote_default(self, monkeypatch):
        options = self._options(monkeypatch)
        assert "--no-zygote" in options.arguments

    def test_enable_zygote_drops_no_zygote_flag(self, monkeypatch):
        monkeypatch.setenv("CHROME_ENABLE_ZYGOTE", "true")
        options = self._options(monkeypatch)
        assert "--no-zygote" not in options.arguments

    def test_input_timing_on_by_default(self, monkeypatch):
        monkeypatch.delenv("STEALTH_INPUT_TIMING", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-timing"])
        assert "--stealth-input-timing" in options.arguments

    def test_input_timing_explicit_on_with_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_TIMING", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-timing"])
        assert "--stealth-input-timing" in options.arguments

    def test_input_timing_zero_ablation(self, monkeypatch):
        for ablate in ("0", "false", "off"):
            monkeypatch.setenv("STEALTH_INPUT_TIMING", ablate)
            options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-timing"])
            assert "--stealth-input-timing" not in options.arguments, ablate

    def test_input_timing_absent_without_manifest(self, monkeypatch):
        monkeypatch.delenv("STEALTH_INPUT_TIMING", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert "--stealth-input-timing" not in options.arguments

    def test_input_timing_omit_flags_ablation(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_TIMING", "1")
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-input-timing")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-timing"])
        assert "--stealth-input-timing" not in options.arguments

    def test_input_timing_off_in_stealth_off_mode(self, monkeypatch):
        monkeypatch.delenv("STEALTH_INPUT_TIMING", raising=False)
        options = self._options(monkeypatch, stealth_mode="off", custom=True, patches=["input-timing"])
        assert "--stealth-input-timing" not in options.arguments

    def test_input_coalescing_off_by_default(self, monkeypatch):
        # opt-in experimental: virtualization is the riskiest input surface
        monkeypatch.delenv("STEALTH_INPUT_COALESCING", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-coalescing"])
        assert "--stealth-input-coalescing" not in options.arguments

    def test_input_coalescing_optin_with_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-coalescing"])
        assert "--stealth-input-coalescing" in options.arguments

    def test_input_coalescing_optin_without_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert "--stealth-input-coalescing" not in options.arguments

    def test_input_coalescing_optin_stealth_off(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        options = self._options(monkeypatch, stealth_mode="off", custom=True, patches=["input-coalescing"])
        assert "--stealth-input-coalescing" not in options.arguments

    def test_input_coalescing_optin_omit_flags(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-input-coalescing")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-coalescing"])
        assert "--stealth-input-coalescing" not in options.arguments

    @pytest.mark.parametrize("value", ["true", "on", "TRUE"])
    def test_input_coalescing_optin_variants(self, monkeypatch, value):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", value)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-coalescing"])
        assert "--stealth-input-coalescing" in options.arguments

    @pytest.mark.parametrize("value", ["0", "false", "off", ""])
    def test_input_coalescing_non_optin_values(self, monkeypatch, value):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", value)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-coalescing"])
        assert "--stealth-input-coalescing" not in options.arguments

    @pytest.mark.parametrize("rate", [125, 250, 500, 1000])
    def test_input_coalescing_profile_poll_rate(self, monkeypatch, rate):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        monkeypatch.setattr(utils, "_custom_chromium_has_patch", lambda patch: patch == "input-coalescing")
        assert utils._input_stack_switches(rate) == [
            "--stealth-input-coalescing",
            f"--stealth-mouse-poll-rate={rate}",
        ]

    @pytest.mark.parametrize("rate", [None, 60, 333, 2000])
    def test_input_coalescing_invalid_or_missing_poll_rate(self, monkeypatch, rate):
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        monkeypatch.setattr(utils, "_custom_chromium_has_patch", lambda patch: patch == "input-coalescing")
        assert utils._input_stack_switches(rate) == ["--stealth-input-coalescing"]

    def test_software_webgl_on_by_default(self, monkeypatch):
        monkeypatch.delenv("STEALTH_SOFTWARE_WEBGL", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True)
        assert "--enable-unsafe-swiftshader" in options.arguments
        assert "--enable-unsafe-webgpu" in options.arguments

    def test_software_webgl_on_for_stock_fallback(self, monkeypatch):
        # Not custom-gated: stock fallback platforms hit the same upstream
        # software-WebGL gate on GPU-less hosts.
        monkeypatch.delenv("STEALTH_SOFTWARE_WEBGL", raising=False)
        options = self._options(monkeypatch, stealth_mode="off", custom=False)
        assert "--enable-unsafe-swiftshader" in options.arguments

    @pytest.mark.parametrize("value", ["0", "false", "off"])
    def test_software_webgl_optout(self, monkeypatch, value):
        monkeypatch.setenv("STEALTH_SOFTWARE_WEBGL", value)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True)
        assert "--enable-unsafe-swiftshader" not in options.arguments
        assert "--enable-unsafe-webgpu" not in options.arguments

    def test_software_webgl_never_forces_angle(self, monkeypatch):
        # The enable flag only permits the fallback; forcing swiftshader over
        # a real GPU (--use-angle) must stay a test-environment override.
        monkeypatch.delenv("STEALTH_SOFTWARE_WEBGL", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True)
        assert not any("--use-angle" in a for a in options.arguments)

    def test_input_fidelity_on_by_default(self, monkeypatch):
        monkeypatch.delenv("STEALTH_INPUT_FIDELITY", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-fidelity"])
        assert "--stealth-input-fidelity" in options.arguments

    def test_input_fidelity_explicit_on_with_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_FIDELITY", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-fidelity"])
        assert "--stealth-input-fidelity" in options.arguments

    def test_input_fidelity_zero_ablation(self, monkeypatch):
        for ablate in ("0", "false", "off"):
            monkeypatch.setenv("STEALTH_INPUT_FIDELITY", ablate)
            options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-fidelity"])
            assert "--stealth-input-fidelity" not in options.arguments, ablate

    def test_input_fidelity_absent_without_manifest(self, monkeypatch):
        monkeypatch.delenv("STEALTH_INPUT_FIDELITY", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert "--stealth-input-fidelity" not in options.arguments

    def test_input_fidelity_omit_flags_ablation(self, monkeypatch):
        monkeypatch.setenv("STEALTH_INPUT_FIDELITY", "1")
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-input-fidelity")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["input-fidelity"])
        assert "--stealth-input-fidelity" not in options.arguments

    def test_input_fidelity_off_in_stealth_off_mode(self, monkeypatch):
        monkeypatch.delenv("STEALTH_INPUT_FIDELITY", raising=False)
        options = self._options(monkeypatch, stealth_mode="off", custom=True, patches=["input-fidelity"])
        assert "--stealth-input-fidelity" not in options.arguments

    def test_storage_quota_off_by_default(self, monkeypatch):
        monkeypatch.delenv("STEALTH_STORAGE_QUOTA", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["storage-quota"])
        assert not [a for a in options.arguments if a.startswith("--stealth-storage-quota")]

    def test_storage_quota_bare_switch(self, monkeypatch):
        monkeypatch.setenv("STEALTH_STORAGE_QUOTA", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["storage-quota"])
        assert "--stealth-storage-quota" in options.arguments

    def test_storage_quota_value_passthrough(self, monkeypatch):
        monkeypatch.setenv("STEALTH_STORAGE_QUOTA", "1024")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["storage-quota"])
        assert "--stealth-storage-quota=1024" in options.arguments

    def test_storage_quota_absent_without_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_STORAGE_QUOTA", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert not [a for a in options.arguments if a.startswith("--stealth-storage-quota")]

    def test_storage_quota_invalid_value_dropped(self, monkeypatch):
        monkeypatch.setenv("STEALTH_STORAGE_QUOTA", "-50")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["storage-quota"])
        assert not [a for a in options.arguments if a.startswith("--stealth-storage-quota")]

    def test_storage_quota_omit_flags_ablation(self, monkeypatch):
        monkeypatch.setenv("STEALTH_STORAGE_QUOTA", "1024")
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-storage-quota")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["storage-quota"])
        assert not [a for a in options.arguments if a.startswith("--stealth-storage-quota")]

    def test_net_timing_off_by_default(self, monkeypatch):
        monkeypatch.delenv("STEALTH_NET_TIMING", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["net-timing"])
        assert "--stealth-net-timing" not in options.arguments

    def test_net_timing_opt_in(self, monkeypatch):
        monkeypatch.setenv("STEALTH_NET_TIMING", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["net-timing"])
        assert "--stealth-net-timing" in options.arguments

    def test_net_timing_absent_without_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_NET_TIMING", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert "--stealth-net-timing" not in options.arguments

    def test_net_timing_omit_flags_ablation(self, monkeypatch):
        monkeypatch.setenv("STEALTH_NET_TIMING", "1")
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-net-timing")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["net-timing"])
        assert "--stealth-net-timing" not in options.arguments

    def test_noise_off_by_default_with_v2_manifest(self, monkeypatch):
        # v2 noise is exactness-detectable like v1: opt-in only, no default
        monkeypatch.delenv("STEALTH_NOISE", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["fingerprint-noise", "fingerprint-noise-v2"])
        assert "--stealth-noise" not in options.arguments

    def test_noise_off_by_default_with_v1_only_manifest(self, monkeypatch):
        monkeypatch.delenv("STEALTH_NOISE", raising=False)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["fingerprint-noise"])
        assert "--stealth-noise" not in options.arguments

    def test_noise_optin_with_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_NOISE", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["fingerprint-noise"])
        assert "--stealth-noise" in options.arguments

    def test_noise_absent_without_manifest(self, monkeypatch):
        monkeypatch.setenv("STEALTH_NOISE", "1")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=[])
        assert "--stealth-noise" not in options.arguments

    @pytest.mark.parametrize("value", ["0", "false", "off", "FALSE", "Off"])
    def test_noise_opt_out_env(self, monkeypatch, value):
        monkeypatch.setenv("STEALTH_NOISE", value)
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["fingerprint-noise", "fingerprint-noise-v2"])
        assert "--stealth-noise" not in options.arguments

    def test_noise_empty_env_is_off(self, monkeypatch):
        monkeypatch.setenv("STEALTH_NOISE", "")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["fingerprint-noise", "fingerprint-noise-v2"])
        assert "--stealth-noise" not in options.arguments

    def test_noise_omit_flags_ablation(self, monkeypatch):
        monkeypatch.delenv("STEALTH_NOISE", raising=False)
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-noise")
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["fingerprint-noise"])
        assert "--stealth-noise" not in options.arguments

    def test_webdriver_false_property_variant(self, monkeypatch):
        options = self._options(monkeypatch, stealth_mode="standard", custom=True, patches=["webdriver-false"])
        # False-property variant: property must stay present -> no AutomationControlled removal.
        assert "--disable-blink-features=AutomationControlled" not in options.arguments


def test_get_config_session_auto_park_default_off(monkeypatch):
    monkeypatch.delenv("SESSION_AUTO_PARK", raising=False)
    assert utils.get_config_session_auto_park() is False


def test_get_config_session_auto_park_enabled(monkeypatch):
    monkeypatch.setenv("SESSION_AUTO_PARK", "true")
    assert utils.get_config_session_auto_park() is True


def test_check_disk_space_warns_when_low(monkeypatch, caplog):
    usage = MagicMock()
    usage.free = 100 * 1024 * 1024
    usage.total = 10 * 1024 * 1024 * 1024
    usage.used = usage.total - usage.free
    monkeypatch.setattr(utils.shutil, "disk_usage", lambda p: usage)
    with caplog.at_level("WARNING"):
        utils.check_disk_space()
    assert "only 100 MB free" in caplog.text


def test_check_disk_space_errors_when_full(monkeypatch, caplog):
    usage = MagicMock()
    usage.free = 0
    usage.total = 10 * 1024 * 1024 * 1024
    usage.used = usage.total
    monkeypatch.setattr(utils.shutil, "disk_usage", lambda p: usage)
    with caplog.at_level("ERROR"):
        utils.check_disk_space()
    assert "completely full" in caplog.text


def test_check_disk_space_quiet_when_plenty(monkeypatch, caplog):
    usage = MagicMock()
    usage.free = 8 * 1024 * 1024 * 1024
    usage.total = 10 * 1024 * 1024 * 1024
    usage.used = usage.total - usage.free
    monkeypatch.setattr(utils.shutil, "disk_usage", lambda p: usage)
    with caplog.at_level("WARNING"):
        utils.check_disk_space()
    assert "free" not in caplog.text


def test_check_disk_space_never_raises(monkeypatch):
    def _boom(_path):
        raise OSError("no fs")

    monkeypatch.setattr(utils.shutil, "disk_usage", _boom)
    utils.check_disk_space()


def test_get_turnstile_token_returns_pre_solved_token():
    # A token already present when probing means the widget solved itself -
    # the value will not change, so return it instead of clicking 30 times.
    from flaresolverr import flaresolverr_service as service

    driver = MagicMock()
    token_input = driver.find_element.return_value
    token_input.get_attribute.return_value = "pre-solved-token"
    assert service._get_turnstile_token(driver, tabs=1) == "pre-solved-token"
    driver.execute_script.assert_not_called()


def test_park_session_navigates_to_blank():
    from flaresolverr import flaresolverr_service as service

    driver = MagicMock()
    service._park_session(driver, "sess-1")
    driver.get.assert_called_once_with("about:blank")


def test_park_session_swallows_driver_errors(caplog):
    from flaresolverr import flaresolverr_service as service

    driver = MagicMock()
    driver.get.side_effect = Exception("driver gone")
    service._park_session(driver, "sess-1")
    assert "Could not park persistent session" in caplog.text


def test_build_chrome_env_removes_pyinstaller_library_path(monkeypatch):
    """Frozen Linux builds must not leak the bundle library path into Chrome."""
    monkeypatch.setattr(utils.sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/pyinstaller-bundle")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)

    env = utils._build_chrome_env()

    assert "LD_LIBRARY_PATH" not in env


def test_build_chrome_env_restores_original_library_path(monkeypatch):
    monkeypatch.setattr(utils.sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/pyinstaller-bundle")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/system/lib:/usr/lib")

    env = utils._build_chrome_env()

    assert env["LD_LIBRARY_PATH"] == "/system/lib:/usr/lib"


def test_build_chrome_env_keeps_library_path_when_not_frozen(monkeypatch):
    monkeypatch.delattr(utils.sys, "frozen", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/custom-library-path")

    env = utils._build_chrome_env()

    assert env["LD_LIBRARY_PATH"] == "/tmp/custom-library-path"


def test_build_chrome_env_removes_chrome_extra_flags(monkeypatch):
    """Chrome must not append the raw comma-separated variable a second time."""
    monkeypatch.setenv("CHROME_EXTRA_FLAGS", "--foo=1,--bar")

    env = utils._build_chrome_env()

    assert "CHROME_EXTRA_FLAGS" not in env


def test_get_chrome_complete_version_uses_sanitized_environment(monkeypatch):
    """The version probe must use the same clean environment as browser startup."""
    calls = []

    class Result:
        stdout = "Chromium 148.0.7778.215 test-build\n"

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return Result()

    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
    monkeypatch.setattr(utils, "_build_chrome_env", lambda: {"LD_LIBRARY_PATH": "/clean"})
    monkeypatch.setattr(utils.subprocess, "run", fake_run)

    assert utils._get_chrome_complete_version() == "Chromium 148.0.7778.215 test-build\n"
    assert calls[0][0][0] == ["/fake/chrome", "--version"]
    assert calls[0][1]["env"] == {"LD_LIBRARY_PATH": "/clean"}
    assert calls[0][1]["check"] is True
    assert calls[0][1]["capture_output"] is True
    assert calls[0][1]["text"] is True


def test_get_webdriver_stock_backend_passes_browser_env(monkeypatch):
    """The stock undetected-chromedriver path forwards the sanitized env."""
    captured = {}
    options = MagicMock()
    options.arguments = []
    options.binary_location = ""
    driver = MagicMock()

    def fake_uc_chrome(**kwargs):
        captured.update(kwargs)
        return driver

    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
    monkeypatch.setattr(utils, "_build_chrome_options", lambda *_args, **_kwargs: options)
    monkeypatch.setattr(utils, "_configure_headless", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(utils, "_resolve_driver_paths", lambda: ("/fake/chromedriver", 148))
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
    monkeypatch.setattr(utils, "_build_chrome_env", lambda: {"LD_LIBRARY_PATH": "/clean"})
    monkeypatch.setattr(utils.uc, "Chrome", fake_uc_chrome)
    monkeypatch.setattr(utils, "_maybe_normalize_user_agent", lambda *_args: None)
    monkeypatch.setattr(utils, "_maybe_apply_stealth", lambda *_args: None)

    assert utils.get_webdriver() is driver
    assert captured["browser_env"] == {"LD_LIBRARY_PATH": "/clean"}


def test_get_webdriver_custom_backend_passes_env_to_chromedriver_service(monkeypatch):
    """The custom-Chromium chromedriver service also gets the sanitized env."""
    options = MagicMock()
    options.arguments = []
    options.binary_location = ""
    driver = MagicMock()
    service_kwargs = {}
    popen_kwargs = {}

    class FakeProcess:
        pid = 12345

        def poll(self):
            return None

    def fake_popen(*args, **kwargs):
        popen_kwargs.update(kwargs)
        return FakeProcess()

    def fake_service(*args, **kwargs):
        service_kwargs.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
    monkeypatch.setattr(utils, "_build_chrome_options", lambda *_args, **_kwargs: options)
    monkeypatch.setattr(utils, "_configure_headless", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(utils, "_resolve_driver_paths", lambda: ("/fake/chromedriver", 148))
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
    monkeypatch.setattr(utils, "_find_free_port", lambda: 9999)
    monkeypatch.setattr(utils, "_wait_for_debug_port", lambda *_args: None)
    monkeypatch.setattr(utils, "_build_chrome_env", lambda: {"LD_LIBRARY_PATH": "/clean"})
    monkeypatch.setattr(utils.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(utils, "ChromeService", fake_service)
    monkeypatch.setattr(utils.webdriver, "Chrome", lambda **_kwargs: driver)
    monkeypatch.setattr(utils, "_maybe_normalize_user_agent", lambda *_args: None)
    monkeypatch.setattr(utils, "_maybe_apply_stealth", lambda *_args: None)

    assert utils.get_webdriver() is driver
    assert popen_kwargs["env"] == {"LD_LIBRARY_PATH": "/clean"}
    assert service_kwargs["env"] == {"LD_LIBRARY_PATH": "/clean"}


def test_scroll_element_into_view_stable_waits_for_settle():
    # Regression: pages with CSS scroll-behavior:smooth animate scrollIntoView
    # asynchronously. Measuring immediately after scrollIntoView returned a
    # mid-animation rect hundreds of px off the element (FCaptcha demo missed
    # clicks). The helper must keep polling until the rect stops moving.
    driver = MagicMock()
    element = MagicMock()
    moving = [
        {"x": 300.0, "y": 900.0, "width": 24.0, "height": 24.0},
        {"x": 300.0, "y": 640.0, "width": 24.0, "height": 24.0},
        {"x": 300.0, "y": 528.0, "width": 24.0, "height": 24.0},
        {"x": 300.0, "y": 528.0, "width": 24.0, "height": 24.0},
        {"x": 300.0, "y": 528.0, "width": 24.0, "height": 24.0},
    ]
    scripts = []
    rects = iter(moving)

    def exec_script(script, *_args):
        scripts.append(script)
        if "getBoundingClientRect" in script:
            return next(rects, moving[-1])
        return None

    driver.execute_script.side_effect = exec_script

    rect = utils._scroll_element_into_view_stable(driver, element)

    assert rect["y"] == 528.0
    scroll_calls = [s for s in scripts if "scrollIntoView" in s]
    assert len(scroll_calls) == 1
    assert "instant" in scroll_calls[0]


def test_scroll_element_into_view_stable_returns_last_rect_on_timeout():
    driver = MagicMock()
    element = MagicMock()
    positions = iter({"x": 100.0, "y": float(900 - i * 50), "width": 10.0, "height": 10.0} for i in range(100))

    def exec_script(script, *_args):
        if "getBoundingClientRect" in script:
            return next(positions)
        return None

    driver.execute_script.side_effect = exec_script

    start = time.monotonic()
    rect = utils._scroll_element_into_view_stable(driver, element, timeout=0.12)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0
    assert rect is not None


class TestScreenSizeOverride:
    """Issue #200: the viewport must reflect the real-browser maximized shape."""

    def _driver(self, screen_w, screen_h):
        from unittest.mock import MagicMock

        driver = MagicMock()
        driver.execute_script.side_effect = lambda script: {
            "return screen.width": screen_w,
            "return screen.height": screen_h,
        }[script]
        driver._flaresolverr_profile = None  # fall back to DEFAULT_PROFILE
        return driver

    def _run(self, driver, monkeypatch, custom=True, patch=True, headless=True):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: custom)
        monkeypatch.setattr(utils, "_custom_chromium_has_patch", lambda pid: patch)
        monkeypatch.setattr(utils, "get_config_headless", lambda: headless)
        utils._apply_screen_size_override(driver)
        return driver

    def test_patched_headless_viewport_deducts_browser_ui(self, monkeypatch):
        driver = self._driver(1920, 1080)
        self._run(driver, monkeypatch, custom=True, patch=True, headless=True)
        assert driver.execute_cdp_cmd.called
        args = driver.execute_cdp_cmd.call_args[0][1]
        from flaresolverr.stealth_profile import BROWSER_UI_HEIGHT_PX, DEFAULT_PROFILE

        assert args["height"] == DEFAULT_PROFILE.avail_height - BROWSER_UI_HEIGHT_PX
        assert args["width"] == DEFAULT_PROFILE.avail_width
        assert args["screenWidth"] == DEFAULT_PROFILE.width
        assert args["screenHeight"] == DEFAULT_PROFILE.height

    def test_patched_headed_is_never_overridden(self, monkeypatch):
        driver = self._driver(1920, 1080)
        self._run(driver, monkeypatch, custom=True, patch=True, headless=False)
        assert not driver.execute_cdp_cmd.called

    def test_legacy_800x600_keeps_full_avail_viewport(self, monkeypatch):
        driver = self._driver(800, 600)
        self._run(driver, monkeypatch, custom=True, patch=False, headless=True)
        assert driver.execute_cdp_cmd.called
        args = driver.execute_cdp_cmd.call_args[0][1]
        from flaresolverr.stealth_profile import DEFAULT_PROFILE

        assert args["height"] == DEFAULT_PROFILE.avail_height

    def test_unpatched_nondefault_screen_untouched(self, monkeypatch):
        driver = self._driver(1920, 1080)
        self._run(driver, monkeypatch, custom=True, patch=False, headless=True)
        assert not driver.execute_cdp_cmd.called

    def test_switch_passing_manifest_gated(self, monkeypatch):
        """Patch 20 switches are passed only when the manifest advertises them."""
        from flaresolverr.stealth_profile import resolve_stealth_profile

        profile, seed = resolve_stealth_profile(10008)
        captured = []

        class FakeOptions:
            def __init__(self):
                self.arguments = []

            def set_capability(self, *a, **k):
                pass

            def add_argument(self, arg):
                self.arguments.append(arg)

            def add_experimental_option(self, *a, **k):
                pass

        monkeypatch.setattr(utils, "ChromeOptions", FakeOptions)
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_custom_chromium_has_patch", lambda pid: pid in ("screen-avail", "screen-geometry"))
        opts = utils._build_chrome_options("standard", profile=profile, seed=seed)
        joined = "\n".join(opts.arguments)
        assert f"--stealth-screen-size={profile.width},{profile.height}" in joined
        assert f"--stealth-screen-avail-pos={profile.avail_left},{profile.avail_top}" in joined

        monkeypatch.setattr(utils, "_custom_chromium_has_patch", lambda pid: pid == "screen-avail")
        opts2 = utils._build_chrome_options("standard", profile=profile, seed=seed)
        joined2 = "\n".join(opts2.arguments)
        assert "--stealth-screen-size" not in joined2
        assert "--stealth-screen-avail-pos" not in joined2
        assert "--stealth-screen-avail-size" in joined2


def _replay_click_positions(plan):
    """Return the absolute pointer positions from a generated click plan."""
    return [(sample.x, sample.y) for sample in plan.samples] + [plan.release_position]


def _patch_extreme_randomness(monkeypatch, direction):
    """Force every randomized component to push in one direction."""
    monkeypatch.setattr(utils.random, "gauss", lambda mu, sigma: direction * 60.0)
    monkeypatch.setattr(
        utils.random,
        "uniform",
        lambda a, b: b if direction > 0 else a,
    )
    monkeypatch.setattr(utils.random, "randint", lambda a, b: b if direction > 0 else a)
    monkeypatch.setattr(utils.random, "choice", lambda seq: seq[0])


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize(
    "rect",
    [
        {"x": 0.0, "y": 0.0, "width": 20.0, "height": 10.0},
        {"x": 780.0, "y": 580.0, "width": 20.0, "height": 20.0},
    ],
)
def test_human_like_click_never_leaves_viewport(monkeypatch, direction, rect):
    # Regression for #235: with randomness forced to push every component
    # (edge starts, tremor, overshoot, hover, press wiggle) out of the
    # viewport, every absolute pointer position must still remain inside it.
    _patch_extreme_randomness(monkeypatch, direction)
    viewport = (800, 600)
    driver, plans = _make_click_driver(viewport=viewport, rect=rect)
    element = MagicMock()

    utils._human_like_click(driver, element)

    assert len(plans) == 1
    positions = _replay_click_positions(plans[0])
    assert positions
    for pos in positions:
        assert 0 <= pos[0] <= viewport[0] - 1, f"x out of bounds: {pos}"
        assert 0 <= pos[1] <= viewport[1] - 1, f"y out of bounds: {pos}"
    stash = driver._flaresolverr_mouse_pos
    assert 0 <= stash[0] <= viewport[0] - 1
    assert 0 <= stash[1] <= viewport[1] - 1


def test_human_like_click_target_stays_inside_element(monkeypatch):
    # The final click target is clamped into the element rectangle even when
    # the gaussian offset would drift outside a small element.
    monkeypatch.setattr(utils.random, "gauss", lambda mu, sigma: 60.0)
    monkeypatch.setattr(utils.random, "uniform", lambda a, b: b)
    monkeypatch.setattr(utils.random, "randint", lambda a, b: b)
    monkeypatch.setattr(utils.random, "choice", lambda seq: seq[0])
    rect = {"x": 300.0, "y": 200.0, "width": 20.0, "height": 10.0}
    driver, plans = _make_click_driver(rect=rect)
    element = MagicMock()

    utils._human_like_click(driver, element)

    assert len(plans) == 1
    press = plans[0].press_position
    assert rect["x"] <= press[0] <= rect["x"] + rect["width"] - 1
    assert rect["y"] <= press[1] <= rect["y"] + rect["height"] - 1


def test_configure_headless_skips_xvfb_for_custom_chromium(monkeypatch):
    """Custom Chromium headless launches with --headless=new and needs no display (issue #255)."""
    calls = []
    monkeypatch.setattr(utils.os, "name", "posix")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
    monkeypatch.setattr(utils, "start_xvfb_display", lambda *_args, **_kwargs: calls.append("xvfb"))
    assert utils._configure_headless() is False
    assert calls == []


def test_configure_headless_starts_xvfb_for_uc_path(monkeypatch):
    calls = []
    monkeypatch.setattr(utils.os, "name", "posix")
    monkeypatch.setattr(utils.sys, "platform", "linux")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.delenv("CHROME_HEADFUL_XVFB", raising=False)
    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
    monkeypatch.setattr(utils, "start_xvfb_display", lambda *_args, **_kwargs: calls.append("xvfb"))
    assert utils._configure_headless() is False
    assert calls == ["xvfb"]


def test_configure_headless_windows_headfull_hides_window_by_default(monkeypatch):
    """HEADLESS=false on Windows hides the window unless HIDE_WINDOW=false (issue #268)."""
    monkeypatch.setattr(utils.os, "name", "nt")
    monkeypatch.setenv("HEADLESS", "false")
    monkeypatch.delenv("HIDE_WINDOW", raising=False)
    assert utils._configure_headless() is True


def test_configure_headless_windows_headfull_hide_window_opt_out(monkeypatch):
    monkeypatch.setattr(utils.os, "name", "nt")
    monkeypatch.setenv("HEADLESS", "false")
    monkeypatch.setenv("HIDE_WINDOW", "false")
    assert utils._configure_headless() is False


def test_configure_headless_windows_headless_always_hidden(monkeypatch):
    monkeypatch.setattr(utils.os, "name", "nt")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.setenv("HIDE_WINDOW", "false")
    assert utils._configure_headless() is True


def test_configure_headless_windows_never_starts_xvfb(monkeypatch):
    calls = []
    monkeypatch.setattr(utils.os, "name", "nt")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.setattr(utils, "start_xvfb_display", lambda *_args, **_kwargs: calls.append("xvfb"))
    utils._configure_headless()
    assert calls == []


def test_configure_headless_headed_never_starts_xvfb(monkeypatch):
    calls = []
    monkeypatch.setattr(utils.os, "name", "posix")
    monkeypatch.setenv("HEADLESS", "false")
    monkeypatch.setattr(utils, "start_xvfb_display", lambda *_args, **_kwargs: calls.append("xvfb"))
    assert utils._configure_headless() is False
    assert calls == []


class _FakeChromeOptions:
    def __init__(self):
        self.arguments = []
        self.binary_location = ""

    def add_argument(self, argument):
        self.arguments.append(argument)

    def set_capability(self, *_args):
        pass


def _run_stock_get_webdriver(monkeypatch, configure_options=None):
    captured = {}
    options = _FakeChromeOptions()
    if configure_options:
        configure_options(options)
    driver = MagicMock()

    def fake_uc_chrome(**kwargs):
        captured.update(kwargs)
        return driver

    monkeypatch.setattr(utils.os, "name", "posix")
    monkeypatch.setattr(utils.sys, "platform", "linux")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
    monkeypatch.setattr(utils, "_build_chrome_options", lambda *_args, **_kwargs: options)
    monkeypatch.setattr(utils, "_configure_headless", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(utils, "_resolve_driver_paths", lambda: ("/fake/chromedriver", 148))
    monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
    monkeypatch.setattr(utils, "_build_chrome_env", lambda: {})
    monkeypatch.setattr(utils.uc, "Chrome", fake_uc_chrome)
    monkeypatch.setattr(utils, "_maybe_normalize_user_agent", lambda *_args: None)
    monkeypatch.setattr(utils, "_maybe_apply_stealth", lambda *_args: None)

    assert utils.get_webdriver() is driver
    return captured, options


def test_stock_linux_headless_uses_headful_xvfb_by_default(monkeypatch):
    monkeypatch.delenv("CHROME_HEADFUL_XVFB", raising=False)

    captured, options = _run_stock_get_webdriver(monkeypatch)

    assert captured["headless"] is False
    assert "--ozone-platform=x11" in options.arguments


def test_stock_linux_headful_xvfb_opt_out_restores_headless(monkeypatch):
    monkeypatch.setenv("CHROME_HEADFUL_XVFB", "false")

    captured, options = _run_stock_get_webdriver(monkeypatch)

    assert captured["headless"] is True
    assert "--ozone-platform=x11" not in options.arguments


def test_stock_linux_headful_xvfb_does_not_override_explicit_ozone_platform(monkeypatch):
    monkeypatch.delenv("CHROME_HEADFUL_XVFB", raising=False)

    captured, options = _run_stock_get_webdriver(monkeypatch, lambda opts: opts.add_argument("--ozone-platform=headless"))

    assert captured["headless"] is False
    assert options.arguments == ["--ozone-platform=headless"]


def test_use_headful_xvfb_platform_and_browser_matrix(monkeypatch):
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.delenv("CHROME_HEADFUL_XVFB", raising=False)
    monkeypatch.setattr(utils.os, "name", "posix")

    monkeypatch.setattr(utils.sys, "platform", "linux")
    assert utils._use_headful_xvfb(custom_chromium=False) is True
    assert utils._use_headful_xvfb(custom_chromium=True) is False

    monkeypatch.setattr(utils.sys, "platform", "freebsd14")
    assert utils._use_headful_xvfb(custom_chromium=False) is True

    monkeypatch.setattr(utils.sys, "platform", "darwin")
    assert utils._use_headful_xvfb(custom_chromium=False) is False

    monkeypatch.setattr(utils.sys, "platform", "linux")
    monkeypatch.setattr(utils.os, "name", "nt")
    assert utils._use_headful_xvfb(custom_chromium=False) is False


def test_configure_headless_macos_stock_does_not_start_xvfb(monkeypatch):
    calls = []
    monkeypatch.setattr(utils.os, "name", "posix")
    monkeypatch.setattr(utils.sys, "platform", "darwin")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
    monkeypatch.setattr(utils, "start_xvfb_display", lambda *_args, **_kwargs: calls.append("xvfb"))

    assert utils._configure_headless() is False
    assert calls == []


def test_stop_xvfb_display_stops_and_clears_singleton(monkeypatch):
    xvfb = MagicMock()
    monkeypatch.setattr(utils, "XVFB_DISPLAY", xvfb)

    utils.stop_xvfb_display()

    xvfb.stop.assert_called_once_with()
    assert utils.XVFB_DISPLAY is None


def test_start_xvfb_display_registers_atexit_cleanup(monkeypatch):
    instances = []
    registrations = []

    class FakeXvfb:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False
            instances.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(utils, "XVFB_DISPLAY", None)
    monkeypatch.setattr(utils, "Xvfb", FakeXvfb)
    monkeypatch.setattr(utils.atexit, "register", lambda func: registrations.append(func))
    monkeypatch.setenv("XVFB_WIDTH", "1280")
    monkeypatch.setenv("XVFB_HEIGHT", "720")

    utils.start_xvfb_display()
    utils.start_xvfb_display()

    assert len(instances) == 1
    assert instances[0].started is True
    assert instances[0].kwargs["width"] == 1280
    assert instances[0].kwargs["height"] == 720
    assert registrations == [utils.stop_xvfb_display]
    assert utils.XVFB_DISPLAY is instances[0]


def test_start_xvfb_display_uses_launch_profile_dimensions(monkeypatch):
    from flaresolverr.stealth_profile import StealthProfile

    instances = []

    class FakeXvfb:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            instances.append(self)

        def start(self):
            pass

    monkeypatch.setattr(utils, "XVFB_DISPLAY", None)
    monkeypatch.setattr(utils, "Xvfb", FakeXvfb)
    monkeypatch.setattr(utils.atexit, "register", lambda _func: None)
    monkeypatch.delenv("XVFB_WIDTH", raising=False)
    monkeypatch.delenv("XVFB_HEIGHT", raising=False)
    monkeypatch.delenv("XVFB_COLORDEPTH", raising=False)
    profile = StealthProfile("test-display", 1440, 900, panel_height=28, cores=4, ram_gb=8)

    utils.start_xvfb_display(profile)

    assert instances[0].kwargs["width"] == 1440
    assert instances[0].kwargs["height"] == 900


def test_configure_headless_passes_launch_profile_to_xvfb(monkeypatch):
    from flaresolverr.stealth_profile import StealthProfile

    calls = []
    profile = StealthProfile("test-display", 1440, 900, panel_height=28, cores=4, ram_gb=8)
    monkeypatch.setattr(utils.os, "name", "posix")
    monkeypatch.setattr(utils.sys, "platform", "linux")
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.delenv("CHROME_HEADFUL_XVFB", raising=False)
    monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
    monkeypatch.setattr(utils, "start_xvfb_display", lambda value=None: calls.append(value))

    assert utils._configure_headless(profile=profile) is False
    assert calls == [profile]
