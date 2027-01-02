import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from flaresolverr import utils
from flaresolverr.dtos import STATUS_ERROR, STATUS_OK, HealthResponse, IndexResponse, V1ResponseBase
from flaresolverr.services.cloudflare import CHALLENGE_PROBE_SCRIPT

pytestmark = pytest.mark.integration

APP_COOKIE_NAME = "fixture_session"
APP_COOKIE_VALUE = "flaresolverr-app-cookie"

ACCESS_DENIED_HTML = b"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Access denied</title></head>
<body>
<div class="cf-error-title"><span class="cf-code-label"><span>Error 1020</span></span></div>
<div id="cf-error-details"><div class="cf-error-overview"><h1>Access denied</h1></div></div>
</body></html>
"""


class _AccessDeniedHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(ACCESS_DENIED_HTML)))
        self.end_headers()
        self.wfile.write(ACCESS_DENIED_HTML)

    def log_message(self, *args):
        pass


def _fs_sid(label: str) -> str:
    """Deterministic canonical standalone-owner session ID for tests."""
    return "local.v1." + hashlib.sha256(label.encode()).hexdigest()[:32]


def _find_obj_by_key(key: str, value: str, _list: list) -> dict | None:
    for obj in _list:
        if obj[key] == value:
            return obj
    return None


def _proxy_reachable(proxy_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        if not parsed.hostname or not parsed.port:
            return False
        with socket.create_connection((parsed.hostname, parsed.port), timeout=2):
            return True
    except OSError:
        return False


def _httpbin_reachable(httpbin_url: str) -> bool:
    try:
        response = requests.get(f"{httpbin_url}/get", timeout=2)
        return response.status_code == 200
    except (requests.RequestException, OSError):
        return False


def _skip_unless_custom_chromium(test_case: unittest.TestCase) -> None:
    """Skip Cloudflare challenge tests on backends that cannot solve them."""
    backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
    if backend != "custom_chromium":
        test_case.skipTest(f"Cloudflare challenge tests skipped on backend '{backend}'")


def _skip_unless_cloudflare_fixture(test_case: unittest.TestCase) -> None:
    if not getattr(test_case, "cloudflare_base_url", ""):
        test_case.skipTest("CLOUDFLARE_FIXTURE_URL is not configured")


class TestFlareSolverr(unittest.TestCase):
    # Proxy URLs for tests - can be overridden via env vars
    # *_check_url: host-side address used only to verify the proxy is up before testing
    # proxy_url / proxy_socks_url: address sent to FlareSolverr (may be a Docker service name)
    proxy_url = os.environ.get("PROXY_HTTP_URL", "http://proxy-http:8888")
    proxy_url_2 = os.environ.get("PROXY_HTTP_URL_2", "http://proxy-http-2:8888")
    proxy_socks_url = os.environ.get("PROXY_SOCKS_URL", "socks5://proxy-socks:1080")
    proxy_http_check_url = os.environ.get("PROXY_HTTP_CHECK_URL", "http://127.0.0.1:8888")
    proxy_http_check_url_2 = os.environ.get("PROXY_HTTP_CHECK_URL_2", "http://127.0.0.1:8889")
    proxy_socks_check_url = os.environ.get("PROXY_SOCKS_CHECK_URL", "socks5://127.0.0.1:1080")
    httpbin_url = os.environ.get("HTTPBIN_URL", "http://127.0.0.1:8080")
    google_url = "https://www.google.com"
    are_you_a_bot_url = "https://deviceandbrowserinfo.com/are_you_a_bot"
    are_you_a_bot_interactions_url = "https://deviceandbrowserinfo.com/are_you_a_bot_interactions"
    post_url = f"{httpbin_url}/post"
    # Stable real-world page for click/eval mechanism tests: the English link
    # id and the title have been unchanged for years (no consent wall).
    wikipedia_url = "https://www.wikipedia.org/"
    # Controlled Cloudflare zone fixture backed by tests/integration/cloudflare_fixture/worker.js.
    # The hostname is intentionally supplied by Actions secrets/local env, not committed.
    cloudflare_base_url = os.environ.get("CLOUDFLARE_FIXTURE_URL", "").rstrip("/")
    cloudflare_url = f"{cloudflare_base_url}/" if cloudflare_base_url else ""
    cloudflare_echo_url = f"{cloudflare_base_url}/echo" if cloudflare_base_url else ""
    cloudflare_cookie_url = f"{cloudflare_base_url}/cookie" if cloudflare_base_url else ""
    cloudflare_url_2 = "https://bt4gprx.com/search?q=2022"
    ddos_guard_url = "https://www.anime-loads.org/"
    powblock_url = "https://api.mangadex.org/manga/5a90308a-8b12-4a4d-9c6d-2487028fe319/feed?offset=0"
    scrapingcourse_cf_url = "https://www.scrapingcourse.com/cloudflare-challenge"
    scrapingcourse_turnstile_url = "https://www.scrapingcourse.com/login/cf-turnstile"
    scrapingcourse_csrf_url = "https://www.scrapingcourse.com/login/csrf"
    turnstile_workers_url = "https://debug.challenges.cloudflare.com/"  # browser-compat.turnstile.workers.dev now 301s here

    base_url = None

    # Docker container names for proxy log verification (set by docker-compose.integration.yml)
    proxy_http_container = "flaresolverr-proxy-http-1"
    proxy_http_2_container = "flaresolverr-proxy-http-2-1"

    @staticmethod
    def _get_docker_log_line_count(container: str) -> int:
        """Return current line count of docker logs for container."""
        try:
            result = subprocess.run(
                ["docker", "logs", container],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return len((result.stdout + result.stderr).splitlines())
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            return 0

    @staticmethod
    def _get_docker_logs_after(container: str, line_count: int) -> str:
        """Return docker logs for container after a given line count."""
        try:
            result = subprocess.run(
                ["docker", "logs", container],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            logs = result.stdout + result.stderr
            lines = logs.splitlines()
            return "\n".join(lines[line_count:])
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            return ""

    @classmethod
    def _assert_request_routed_through_proxy(cls, container: str, line_count: int, hostname: str) -> None:
        """Assert that a request to hostname was routed through the given proxy container."""
        # tinyproxy emits CONNECT log lines when the tunnel closes, not when it
        # opens - Chrome holds HTTPS tunnels alive for a variable time after the
        # page load completes, so on a slow runner the log line can lag the API
        # response by seconds. Poll for up to 20s instead of 5s.
        for _ in range(40):
            logs = cls._get_docker_logs_after(container, line_count)
            if hostname in logs:
                return
            time.sleep(0.5)
        logs = cls._get_docker_logs_after(container, line_count)
        assert hostname in logs, f"Expected request to {hostname} in {container} logs, got:\n{logs}"

    @classmethod
    def _assert_request_not_routed_through_proxy(cls, container: str, line_count: int, hostname: str) -> None:
        """Assert that a request to hostname was NOT routed through the given proxy container."""
        time.sleep(2)
        logs = cls._get_docker_logs_after(container, line_count)
        assert hostname not in logs, f"Expected NO request to {hostname} in {container} logs, but found:\n{logs}"

    @classmethod
    def setUpClass(cls):
        cls.base_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")
        # wait until the server is ready
        for i in range(30):
            try:
                requests.get(f"{cls.base_url}/", timeout=5)
                break
            except requests.exceptions.ConnectionError:
                if i == 29:
                    raise
                time.sleep(1)
        cls.httpbin_reachable = _httpbin_reachable(cls.httpbin_url)

    @classmethod
    def tearDownClass(cls):
        # Destroy any lingering sessions so Chrome processes don't leak.
        try:
            res = requests.post(f"{cls.base_url}/v1", json={"cmd": "sessions.list"}, timeout=10)
            body = res.json()
            for sid in body.get("sessions", []):
                requests.post(f"{cls.base_url}/v1", json={"cmd": "sessions.destroy", "session": sid}, timeout=10)
        except Exception as exc:  # noqa: BLE001 - teardown cleanup must never fail the suite
            print(f"tearDownClass: session cleanup failed: {exc}")

    def _request(self, method: str, path: str, json=None, status=None, timeout=180, params=None):
        url = f"{self.base_url}{path}"
        if method == "GET":
            res = requests.get(url, params=params, timeout=timeout)
        elif method == "POST":
            res = requests.post(url, json=json, timeout=timeout)
        else:
            raise ValueError(f"Unsupported method: {method}")
        if status is not None:
            self.assertEqual(res.status_code, status)
        return res

    def _get_json(self, res):
        return res.json()

    def _assert_challenge_status_ok(self, message: str):
        self.assertIn(message, {"Challenge solved!", "Challenge not detected!", "Turnstile solved!"})

    def _assert_status_ok(self, solution, expected: int = 200):
        # Backends without a ChromeDriver performance log honestly report
        # status=None (never fabricated). SeleniumBase exposes no document
        # evidence at all; Playwright/Camoufox report the real status via
        # native response capture, and Chromium backends via the perf log.
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend == "seleniumbase":
            self.assertIn(solution.status, (expected, None))
        else:
            self.assertEqual(solution.status, expected)

    def _assert_headers_nonempty(self, solution):
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend == "seleniumbase":
            # SeleniumBase's performance log may or may not be active; the
            # value must be an honest container (dict or list), never fabricated.
            self.assertIsInstance(solution.headers, (dict, list))
        else:
            self.assertGreater(len(solution.headers), 0)

    def _skip_on_cloudflare_environment(self, res):
        if res.status_code != 500:
            return
        body = V1ResponseBase(self._get_json(res))
        message = body.message or ""
        if "Timeout after" in message or "Cloudflare hard block" in message:
            self.skipTest(f"Cloudflare target environment failed: {message}")

    def _skip_on_target_outage(self, solution):
        if solution.status is not None and solution.status >= 500:
            self.skipTest(f"Cloudflare fixture returned status {solution.status}")

    def test_wrong_endpoint(self):
        res = self._request("GET", "/wrong", status=404)
        self.assertEqual(res.status_code, 404)

        body = self._get_json(res)
        self.assertEqual("Not found: '/wrong'", body["error"])
        self.assertEqual(404, body["status_code"])

    def test_index_endpoint(self):
        res = self._request("GET", "/")
        self.assertEqual(res.status_code, 200)

        body = IndexResponse(self._get_json(res))
        self.assertEqual("FlareSolverr is ready!", body.msg)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)
        self.assertTrue(
            "Chrome/" in body.userAgent or "Firefox/" in body.userAgent,
            f"Expected Chrome or Firefox UA, got: {body.userAgent}",
        )

    def test_health_endpoint(self):
        res = self._request("GET", "/health")
        self.assertEqual(res.status_code, 200)

        body = HealthResponse(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIsInstance(body.sessionsCount, int)
        self.assertIsInstance(body.activeParallelRequests, int)
        self.assertIsInstance(body.config, dict)
        self.assertIn("logLevel", body.config)
        self.assertIn("headless", body.config)
        self.assertIsNone(body.activeRequests)
        self.assertIsNone(body.sessions)

    def test_health_endpoint_with_details(self):
        res = self._request("GET", "/health", params={"details": "true"})
        self.assertEqual(res.status_code, 200)

        body = HealthResponse(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIsInstance(body.sessionsCount, int)
        self.assertIsInstance(body.activeParallelRequests, int)
        self.assertIsInstance(body.activeRequests, list)
        self.assertIsInstance(body.sessions, list)
        self.assertIsInstance(body.config, dict)

    @pytest.mark.external
    def test_v1_endpoint_wrong_cmd(self):
        res = self._request("POST", "/v1", {"cmd": "request.bad", "url": self.google_url}, status=500)
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertEqual("Error: Request parameter 'cmd' = 'request.bad' is invalid.", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

    @pytest.mark.external
    def test_v1_endpoint_request_get_no_cloudflare(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Google</title>", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_get_are_you_a_bot_reports_result(self):
        _skip_unless_custom_chromium(self)
        if os.environ.get("GITHUB_ACTIONS"):
            self.skipTest("deviceandbrowserinfo flags all automation from CI runner IPs, including stock Chrome")
        res = self._request(
            "POST",
            "/v1",
            {"cmd": "request.get", "url": self.are_you_a_bot_url, "waitInSeconds": 3, "stealth": True},
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.are_you_a_bot_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Bot detection test: verify if your bot is detected</title>", solution.response)
        # Bot detection signals must all be clean
        self.assertRegex(solution.response, re.compile(r'"hasBotUserAgent"\s*:\s*false'))
        self.assertRegex(solution.response, re.compile(r'"isBot"\s*:\s*false'))
        self.assertRegex(solution.response, re.compile(r'"hasWebdriverTrue"\s*:\s*false'))
        self.assertRegex(solution.response, re.compile(r'"hasInconsistentWorkerValues"\s*:\s*false'))
        self.assertIn("You are human!", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_get_are_you_a_bot_interactions_page_content(self):
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend != "custom_chromium":
            self.skipTest("Behavioral action detection requires patched Chromium; skipping on non-custom backends.")
        if os.environ.get("GITHUB_ACTIONS"):
            self.skipTest("deviceandbrowserinfo flags all automation from CI runner IPs, including stock Chrome")
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "url": self.are_you_a_bot_interactions_url,
                "stealth": True,
                "actions": [
                    {"type": "wait", "seconds": 2},
                    {"type": "fill", "selector": "//input[@id='email']", "value": "test@example.com"},
                    {"type": "fill", "selector": "//input[@id='password']", "value": "TestPass@123"},
                    {"type": "click", "selector": "//form[@id='loginForm']//button[@type='submit']"},
                    {"type": "wait_for", "selector": "//*[contains(text(),'You are human!') or contains(text(),'You are a bot!')]"},
                ],
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.are_you_a_bot_interactions_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Bot detection test: verify if your bot is detected</title>", solution.response)
        self.assertIn('id="loginForm"', solution.response)
        # Fingerprint signals should be clean
        self.assertRegex(solution.response, re.compile(r'"hasBotUserAgent"\s*:\s*false'))
        self.assertRegex(solution.response, re.compile(r'"hasWebdriverTrue"\s*:\s*false'))
        self.assertRegex(solution.response, re.compile(r'"hasInconsistentWorkerValues"\s*:\s*false'))
        # With --enable-trusted-synthetic-events C++ patch, CDP actions should not trigger behavioral detection
        self.assertRegex(solution.response, re.compile(r'"suspiciousClientSideBehavior"\s*:\s*false'))
        self.assertRegex(solution.response, re.compile(r'"isBot"\s*:\s*false'))
        self.assertIn("You are human!", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_get_disable_resources(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "disableMedia": True})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Google</title>", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_get_cloudflare_js_1(self):
        _skip_unless_custom_chromium(self)
        _skip_unless_cloudflare_fixture(self)
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.cloudflare_url, "maxTimeout": 120000})
        self._skip_on_cloudflare_environment(res)
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self._skip_on_target_outage(solution)
        self.assertIn(self.cloudflare_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Cloudflare Solver Fixture</title>", solution.response)
        cf_cookie = _find_obj_by_key("name", "cf_clearance", solution.cookies)
        if body.message == "Challenge not detected!" and cf_cookie is None:
            self.skipTest("Cloudflare fixture did not issue a challenge")
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        self.assertIsNotNone(cf_cookie, "Cloudflare cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 30)

    @pytest.mark.external
    def test_v1_endpoint_request_get_cloudflare_js_2(self):
        _skip_unless_custom_chromium(self)
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.cloudflare_url_2, "maxTimeout": 40000}, timeout=60)
        if res.status_code == 500:
            body = V1ResponseBase(self._get_json(res))
            if "Timeout after" in body.message:
                self.skipTest(f"Target site challenge timed out: {body.message}")
            if "Cloudflare hard block" in body.message:
                self.skipTest(f"Target site returned Cloudflare hard-block page: {body.message}")
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)

        # bt4gprx.com can return a Cloudflare hard-block page instead of a challenge
        if body.solution and "Incompatible browser extension or network configuration" in body.solution.response:
            self.skipTest("Target site returned Cloudflare hard-block page (site-specific anti-bot policy).")

        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.cloudflare_url_2, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Download 2022 Torrents - BT4G</title>", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        cf_cookie = _find_obj_by_key("name", "cf_clearance", solution.cookies)
        self.assertIsNotNone(cf_cookie, "Cloudflare cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 30)

    @pytest.mark.external
    def test_v1_endpoint_request_get_ddos_guard_js(self):
        _skip_unless_custom_chromium(self)
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.ddos_guard_url})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.ddos_guard_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertRegex(solution.response, re.compile(r"ANIME-LOADS.ORG -", re.IGNORECASE))
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        cf_cookie = _find_obj_by_key("name", "__ddg1_", solution.cookies)
        self.assertIsNotNone(cf_cookie, "DDOS-Guard cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 10)

    @pytest.mark.external
    def test_v1_endpoint_request_get_powblock(self):
        # MangaDex's edge redirects to a POWBlock proof-of-work page at
        # /edge/challenge. Whether a request is actually challenged depends
        # on MangaDex rollout/IP state (a solved IP is allowed through for a
        # while), so this test only requires the API JSON to come back -
        # never the challenge HTML. The powblock service mines the nonce
        # itself, so no backend skip: the page's own JS refuses to hand a
        # solution to automated browsers anyway.
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.powblock_url})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn("api.mangadex.org", solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertFalse(solution.challenged, "POWBlock challenge page must not be reported as the application response")
        self.assertIn('"result":"ok"', solution.response)
        self.assertNotIn("pbchal", solution.response)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_get_scrapingcourse_cf_challenge(self):
        _skip_unless_custom_chromium(self)
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.scrapingcourse_cf_url, "maxTimeout": 120000}, timeout=190)
        if res.status_code == 500:
            body = V1ResponseBase(self._get_json(res))
            if "Timeout after" in body.message:
                self.skipTest(f"Target site challenge timed out: {body.message}")
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.scrapingcourse_cf_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("Cloudflare Challenge", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        cf_cookie = _find_obj_by_key("name", "cf_clearance", solution.cookies)
        self.assertIsNotNone(cf_cookie, "Cloudflare cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 30)

    @pytest.mark.external
    def test_v1_endpoint_request_get_turnstile_challenge(self):
        _skip_unless_custom_chromium(self)
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "url": self.scrapingcourse_turnstile_url,
                "maxTimeout": 120000,
                "tabs_till_verify": 2,
                "actions": [
                    {"type": "wait", "seconds": 2},
                    {"type": "fill", "selector": "//input[@id='email']", "value": "admin@example.com"},
                    {"type": "fill", "selector": "//input[@id='password']", "value": "password"},
                    {"type": "click", "selector": "//button[@id='submit-button']"},
                    {"type": "wait", "seconds": 3},
                ],
            },
            timeout=190,
        )
        if res.status_code == 500:
            body = V1ResponseBase(self._get_json(res))
            if "Timeout after" in body.message:
                self.skipTest(f"Target site challenge timed out: {body.message}")
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        # After the Turnstile gate passes the site may stay on the login URL
        # or follow its own redirect (e.g. /dashboard) — require on-site.
        self.assertIn("scrapingcourse.com", solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        # After successful login the page should show the success page, not 403
        self.assertNotIn("403", solution.response)
        self.assertNotIn("FORBIDDEN", solution.response)
        self.assertNotIn("Page Expired", solution.response)
        self.assertTrue(
            "Success Page" in solution.response or solution.url.rstrip("/").endswith("/dashboard"),
            f"Expected success page or post-solve dashboard redirect, got url={solution.url}",
        )
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        # Turnstile token was solved by FlareSolverr before form submission
        self.assertTrue(solution.turnstile_token, "Turnstile token should be present after captcha solve")

    @pytest.mark.external
    def test_v1_endpoint_request_get_turnstile_workers(self):
        _skip_unless_custom_chromium(self)
        # Create a session so we can evaluate JS on the loaded page and read
        # the structured testResults JSON instead of scraping HTML.
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_turnstile_workers")})

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "url": self.turnstile_workers_url,
                "maxTimeout": 120000,
                "session": _fs_sid("test_turnstile_workers"),
                # The troubleshooter only enables its copy button once the
                # diagnostic run is finalized (~3s) and the session-persistence
                # POST resolves; wait so copyResults() is past its 'loading' guard.
                "actions": [{"type": "wait", "seconds": 10}],
            },
            timeout=190,
        )
        if res.status_code == 500:
            body = V1ResponseBase(self._get_json(res))
            if "Timeout after" in body.message:
                self.skipTest(f"Target site challenge timed out: {body.message}")
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.turnstile_workers_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)

        # Extract the page's internal testResults JSON via JS evaluation.
        # testResults is scoped inside an IIFE, so it is not directly
        # reachable; the "Copy full results" button's handler reads it from
        # the closure and routes through navigator.clipboard.writeText, which
        # we monkey-patch to capture the JSON string.
        eval_res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.eval",
                "session": _fs_sid("test_turnstile_workers"),
                "script": (
                    # On the current debug.challenges.cloudflare.com harness
                    # everything lives inside an IIFE; the only public trigger
                    # is the copy-full-results-btn click, which routes through
                    # navigator.clipboard.writeText (patched to capture here).
                    # Keep the old window.copyFullResults path for the legacy
                    # browser-compat.turnstile.workers.dev page.
                    "var captured = null;"
                    "navigator.clipboard.writeText = function(text) {"
                    "    captured = text;"
                    "    return Promise.resolve();"
                    "};"
                    "var btn = document.getElementById('copy-full-results-btn');"
                    "if (btn) { btn.click(); }"
                    "else if (typeof window.copyFullResults === 'function') { window.copyFullResults(); }"
                    "return captured;"
                ),
            },
        )
        self.assertEqual(eval_res.status_code, 200)
        eval_body = V1ResponseBase(self._get_json(eval_res))
        self.assertEqual(STATUS_OK, eval_body.status)
        self.assertEqual("Script executed successfully.", eval_body.message)
        self.assertIsNotNone(eval_body.solution.evalResult, "copyFullResults did not produce any output")

        test_results = json.loads(eval_body.solution.evalResult)

        # Persist the full diagnostics payload so failures (and even green
        # runs) can be inspected after the fact; CI uploads it as an artifact.
        diag_path = os.environ.get("FLARESOLVERR_TURNSTILE_DIAG", "/tmp/turnstile_workers_diag.json")
        with open(diag_path, "w") as f:
            json.dump(test_results, f, indent=2, default=str)
        print(f"Turnstile troubleshooter diagnostics written to {diag_path}")
        for t in test_results.get("tests", []):
            print(f"  {t.get('name')}: passed={t.get('passed')} detail={t.get('detail')}")

        # Assert on structured diagnostic data rather than scraping HTML.
        # criticalFailure is null when all checks pass; in an automated browser
        # it is "automated_browser". Sessions load the proxy-management
        # extension (needed for dynamic proxy assignment via chrome.proxy),
        # which the troubleshooter reports as "extension_interference" once the
        # diagnostic run completes — a known, deliberate artifact of the
        # session path; requests without a session load no extension.
        self.assertIn(
            test_results.get("testMetadata", {}).get("criticalFailure"),
            (None, "extension_interference"),
            f"Turnstile troubleshooting page detected a critical failure: {test_results.get('testMetadata', {}).get('criticalFailure')}",
        )

        for test in test_results.get("tests", []):
            # 'Privacy Tools' reports "Graphics Information Appears Fake" and
            # 'Browser Settings' reports "Generic or Software Graphics Renderer"
            # on GPU-less runners where WebGL resolves to in-renderer SwiftShader -
            # identical to stock headless Chromium. Tolerate only those details.
            if test.get("name") in ("Privacy Tools", "Browser Settings") and "Graphics" in str(test.get("detail")):
                continue
            self.assertTrue(
                test.get("passed", False),
                f"Diagnostic test '{test.get('name')}' failed: {test.get('detail')}",
            )

        # Turnstile may or may not have completed depending on timing;
        # only assert token when a challenge was actively solved.
        # The current debug.challenges.cloudflare.com page may not set any
        # cookies, so only check the cookie jar exists (not that it's non-empty).
        self.assertIsNotNone(solution.cookies)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )
        if body.message == "Challenge solved!":
            self.assertTrue(solution.turnstile_token, "Turnstile token should be present after captcha solve")

    def test_v1_endpoint_challenge_probe_shadow_hidden_frame(self):
        """The challenge probe must count frames mounted in closed shadow roots.

        Regression test for the Camoufox managed-challenge failure: the
        Turnstile iframe there lives in a closed shadow root, so
        querySelectorAll('iframe') is empty while window.frames.length is 1.
        Without hiddenFrameCount the probe reported "no markers" and the
        verify click was never attempted.
        """
        session_id = _fs_sid("test_probe_hidden_frame")
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": session_id})
        try:

            def _eval(script):
                res = self._request(
                    "POST",
                    "/v1",
                    {"cmd": "sessions.eval", "session": session_id, "script": script},
                )
                self.assertEqual(res.status_code, 200)
                body = V1ResponseBase(self._get_json(res))
                self.assertEqual(STATUS_OK, body.status)
                return body.solution.evalResult

            baseline = _eval(CHALLENGE_PROBE_SCRIPT)
            self.assertIsInstance(baseline, dict)
            baseline_hidden = baseline.get("hiddenFrameCount", 0)

            # A light-DOM iframe registers in window.frames AND in the DOM —
            # it must not count as hidden.
            _eval(
                "(document.body || document.documentElement)"
                ".appendChild(Object.assign(document.createElement('iframe'), {src: 'about:blank'}));"
                "return window.frames.length;"
            )
            after_dom = _eval(CHALLENGE_PROBE_SCRIPT)
            self.assertEqual(
                baseline_hidden,
                after_dom.get("hiddenFrameCount"),
                f"light-DOM iframe counted as hidden: baseline={baseline} after={after_dom}",
            )

            # An iframe inside a closed shadow root is invisible to
            # querySelectorAll. Whether window.frames counts it is engine- AND
            # version-dependent: Firefox 135 (Camoufox 0.4.x) does; Firefox 156
            # (Camoufox 0.5.x) and Chromium do not — verified live. What must
            # hold regardless: the probe's hiddenFrameCount mirrors the real
            # window.frames vs DOM-frame diff, and the shadow iframe never
            # leaks into the DOM iframe list.
            ua = _eval("return navigator.userAgent;")
            _eval(
                "var host = document.createElement('div');"
                "(document.body || document.documentElement).appendChild(host);"
                "host.attachShadow({mode: 'closed'})"
                ".appendChild(Object.assign(document.createElement('iframe'), {src: 'about:blank'}));"
                "return window.frames.length;"
            )
            # window.frames registers new browsing contexts asynchronously —
            # poll the direct count until it settles before comparing.
            frames_now = -1
            deadline = time.time() + 5
            while time.time() < deadline:
                cur = _eval("return window.frames.length;")
                if cur == frames_now:
                    break
                frames_now = cur
                time.sleep(0.25)
            after_shadow = _eval(CHALLENGE_PROBE_SCRIPT)
            dom_frames = _eval("return document.querySelectorAll('iframe, frame').length;")
            expected_hidden = max(0, frames_now - dom_frames)
            self.assertEqual(
                expected_hidden,
                after_shadow.get("hiddenFrameCount"),
                f"hiddenFrameCount does not mirror the frame diff: frames={frames_now} dom={dom_frames} probe={after_shadow} ua={ua}",
            )
            if expected_hidden > 0:
                self.assertGreater(
                    after_shadow.get("hiddenFrameCount", 0),
                    baseline_hidden,
                    "engine exposed a hidden frame but the probe did not report it",
                )
            # The shadow iframe must not leak into the DOM iframe list.
            self.assertEqual(
                len(after_dom.get("iframeSrcs", [])),
                len(after_shadow.get("iframeSrcs", [])),
            )
        finally:
            self._request("POST", "/v1", {"cmd": "sessions.destroy", "session": session_id})

    @pytest.mark.external
    def test_v1_endpoint_request_get_csrf_login(self):
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "url": self.scrapingcourse_csrf_url,
                "maxTimeout": 120000,
                "actions": [
                    {"type": "wait", "seconds": 2},
                    {"type": "fill", "selector": "//input[@id='email']", "value": "admin@example.com"},
                    {"type": "fill", "selector": "//input[@id='password']", "value": "password"},
                    {"type": "click", "selector": "//button[@id='submit-button']"},
                    {"type": "wait", "seconds": 3},
                ],
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        # Real form submission should not hit Laravel 419 Page Expired
        self.assertNotIn("Page Expired", solution.response)
        self.assertNotIn("419", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    # todo: test Cmd 'request.get' should return fail with Cloudflare CAPTCHA

    def test_v1_endpoint_request_get_cloudflare_blocked(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _AccessDeniedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            blocked_url = f"http://127.0.0.1:{server.server_port}/blocked"
            res = self._request("POST", "/v1", {"cmd": "request.get", "url": blocked_url}, status=500)
            self.assertEqual(res.status_code, 500)

            body = V1ResponseBase(self._get_json(res))
            self.assertEqual(STATUS_ERROR, body.status)
            self.assertEqual(
                "Error: Error solving the challenge. Cloudflare has blocked this request. Probably your IP is banned for this site, check in your web browser.",
                body.message,
            )
            self.assertGreater(body.startTimestamp, 10000)
            self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
            self.assertEqual(utils.get_flaresolverr_version(), body.version)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @pytest.mark.external
    def test_v1_endpoint_request_get_cookies_param(self):
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "url": self.google_url,
                "cookies": [{"name": "testcookie1", "value": "testvalue1"}, {"name": "testcookie2", "value": "testvalue2"}],
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>Google</title>", solution.response)
        self.assertGreater(len(solution.cookies), 1)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        user_cookie1 = _find_obj_by_key("name", "testcookie1", solution.cookies)
        self.assertIsNotNone(user_cookie1, "User cookie 1 not found")
        self.assertEqual("testvalue1", user_cookie1["value"])

        user_cookie2 = _find_obj_by_key("name", "testcookie2", solution.cookies)
        self.assertIsNotNone(user_cookie2, "User cookie 2 not found")
        self.assertEqual("testvalue2", user_cookie2["value"])

    @pytest.mark.external
    def test_v1_endpoint_request_get_returnOnlyCookies_param(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "returnOnlyCookies": True})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self.assertIsNone(solution.headers)
        self.assertIsNone(solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.proxy
    def test_v1_endpoint_request_get_proxy_http_param(self):
        if not _proxy_reachable(self.proxy_http_check_url):
            self.skipTest(f"Proxy not reachable: {self.proxy_http_check_url}")
        """
        To configure TinyProxy in local:
           * sudo vim /etc/tinyproxy/tinyproxy.conf
              * edit => LogFile "/tmp/tinyproxy.log"
              * edit => Syslog Off
           * sudo tinyproxy -d
           * sudo tail -f /tmp/tinyproxy.log
        """
        hostname = urllib.parse.urlparse(self.google_url).hostname or self.google_url
        lines_before = self._get_docker_log_line_count(self.proxy_http_container)
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "proxy": {"url": self.proxy_url}})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        # Google may serve a reCAPTCHA/interstitial to the proxy exit IP; accept
        # any Google-domain title instead of requiring the clean homepage title.
        self.assertRegex(solution.response, re.compile(r"<title>.*(?:Google|google\.com).*</title>", re.DOTALL))
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )
        self._assert_request_routed_through_proxy(self.proxy_http_container, lines_before, hostname)

    @pytest.mark.proxy
    def test_v1_endpoint_request_get_proxy_http_param_with_credentials(self):
        if not _proxy_reachable(self.proxy_http_check_url):
            self.skipTest(f"Proxy not reachable: {self.proxy_http_check_url}")
        """
        To configure TinyProxy in local:
           * sudo vim /etc/tinyproxy/tinyproxy.conf
              * edit => LogFile "/tmp/tinyproxy.log"
              * edit => Syslog Off
              * add => BasicAuth testuser testpass
           * sudo tinyproxy -d
           * sudo tail -f /tmp/tinyproxy.log
        """
        hostname = urllib.parse.urlparse(self.google_url).hostname or self.google_url
        lines_before = self._get_docker_log_line_count(self.proxy_http_container)
        res = self._request(
            "POST", "/v1", {"cmd": "request.get", "url": self.google_url, "proxy": {"url": self.proxy_url, "username": "testuser", "password": "testpass"}}
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        # Google may serve a reCAPTCHA/interstitial to the proxy exit IP; accept
        # any Google-domain title instead of requiring the clean homepage title.
        self.assertRegex(solution.response, re.compile(r"<title>.*(?:Google|google\.com).*</title>", re.DOTALL))
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )
        self._assert_request_routed_through_proxy(self.proxy_http_container, lines_before, hostname)

    @pytest.mark.proxy
    def test_v1_endpoint_request_get_proxy_socks_param(self):
        if not _proxy_reachable(self.proxy_socks_check_url):
            self.skipTest(f"Proxy not reachable: {self.proxy_socks_check_url}")
        """
        To configure Dante in local:
           * https://linuxhint.com/set-up-a-socks5-proxy-on-ubuntu-with-dante/
           * sudo vim /etc/sockd.conf
           * sudo systemctl restart sockd.service
           * curl --socks5 socks5://127.0.0.1:1080 https://www.google.com
        """
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "proxy": {"url": self.proxy_socks_url}})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        # Google may serve a reCAPTCHA/interstitial to the proxy exit IP; accept
        # any Google-domain title instead of requiring the clean homepage title.
        self.assertRegex(solution.response, re.compile(r"<title>.*(?:Google|google\.com).*</title>", re.DOTALL))
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    def test_v1_endpoint_request_get_proxy_wrong_param(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "proxy": {"url": "http://127.0.0.1:43210"}}, status=500)
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        # Either way the invariant is fail-closed with a clear error, never a
        # silent direct fallback. Backends without the proxy-manager extension
        # refuse proxied drivers at creation (WebRTC protection), before the
        # reachability probe ever runs.
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend in ("seleniumbase", "playwright", "camoufox"):
            self.assertIn("does not support it", body.message)
        else:
            self.assertIn("Error: Error solving the challenge. Proxy 127.0.0.1:43210 is not reachable", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

    @pytest.mark.external
    def test_v1_endpoint_request_get_fail_timeout(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "maxTimeout": 10}, status=500)
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertEqual("Error: Error solving the challenge. Timeout after 0.01 seconds.", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

    def test_v1_endpoint_request_get_fail_bad_domain(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": "https://www.google.combad"}, status=500)
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        dns_failures = ("ERR_NAME_NOT_RESOLVED", "NS_ERROR_UNKNOWN_HOST", "net::ERR_FAILED")
        self.assertTrue(
            any(marker in body.message for marker in dns_failures),
            f"Expected one of {dns_failures} in message, got: {body.message}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_get_deprecated_param(self):
        res = self._request("POST", "/v1", {"cmd": "request.get", "url": self.google_url, "userAgent": "Test User-Agent"})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)

    def test_v1_endpoint_request_post_no_cloudflare(self):
        if not self.httpbin_reachable:
            self.skipTest("httpbin is not reachable (start go-httpbin on 127.0.0.1:8080)")
        res = self._request("POST", "/v1", {"cmd": "request.post", "url": self.post_url, "postData": "param1=value1&param2=value2"})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self.assertIn(self.post_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        # go-httpbin can return scalar or array form values; accept field names loosely.
        self.assertIn("param1", solution.response)
        self.assertIn("value1", solution.response)
        self.assertIn("param2", solution.response)
        self.assertIn("value2", solution.response)
        self.assertEqual(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    @pytest.mark.external
    def test_v1_endpoint_request_post_cloudflare(self):
        _skip_unless_custom_chromium(self)
        _skip_unless_cloudflare_fixture(self)
        res = self._request(
            "POST",
            "/v1",
            {"cmd": "request.post", "url": self.cloudflare_url, "postData": "param1=value1&param2=value2", "maxTimeout": 120000},
        )
        self._skip_on_cloudflare_environment(res)
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)
        self.assertGreater(body.startTimestamp, 10000)
        self.assertGreaterEqual(body.endTimestamp, body.startTimestamp)
        self.assertEqual(utils.get_flaresolverr_version(), body.version)

        solution = body.solution
        self._skip_on_target_outage(solution)
        self.assertIn(self.cloudflare_url, solution.url)
        if solution.status == 200 and "<title>Cloudflare Solver Fixture</title>" in solution.response:
            self.skipTest("Cloudflare replayed the challenged form POST as GET; POST clearance path not exercised.")
        # The fixture rejects POSTs outright; the real document status is 405.
        self._assert_status_ok(solution, 405)
        self._assert_headers_nonempty(solution)
        self.assertIn("<title>405 Not Allowed</title>", solution.response)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

        # Cloudflare can answer the POST outright with a bare 405 and never
        # issue a clearance cookie - the solve path then was not exercised, so
        # report it as a skip rather than silently passing without coverage.
        if len(solution.cookies) == 0:
            self.skipTest("Cloudflare answered the POST without issuing cookies; clearance path not exercised.")
        cf_cookie = _find_obj_by_key("name", "cf_clearance", solution.cookies)
        self.assertIsNotNone(cf_cookie, "Cloudflare cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 30)

    def test_v1_endpoint_request_post_cloudflare_echo(self):
        _skip_unless_custom_chromium(self)
        _skip_unless_cloudflare_fixture(self)
        post_body = "fixture=post-echo&value=42"
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.post",
                "url": self.cloudflare_echo_url,
                "postData": post_body,
                "maxTimeout": 120000,
            },
        )
        self._skip_on_cloudflare_environment(res)
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)

        solution = body.solution
        self._skip_on_target_outage(solution)
        self.assertIn(self.cloudflare_echo_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertNotEqual(solution.challenged, True)

        echo = json.loads(solution.response)
        self.assertEqual("flaresolverr-controlled-cloudflare-target", echo["fixture"])
        if echo["method"] == "GET":
            self.skipTest("Cloudflare replayed the challenged form POST as GET; POST clearance path not exercised.")
        self.assertEqual("POST", echo["method"])
        self.assertEqual("/echo", echo["path"])
        self.assertEqual(post_body, echo["body"])
        self.assertEqual(len(post_body), echo["bodyLength"])
        self.assertEqual("application/x-www-form-urlencoded", echo["contentType"])
        self.assertTrue(echo["cookies"]["cfClearance"])

        cf_cookie = _find_obj_by_key("name", "cf_clearance", solution.cookies)
        if body.message == "Challenge not detected!" and cf_cookie is None:
            self.skipTest("Cloudflare fixture did not issue a challenge")
        self.assertIsNotNone(cf_cookie, "Cloudflare cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 30)

    @pytest.mark.external
    def test_v1_endpoint_request_post_fail_no_post_data(self):
        res = self._request("POST", "/v1", {"cmd": "request.post", "url": self.google_url}, status=500)
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertIn("Request parameter 'postData' or 'postDataRaw' is mandatory in 'request.post' command", body.message)

    @pytest.mark.external
    def test_v1_endpoint_request_post_deprecated_param(self):
        res = self._request(
            "POST", "/v1", {"cmd": "request.post", "url": self.google_url, "postData": "param1=value1&param2=value2", "userAgent": "Test User-Agent"}
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)

    def test_v1_endpoint_request_post_raw_json_no_cloudflare(self):
        if not self.httpbin_reachable:
            self.skipTest("httpbin is not reachable (start go-httpbin on 127.0.0.1:8080)")
        # Raw POST via XHR is unreliable in Camoufox (Firefox-based)
        backend = os.environ.get("DRIVER_BACKEND", "").strip().lower()
        if backend == "camoufox":
            self.skipTest("Raw POST via XHR is unreliable in Camoufox")
        raw_body = '{"key": "value", "num": 42}'
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.post",
                "url": self.post_url,
                "postDataRaw": raw_body,
                "postDataContentType": "application/json",
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Challenge not detected!", body.message)

        solution = body.solution
        self.assertIn(self.post_url, solution.url)
        self._assert_status_ok(solution)
        self.assertIn('"key": "value"', solution.response)
        self.assertIn('"num": 42', solution.response)
        self.assertIn('"Content-Type":', solution.response)
        self.assertIn('"application/json"', solution.response)

    @pytest.mark.external
    def test_v1_endpoint_request_post_raw_fail_no_body(self):
        res = self._request("POST", "/v1", {"cmd": "request.post", "url": self.google_url}, status=500)
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertIn("Request parameter 'postData' or 'postDataRaw' is mandatory in 'request.post' command", body.message)

    @pytest.mark.external
    def test_v1_endpoint_request_post_raw_fail_both_bodies(self):
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.post",
                "url": self.google_url,
                "postData": "a=b",
                "postDataRaw": "{}",
            },
            status=500,
        )
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertIn("Cannot use both 'postData' and 'postDataRaw' in the same request", body.message)

    def test_v1_endpoint_sessions_create_without_session(self):
        res = self._request("POST", "/v1", {"cmd": "sessions.create"})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Session created successfully.", body.message)
        self.assertIsNotNone(body.session)

    def test_v1_endpoint_sessions_create_with_session(self):
        res = self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_create_session")})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Session created successfully.", body.message)
        self.assertEqual(body.session, _fs_sid("test_create_session"))

    @pytest.mark.proxy
    def test_v1_endpoint_sessions_create_proxy_http_param(self):
        if not _proxy_reachable(self.proxy_http_check_url):
            self.skipTest(f"Proxy not reachable: {self.proxy_http_check_url}")
        res = self._request("POST", "/v1", {"cmd": "sessions.create", "proxy": {"url": self.proxy_url}})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Session created successfully.", body.message)
        self.assertIsNotNone(body.session)

    def test_v1_endpoint_sessions_list(self):
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_list_sessions")})
        res = self._request("POST", "/v1", {"cmd": "sessions.list"})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("", body.message)
        self.assertGreaterEqual(len(body.sessions), 1)
        self.assertIn(_fs_sid("test_list_sessions"), body.sessions)

    def test_v1_endpoint_sessions_destroy_existing_session(self):
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_destroy_sessions")})
        res = self._request("POST", "/v1", {"cmd": "sessions.destroy", "session": _fs_sid("test_destroy_sessions")})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("The session has been removed.", body.message)

    def test_v1_endpoint_sessions_destroy_non_existing_session(self):
        res = self._request("POST", "/v1", {"cmd": "sessions.destroy", "session": _fs_sid("non_existing_session_name")}, status=404)
        self.assertEqual(res.status_code, 404)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertEqual("Error: The session doesn't exist.", body.message)

    @pytest.mark.external
    def test_v1_endpoint_request_get_with_session(self):
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_request_sessions")})
        res = self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_request_sessions"), "url": self.google_url})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)

    def test_v1_endpoint_sessions_cleanup_idle_timeout(self):
        self._request(
            "POST",
            "/v1",
            {"cmd": "sessions.create", "session": _fs_sid("test_cleanup_idle"), "sessionIdleTimeout": 0},
        )
        res = self._request("POST", "/v1", {"cmd": "sessions.cleanup"})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        # With a 0s timeout the background reaper can win the race and destroy
        # the session before this explicit cleanup call; either way it must
        # be gone now.
        self.assertIsInstance(body.sessions, list)

        res = self._request("POST", "/v1", {"cmd": "sessions.list"})
        body = V1ResponseBase(self._get_json(res))
        self.assertNotIn(_fs_sid("test_cleanup_idle"), body.sessions)

    def test_v1_endpoint_sessions_cleanup_max_runtime(self):
        self._request(
            "POST",
            "/v1",
            {"cmd": "sessions.create", "session": _fs_sid("test_cleanup_runtime"), "sessionMaxRuntime": 0},
        )
        res = self._request("POST", "/v1", {"cmd": "sessions.cleanup"})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIsInstance(body.sessions, list)

        res = self._request("POST", "/v1", {"cmd": "sessions.list"})
        body = V1ResponseBase(self._get_json(res))
        self.assertNotIn(_fs_sid("test_cleanup_runtime"), body.sessions)

    # ---- Session interaction commands ----

    @pytest.mark.external
    def test_v1_endpoint_sessions_get(self):
        """sessions.get returns current URL, title, cookies, response, userAgent."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_get_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_get_session"), "url": self.google_url})

        res = self._request("POST", "/v1", {"cmd": "sessions.get", "session": _fs_sid("test_get_session")})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Session info retrieved successfully.", body.message)

        solution = body.solution
        self.assertIn(self.google_url, solution.url)
        self.assertIn("Google", solution.title)
        self.assertIn("<title>Google</title>", solution.response)
        self.assertGreater(len(solution.cookies), 0)
        self.assertTrue(
            "Chrome/" in solution.userAgent or "Firefox/" in solution.userAgent,
            f"Expected Chrome or Firefox UA, got: {solution.userAgent}",
        )

    def test_v1_endpoint_sessions_get_missing_session(self):
        res = self._request("POST", "/v1", {"cmd": "sessions.get", "session": _fs_sid("missing_session")}, status=404)
        self.assertEqual(res.status_code, 404)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertEqual("Error: The session doesn't exist.", body.message)

    @pytest.mark.external
    def test_v1_endpoint_sessions_eval(self):
        """sessions.eval executes JS and returns the result."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_eval_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_eval_session"), "url": self.google_url})

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.eval",
                "session": _fs_sid("test_eval_session"),
                "script": "return document.title",
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Script executed successfully.", body.message)
        self.assertIn("Google", body.solution.evalResult)
        self.assertGreater(len(body.solution.cookies), 0)

    def test_v1_endpoint_sessions_eval_missing_script(self):
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_eval_no_script")})
        res = self._request(
            "POST",
            "/v1",
            {"cmd": "sessions.eval", "session": _fs_sid("test_eval_no_script")},
            status=500,
        )
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertIn("'script' is mandatory", body.message)

    @pytest.mark.external
    def test_v1_endpoint_sessions_network(self):
        """sessions.network returns performance log entries when supported."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_network_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_network_session"), "url": self.google_url})

        # request.get drains the performance log for its own evidence capture,
        # so generate fresh traffic via an in-page same-origin fetch instead.
        self._request(
            "POST",
            "/v1",
            {"cmd": "sessions.fetch", "session": _fs_sid("test_network_session"), "url": "/", "method": "GET"},
        )

        res = self._request("POST", "/v1", {"cmd": "sessions.network", "session": _fs_sid("test_network_session")})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIn("network log entries", body.message)
        self.assertIsInstance(body.solution.networkLogs, list)
        # Performance logs are a ChromeDriver feature; custom_chromium/Playwright/Camoufox return an empty list gracefully
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend in ("playwright", "camoufox", "custom_chromium", "seleniumbase"):
            return
        self.assertGreater(len(body.solution.networkLogs), 0)
        # At least one Network.requestWillBeSent entry should exist
        methods = {e.get("method") for e in body.solution.networkLogs}
        self.assertIn("Network.requestWillBeSent", methods)

    def test_v1_endpoint_sessions_fetch_cloudflare_clearance_reuse(self):
        """Clearance and application cookies must persist into same-origin fetches."""
        _skip_unless_custom_chromium(self)
        _skip_unless_cloudflare_fixture(self)
        session_id = _fs_sid("test_cf_clearance_reuse")
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": session_id})

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "session": session_id,
                "url": self.cloudflare_cookie_url,
                "maxTimeout": 120000,
            },
        )
        self._skip_on_cloudflare_environment(res)
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self._assert_challenge_status_ok(body.message)

        solution = body.solution
        self._skip_on_target_outage(solution)
        self.assertIn(self.cloudflare_cookie_url, solution.url)
        self._assert_status_ok(solution)
        self._assert_headers_nonempty(solution)
        self.assertIn(APP_COOKIE_NAME, solution.response)

        cf_cookie = _find_obj_by_key("name", "cf_clearance", solution.cookies)
        if body.message == "Challenge not detected!" and cf_cookie is None:
            self.skipTest("Cloudflare fixture did not issue a challenge")
        self.assertIsNotNone(cf_cookie, "Cloudflare cookie not found")
        self.assertGreater(len(cf_cookie["value"]), 30)

        app_cookie = _find_obj_by_key("name", APP_COOKIE_NAME, solution.cookies)
        self.assertIsNotNone(app_cookie, "Fixture application cookie not found")
        self.assertEqual(APP_COOKIE_VALUE, app_cookie["value"])

        fetch_res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.fetch",
                "session": session_id,
                "url": "/echo?from=session",
                "method": "POST",
                "headers": [
                    {"name": "Content-Type", "value": "application/x-www-form-urlencoded"},
                    {"name": "X-FlareSolverr-Fixture", "value": "post-clearance"},
                ],
                "body": "fixture=session-fetch&clearance=reuse",
                "timeoutMs": 30000,
            },
        )
        self.assertEqual(fetch_res.status_code, 200)

        fetch_body = V1ResponseBase(self._get_json(fetch_res))
        self.assertEqual(STATUS_OK, fetch_body.status)
        self.assertEqual("Fetch executed successfully.", fetch_body.message)

        fetch_solution = fetch_body.solution
        self.assertEqual(fetch_solution.status, 200)
        self.assertIs(fetch_solution.challenged, False)
        self.assertIn("/echo?from=session", fetch_solution.evalResult["url"])

        echo = json.loads(fetch_solution.response)
        self.assertEqual("flaresolverr-controlled-cloudflare-target", echo["fixture"])
        self.assertEqual("POST", echo["method"])
        self.assertEqual("/echo", echo["path"])
        self.assertEqual("?from=session", echo["search"])
        self.assertEqual("fixture=session-fetch&clearance=reuse", echo["body"])
        self.assertEqual("application/x-www-form-urlencoded", echo["contentType"])
        self.assertEqual("post-clearance", echo["headers"]["xFlaresolverrFixture"])
        self.assertTrue(echo["cookies"]["cfClearance"])
        self.assertTrue(echo["cookies"]["fixtureSession"])

    def test_v1_endpoint_sessions_click(self):
        """sessions.click clicks an element by XPath."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_click_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_click_session"), "url": self.wikipedia_url}, status=200)

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.click",
                "session": _fs_sid("test_click_session"),
                "selector": "//a[@id='js-link-box-en']",
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Element clicked successfully.", body.message)
        self.assertIsNotNone(body.solution.url)

    def test_v1_endpoint_sessions_click_missing_element(self):
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_click_missing")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_click_missing"), "url": self.wikipedia_url}, status=200)

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.click",
                "session": _fs_sid("test_click_missing"),
                "selector": "//span[@id='nonexistent-span-12345']",
            },
            status=500,
        )
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertIn("Error clicking element", body.message)

    def test_v1_endpoint_sessions_action(self):
        """sessions.action executes a list of browser actions."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_action_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_action_session"), "url": self.wikipedia_url}, status=200)

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.action",
                "session": _fs_sid("test_action_session"),
                "actions": [
                    {"type": "wait", "seconds": 1},
                    {"type": "click", "selector": "//a[@id='js-link-box-en']"},
                    {"type": "wait", "seconds": 1},
                ],
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Actions executed successfully.", body.message)
        self.assertIsNotNone(body.solution.url)

    def test_v1_endpoint_sessions_action_missing_actions(self):
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_action_missing")})
        res = self._request(
            "POST",
            "/v1",
            {"cmd": "sessions.action", "session": _fs_sid("test_action_missing")},
            status=500,
        )
        self.assertEqual(res.status_code, 500)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_ERROR, body.status)
        self.assertIn("'actions' is mandatory", body.message)

    def test_v1_endpoint_sessions_action_eval(self):
        """sessions.action eval action returns JS result in evalResult."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_eval_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_eval_session"), "url": self.wikipedia_url}, status=200)

        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "sessions.action",
                "session": _fs_sid("test_eval_session"),
                "actions": [
                    {"type": "eval", "script": "return document.title"},
                ],
            },
        )
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIn("Wikipedia", body.solution.evalResult)

    @pytest.mark.external
    def test_v1_endpoint_sessions_screenshot(self):
        """sessions.screenshot returns a base64 PNG."""
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_screenshot_session")})
        self._request("POST", "/v1", {"cmd": "request.get", "session": _fs_sid("test_screenshot_session"), "url": self.google_url})

        res = self._request("POST", "/v1", {"cmd": "sessions.screenshot", "session": _fs_sid("test_screenshot_session")})
        self.assertEqual(res.status_code, 200)

        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertEqual("Screenshot captured successfully.", body.message)
        self.assertIsNotNone(body.solution.screenshot)
        self.assertGreater(len(body.solution.screenshot), 100)
        self.assertIn(self.google_url, body.solution.url)

    @pytest.mark.proxy
    def test_v1_endpoint_session_dynamic_proxy_switch(self):
        """Dynamic proxy switching and clearing on a reused session."""
        if not _proxy_reachable(self.proxy_http_check_url):
            self.skipTest(f"Proxy not reachable: {self.proxy_http_check_url}")
        if not _proxy_reachable(self.proxy_http_check_url_2):
            self.skipTest(f"Proxy 2 not reachable: {self.proxy_http_check_url_2}")

        hostname = urllib.parse.urlparse(self.google_url).hostname or self.google_url

        # Create a session without any proxy
        self._request("POST", "/v1", {"cmd": "sessions.create", "session": _fs_sid("test_dynamic_proxy")})

        def assert_one_session():
            list_res = self._request("POST", "/v1", {"cmd": "sessions.list"})
            list_body = self._get_json(list_res)
            self.assertEqual(len(list_body["sessions"]), 1)

        assert_one_session()

        # Step 1: request through proxy A
        lines_a_1 = self._get_docker_log_line_count(self.proxy_http_container)
        lines_a_2 = self._get_docker_log_line_count(self.proxy_http_2_container)
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "session": _fs_sid("test_dynamic_proxy"),
                "url": self.google_url,
                "proxy": {"url": self.proxy_url},
            },
        )
        self.assertEqual(res.status_code, 200)
        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIn(self.google_url, body.solution.url)
        assert_one_session()
        self._assert_request_routed_through_proxy(self.proxy_http_container, lines_a_1, hostname)
        self._assert_request_not_routed_through_proxy(self.proxy_http_2_container, lines_a_2, hostname)

        # Step 2: switch to proxy B (different endpoint)
        lines_b_1 = self._get_docker_log_line_count(self.proxy_http_container)
        lines_b_2 = self._get_docker_log_line_count(self.proxy_http_2_container)
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "session": _fs_sid("test_dynamic_proxy"),
                "url": self.google_url,
                "proxy": {"url": self.proxy_url_2},
            },
        )
        self.assertEqual(res.status_code, 200)
        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIn(self.google_url, body.solution.url)
        assert_one_session()
        self._assert_request_routed_through_proxy(self.proxy_http_2_container, lines_b_2, hostname)
        self._assert_request_not_routed_through_proxy(self.proxy_http_container, lines_b_1, hostname)

        # Step 3: clear proxy (explicit empty) and request directly
        lines_c_1 = self._get_docker_log_line_count(self.proxy_http_container)
        lines_c_2 = self._get_docker_log_line_count(self.proxy_http_2_container)
        res = self._request(
            "POST",
            "/v1",
            {
                "cmd": "request.get",
                "session": _fs_sid("test_dynamic_proxy"),
                "url": self.google_url,
                "proxy": {"url": ""},
            },
        )
        self.assertEqual(res.status_code, 200)
        body = V1ResponseBase(self._get_json(res))
        self.assertEqual(STATUS_OK, body.status)
        self.assertIn(self.google_url, body.solution.url)
        assert_one_session()
        self._assert_request_not_routed_through_proxy(self.proxy_http_container, lines_c_1, hostname)
        self._assert_request_not_routed_through_proxy(self.proxy_http_2_container, lines_c_2, hostname)
