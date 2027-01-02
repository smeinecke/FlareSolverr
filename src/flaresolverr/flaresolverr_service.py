import json
import logging

logger = logging.getLogger(__name__)
import os
import platform
import random
import re
import subprocess  # nosec B404
import sys
import threading
import time
from datetime import timedelta
from html import escape
from typing import Any, cast
from urllib.parse import parse_qsl, quote, urljoin, urlparse, urlunparse

from func_timeout import FunctionTimedOut, func_timeout
from selenium.common import InvalidCookieDomainException
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.common.by import By

from flaresolverr import session_routing, sessions, utils
from flaresolverr.backends.browser_context import BrowserContext, get_browser_context
from flaresolverr.captcha_solvers import SOLVER_MANAGER, get_available_solvers, get_config_captcha_solver
from flaresolverr.download_capture import BrowserDownloadCapture, CapturedDownload, encode_captured_download, remember_user_download_behavior
from flaresolverr.dtos import (
    STATUS_ERROR,
    STATUS_OK,
    ChallengeError,
    ChallengeResolutionResultT,
    ChallengeResolutionT,
    HealthResponse,
    IndexResponse,
    V1RequestBase,
    V1ResponseBase,
)
from flaresolverr.services import SERVICE_MANAGER
from flaresolverr.services.cloudflare import CloudflareService
from flaresolverr.services.datadome import looks_like_datadome_response
from flaresolverr.sessions import SessionLimitExceededError, SessionNotFoundError, SessionsStorage
from flaresolverr.turnstile_click import click_turnstile, get_turnstile_response, reset_turnstile, wait_for_turnstile
from flaresolverr.utils import _human_like_click, _random_delay

SESSION_COMMANDS_REQUIRING_SESSION = {
    "sessions.destroy",
    "sessions.eval",
    "sessions.get",
    "sessions.network",
    "sessions.click",
    "sessions.action",
    "sessions.screenshot",
    "sessions.clear",
    "sessions.cdp",
    "sessions.fetch",
}


ACCESS_DENIED_TITLES = [
    # Cloudflare
    "Access denied",
    # Cloudflare http://bitturk.net/ Firefox
    "Attention Required! | Cloudflare",
]
ACCESS_DENIED_SELECTORS = [
    # Cloudflare
    "div.cf-error-title span.cf-code-label span",
    # Cloudflare http://bitturk.net/ Firefox
    "#cf-error-details div.cf-error-overview h1",
]

TURNSTILE_SELECTORS = ["input[name='cf-turnstile-response']"]
TURNSTILE_WAIT_TIMEOUT_SECONDS = 10
TURNSTILE_RENDER_TIMEOUT = 30
TURNSTILE_AUTO_PASS_WAIT = 3
TURNSTILE_RESULT_WAIT = 12
TURNSTILE_MAX_CLICK_ATTEMPTS = 5

BLOCK_MEDIA_URL_PATTERNS = [
    # Images
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.bmp",
    "*.svg",
    "*.ico",
    "*.PNG",
    "*.JPG",
    "*.JPEG",
    "*.GIF",
    "*.WEBP",
    "*.BMP",
    "*.SVG",
    "*.ICO",
    "*.tiff",
    "*.tif",
    "*.jpe",
    "*.apng",
    "*.avif",
    "*.heic",
    "*.heif",
    "*.TIFF",
    "*.TIF",
    "*.JPE",
    "*.APNG",
    "*.AVIF",
    "*.HEIC",
    "*.HEIF",
    # Stylesheets
    "*.css",
    "*.CSS",
    # Fonts
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.otf",
    "*.eot",
    "*.WOFF",
    "*.WOFF2",
    "*.TTF",
    "*.OTF",
    "*.EOT",
]

SESSIONS_STORAGE = SessionsStorage()
_NET_ERROR_CODE_RE = re.compile(r"\bERR_[A-Z0-9_]+\b")
_MAX_PARALLEL_REQUESTS = utils.get_config_max_parallel_requests()
_PARALLEL_REQUESTS_SEMAPHORE = threading.Semaphore(_MAX_PARALLEL_REQUESTS) if _MAX_PARALLEL_REQUESTS else None

_active_requests: list[dict[str, Any]] = []
_active_requests_lock = threading.Lock()


def test_browser_installation() -> None:
    logger.info("Testing web browser installation...")
    logger.info("Platform: " + platform.platform())

    utils._cleanup_orphaned_temp_dirs()
    utils.check_disk_space()

    chrome_exe_path = utils.get_chrome_exe_path()
    if chrome_exe_path is None:
        logger.error("Chrome / Chromium web browser not installed!")
        sys.exit(1)
    else:
        logger.info("Chrome / Chromium path: " + chrome_exe_path)

    chrome_major_version = utils.get_chrome_major_version()
    if chrome_major_version == "":
        logger.error("Chrome / Chromium version not detected!")
        sys.exit(1)
    else:
        logger.info("Chrome / Chromium major version: " + chrome_major_version)

    logger.info("Launching web browser...")
    user_agent = utils.get_user_agent()
    logger.info("FlareSolverr User-Agent: " + user_agent)
    logger.info("Test successful!")


def index_endpoint() -> IndexResponse:
    res = IndexResponse({})
    res.msg = "FlareSolverr is ready!"
    res.version = utils.get_flaresolverr_version()
    res.userAgent = utils.get_user_agent()
    return res


def _get_public_config() -> dict[str, Any]:
    """Return a dictionary of non-credential configuration settings."""
    session_max_runtime = utils.get_config_session_max_runtime()
    session_idle_timeout = utils.get_config_session_idle_timeout()
    return {
        "logLevel": os.environ.get("LOG_LEVEL", "info"),
        "logHtml": utils.get_config_log_html(),
        "headless": utils.get_config_headless(),
        "disableMedia": utils.get_config_disable_media(),
        "jsInjectionEnabled": utils.get_config_js_injection_enabled(),
        "disableQuic": utils.get_config_disable_quic(),
        "minimalFingerprint": utils.get_config_minimal_fingerprint(),
        "stealthMode": utils.get_config_stealth_mode(),
        "acceptLanguage": utils.get_config_accept_language(),
        "port": int(os.environ.get("PORT", "8191")),
        "host": os.environ.get("HOST", "0.0.0.0"),  # nosec: B104
        "prometheusEnabled": os.environ.get("PROMETHEUS_ENABLED", "false").lower() == "true",
        "prometheusPort": int(os.environ.get("PROMETHEUS_PORT", "8192")),
        "sessionMaxRuntimeSeconds": int(session_max_runtime.total_seconds()) if session_max_runtime is not None else None,
        "sessionIdleTimeoutSeconds": int(session_idle_timeout.total_seconds()),
        "sessionMaxCount": utils.get_config_session_max_count(),
        "maxParallelRequests": _MAX_PARALLEL_REQUESTS,
        "chromeDisableOptimizations": utils.get_config_chrome_disable_optimizations(),
        "chromeExtraFlags": utils.get_config_chrome_extra_flags(),
        "instanceId": session_routing.get_instance_id(),
        "requireSessionHeader": session_routing.require_session_header_enabled(),
    }


def health_endpoint(details: bool = False) -> HealthResponse:
    res = HealthResponse({})
    res.status = STATUS_OK
    res.sessionsCount = len(SESSIONS_STORAGE.sessions)
    with _active_requests_lock:
        res.activeParallelRequests = len(_active_requests)
    res.maxParallelRequests = _MAX_PARALLEL_REQUESTS
    res.maxSessionCount = utils.get_config_session_max_count()
    session_max_runtime = utils.get_config_session_max_runtime()
    res.sessionMaxRuntime = int(session_max_runtime.total_seconds()) if session_max_runtime is not None else None
    res.sessionIdleTimeout = int(utils.get_config_session_idle_timeout().total_seconds())
    res.version = utils.get_flaresolverr_version()
    res.instanceId = session_routing.get_instance_id()
    res.config = _get_public_config()

    if details:
        now_ms = int(time.time() * 1000)
        with _active_requests_lock:
            res.activeRequests = [
                {
                    "cmd": r.get("cmd"),
                    "url": r.get("url"),
                    "sessionId": r.get("session_id"),
                    "runtimeMs": now_ms - r.get("start_ts", now_ms),
                }
                for r in _active_requests
            ]
        with SESSIONS_STORAGE._lock:
            res.sessions = [
                {
                    "sessionId": s.session_id,
                    "lifetimeSeconds": int(s.lifetime().total_seconds()),
                    "idleTimeSeconds": int(s.idle_time().total_seconds()),
                    "requestCount": s.request_count,
                    "locked": s.lock.locked(),
                    "stealthMode": s.stealth_mode,
                    "enabledServices": s.enabled_services,
                    "hasProxy": s.proxy is not None,
                    "userAgent": s.user_agent_override,
                    "maxRuntimeSeconds": int(s.max_runtime.total_seconds()) if s.max_runtime is not None else None,
                    "idleTimeoutSeconds": int(s.idle_timeout.total_seconds()),
                }
                for s in SESSIONS_STORAGE.sessions.values()
            ]
    return res


def _redact_headers_for_log(headers: list[Any] | None) -> list[Any] | None:
    if headers is None:
        return None
    redacted = []
    for header in headers:
        if isinstance(header, dict) and "name" in header:
            item = dict(header)
            if "value" in item:
                item["value"] = "***"
            redacted.append(item)
        elif isinstance(header, str) and ":" in header:
            name, _value = header.split(":", 1)
            redacted.append(f"{name}: ***")
        else:
            redacted.append(header)
    return redacted


def _redact_url_for_log(url: str) -> str:
    """Redact URL userinfo plus query and fragment values for request logs."""
    redacted = utils._redact_url_credentials(url)
    try:
        parsed = urlparse(redacted)
    except ValueError:
        return "<invalid-url>"
    if not parsed.scheme or not parsed.netloc:
        return "<invalid-url>"

    query = parsed.query
    if query:
        query_parts = []
        for part in query.split("&"):
            key, separator, _value = part.partition("=")
            query_parts.append(f"{key}=***" if separator else key)
        query = "&".join(query_parts)
    fragment = "***" if parsed.fragment else ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, query, fragment))


def _redact_request_for_log(req_dict: dict) -> dict:
    """Return a request copy with credentials, bodies, and token material redacted."""
    redacted = dict(req_dict)

    proxy = redacted.get("proxy")
    if isinstance(proxy, dict):
        proxy = dict(proxy)
        for key in ("username", "password"):
            if key in proxy:
                proxy[key] = "***"  # nosec B105
        url = proxy.get("url")
        if isinstance(url, str):
            proxy["url"] = _redact_url_for_log(url)
        redacted["proxy"] = proxy

    url = redacted.get("url")
    if isinstance(url, str):
        redacted["url"] = _redact_url_for_log(url)

    if "headers" in redacted:
        redacted["headers"] = _redact_headers_for_log(redacted.get("headers"))
    if isinstance(redacted.get("cookies"), list):
        redacted["cookies"] = [{**cookie, "value": "***"} if isinstance(cookie, dict) and "value" in cookie else cookie for cookie in redacted["cookies"]]
    for key in ("postData", "postDataRaw", "body", "script"):
        if redacted.get(key) is not None:
            redacted[key] = "***"
    if isinstance(redacted.get("actions"), list):
        redacted["actions"] = [
            {
                **action,
                **({"value": "***"} if action.get("value") is not None else {}),
                **({"script": "***"} if action.get("script") is not None else {}),
            }
            if isinstance(action, dict)
            else action
            for action in redacted["actions"]
        ]
    if isinstance(redacted.get("scriptInject"), list):
        redacted["scriptInject"] = [
            {**item, "script": "***"} if isinstance(item, dict) and item.get("script") is not None else item for item in redacted["scriptInject"]
        ]
    if isinstance(redacted.get("cdp"), dict):
        cdp = dict(redacted["cdp"])
        if cdp.get("params") is not None:
            cdp["params"] = "***"
        redacted["cdp"] = cdp
    return redacted


def _safe_url_for_log(url: str) -> str:
    """Return scheme, host and path without userinfo, query, or fragment."""
    try:
        parsed = urlparse(url)
    except (TypeError, ValueError):
        return "<invalid-url>"
    if not parsed.scheme or not parsed.netloc:
        return "<invalid-url>"
    hostport = parsed.netloc.rsplit("@", 1)[-1]
    return f"{parsed.scheme}://{hostport}{parsed.path or '/'}"


def _summarize_request_for_log(req: V1RequestBase) -> str:
    """Return a low-sensitivity one-line request summary for INFO logs."""
    parts = [f"cmd={req.cmd or '<missing>'}"]
    if req.session:
        parts.append(f"session={req.session}")
    if req.url:
        parts.append(f"url={_safe_url_for_log(req.url)}")
    return " ".join(parts)


def controller_v1_endpoint(req: V1RequestBase) -> V1ResponseBase:
    start_ts = int(time.time() * 1000)
    logger.info("Incoming request => POST /v1 %s", _summarize_request_for_log(req))
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("Incoming request body: %s", _redact_request_for_log(utils.object_to_dict(req)))

    if _PARALLEL_REQUESTS_SEMAPHORE is not None and not _PARALLEL_REQUESTS_SEMAPHORE.acquire(blocking=False):
        res = V1ResponseBase({})
        res.__error_429__ = True
        res.status = STATUS_ERROR
        res.message = "Error: Maximum parallel requests limit reached. Please retry later."
        res.startTimestamp = start_ts
        res.endTimestamp = int(time.time() * 1000)
        res.version = utils.get_flaresolverr_version()
        logger.warning("Request rejected: maximum parallel requests limit reached")
        return res

    try:
        with _active_requests_lock:
            _active_requests.append(
                {
                    "cmd": req.cmd,
                    "url": req.url,
                    "session_id": req.session,
                    "start_ts": start_ts,
                }
            )
        res: V1ResponseBase
        try:
            res = _controller_v1_handler(req)
        except session_routing.SessionRoutingError as e:
            res = V1ResponseBase({})
            res.__error_400__ = True
            res.status = STATUS_ERROR
            res.message = "Error: " + str(e)
            logger.error(res.message)
        except SessionNotFoundError as e:
            res = V1ResponseBase({})
            res.__error_404__ = True
            res.status = STATUS_ERROR
            res.message = "Error: " + str(e)
            logger.error(res.message)
        except SessionLimitExceededError as e:
            res = V1ResponseBase({})
            res.__error_429__ = True
            res.status = STATUS_ERROR
            res.message = "Error: " + str(e)
            res.startTimestamp = start_ts
            res.endTimestamp = int(time.time() * 1000)
            res.version = utils.get_flaresolverr_version()
            logger.warning("Request rejected: " + str(e))
            return res
        except ChallengeError as e:
            res = V1ResponseBase({})
            res.__error_500__ = True
            res.status = STATUS_ERROR
            res.message = "Error: " + str(e)
            res.details = e.details
            logger.error(res.message)
        except Exception as e:  # noqa: BLE001
            res = V1ResponseBase({})
            res.__error_500__ = True
            res.status = STATUS_ERROR
            res.message = "Error: " + str(e)
            logger.error(res.message)

        res.startTimestamp = start_ts
        res.endTimestamp = int(time.time() * 1000)
        res.version = utils.get_flaresolverr_version()
        # object_to_dict serializes the full response payload (HTML bodies can
        # be megabytes). Only pay for it when the DEBUG line is actually emitted.
        if logger.isEnabledFor(logging.DEBUG):
            debug_res = utils.object_to_dict(res)
            solution_debug = debug_res.get("solution", {})
            if solution_debug.get("response"):
                if solution_debug.get("downloadFilename"):
                    solution_debug["response"] = f"<captured download {solution_debug['downloadFilename']!r} omitted>"
                else:
                    html = solution_debug["response"]
                    solution_debug["response"] = html[:500] + ("..." if len(html) > 500 else "")
            logger.debug(f"Response => POST /v1 body: {debug_res}")
        logger.info(f"Response in {(res.endTimestamp - res.startTimestamp) / 1000} s")
        return res
    finally:
        with _active_requests_lock:
            try:
                _active_requests.remove(
                    {
                        "cmd": req.cmd,
                        "url": req.url,
                        "session_id": req.session,
                        "start_ts": start_ts,
                    }
                )
            except ValueError:
                pass
        if _PARALLEL_REQUESTS_SEMAPHORE is not None:
            _PARALLEL_REQUESTS_SEMAPHORE.release()


def _controller_v1_handler(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.cmd is None:
        raise RuntimeError("Request parameter 'cmd' is mandatory.")

    if req.cmd in SESSION_COMMANDS_REQUIRING_SESSION and req.session is None:
        raise session_routing.SessionRoutingError(f"Request parameter 'session' is mandatory in '{req.cmd}' command.")
    if req.session is not None:
        session_routing.validate_session_id(req.session, expected_owner=session_routing.get_instance_id())

    # set default values
    if req.maxTimeout is None or int(req.maxTimeout) < 1:
        req.maxTimeout = 60000

    # execute the command
    res: V1ResponseBase
    if req.cmd == "sessions.create":
        res = _cmd_sessions_create(req)
    elif req.cmd == "sessions.list":
        res = _cmd_sessions_list(req)
    elif req.cmd == "sessions.destroy":
        res = _cmd_sessions_destroy(req)
    elif req.cmd == "sessions.cleanup":
        res = _cmd_sessions_cleanup(req)
    elif req.cmd == "sessions.eval":
        res = _cmd_sessions_eval(req)
    elif req.cmd == "sessions.get":
        res = _cmd_sessions_get(req)
    elif req.cmd == "sessions.network":
        res = _cmd_sessions_network(req)
    elif req.cmd == "sessions.click":
        res = _cmd_sessions_click(req)
    elif req.cmd == "sessions.action":
        res = _cmd_sessions_action(req)
    elif req.cmd == "sessions.screenshot":
        res = _cmd_sessions_screenshot(req)
    elif req.cmd == "sessions.clear":
        res = _cmd_sessions_clear(req)
    elif req.cmd == "sessions.cdp":
        res = _cmd_sessions_cdp(req)
    elif req.cmd == "sessions.fetch":
        res = _cmd_sessions_fetch(req)
    elif req.cmd == "request.get":
        res = _cmd_request_get(req)
    elif req.cmd == "request.post":
        res = _cmd_request_post(req)
    else:
        raise RuntimeError(f"Request parameter 'cmd' = '{req.cmd}' is invalid.")

    if req.session is not None and getattr(res, "session", None) is None:
        res.session = req.session
    return res


def _validate_common_request_params(req: V1RequestBase) -> None:
    """Validate request parameters shared between GET and POST commands."""
    if req.returnRawHtml is not None:
        logger.warning("Request parameter 'returnRawHtml' was removed in FlareSolverr v2.")
    if req.captchaSolver is not None:
        available = get_available_solvers()
        if req.captchaSolver not in available:
            raise RuntimeError(f"Request parameter 'captchaSolver' = '{req.captchaSolver}' is invalid. Available solvers: {available}")


def _safe_driver_call(callable_, default):
    """Safely call a driver method/property, returning default on failure."""
    try:
        return callable_()
    except Exception:  # noqa: BLE001
        return default


def _apply_captured_download_result(result: ChallengeResolutionResultT, captured: CapturedDownload) -> None:
    """Apply the honest-minimal saved-file response contract."""
    content, is_binary, headers = encode_captured_download(captured)
    result.response = content
    result.isBinary = is_binary
    result.headers = headers
    result.downloadFilename = captured.filename
    result.status = None


def _session_capture_deadline(req: V1RequestBase, operation_started: float) -> float:
    timeout_ms = int(req.maxTimeout) if req.maxTimeout is not None else 60000
    return operation_started + timeout_ms / 1000


def _cmd_request_get(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.url is None:
        raise RuntimeError("Request parameter 'url' is mandatory in 'request.get' command.")
    if req.postData is not None:
        raise RuntimeError("Cannot use 'postData' when sending a GET request.")
    if req.postDataRaw is not None:
        raise RuntimeError("Cannot use 'postDataRaw' when sending a GET request.")
    _validate_common_request_params(req)

    challenge_res = _resolve_challenge(req, "GET")
    return _build_response_from_challenge(challenge_res)


def _cmd_request_post(req: V1RequestBase) -> V1ResponseBase:
    # do some validations
    if req.postData is None and req.postDataRaw is None:
        raise RuntimeError("Request parameter 'postData' or 'postDataRaw' is mandatory in 'request.post' command.")
    if req.postData is not None and req.postDataRaw is not None:
        raise RuntimeError("Cannot use both 'postData' and 'postDataRaw' in the same request.")
    _validate_common_request_params(req)

    challenge_res = _resolve_challenge(req, "POST")
    return _build_response_from_challenge(challenge_res)


def _build_response_from_challenge(challenge_res: ChallengeResolutionT) -> V1ResponseBase:
    """Build a V1ResponseBase from a challenge resolution result."""
    res = V1ResponseBase({})
    res.status = challenge_res.status
    res.message = challenge_res.message
    res.solution = challenge_res.result
    return res


def _cmd_sessions_create(req: V1RequestBase) -> V1ResponseBase:
    logger.debug("Creating new session...")
    req_stealth_mode = _resolve_request_stealth_mode(req)
    enabled_services = req.enabledServices if req.enabledServices is not None else list(sessions.DEFAULT_ENABLED_SERVICES)

    max_runtime = timedelta(seconds=req.sessionMaxRuntime) if req.sessionMaxRuntime is not None else None
    idle_timeout = timedelta(seconds=req.sessionIdleTimeout) if req.sessionIdleTimeout is not None else None
    session, fresh = SESSIONS_STORAGE.create(
        session_id=req.session,
        proxy=req.proxy,
        stealth_mode=req_stealth_mode,
        user_agent=req.userAgent,
        accept_language=req.acceptLanguage,
        enabled_services=enabled_services,
        max_runtime=max_runtime,
        idle_timeout=idle_timeout,
    )
    session_id = session.session_id

    if not fresh:
        return V1ResponseBase({"status": STATUS_OK, "message": "Session already exists.", "session": session_id, "sessionCreated": False})

    return V1ResponseBase({"status": STATUS_OK, "message": "Session created successfully.", "session": session_id, "sessionCreated": True})


def _cmd_sessions_list(req: V1RequestBase) -> V1ResponseBase:
    session_ids = SESSIONS_STORAGE.session_ids()

    return V1ResponseBase({"status": STATUS_OK, "message": "", "sessions": session_ids})


def _cmd_sessions_destroy(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.destroy' command.")
    existed = SESSIONS_STORAGE.destroy(session_id)

    if not existed:
        raise SessionNotFoundError("The session doesn't exist.")

    return V1ResponseBase({"status": STATUS_OK, "message": "The session has been removed.", "session": session_id})


def _acquire_live_session_lock(session: sessions.Session, session_id: str) -> sessions.Session:
    """Acquire a session driver lock only if the object is still the live entry."""
    session.lock.acquire()
    with SESSIONS_STORAGE._lock:
        current = SESSIONS_STORAGE.sessions.get(session_id)
        if current is not session or getattr(session, "retired", False):
            session.lock.release()
            raise SessionNotFoundError("The session doesn't exist.")
    return session


def _get_session_locked(session_id: str) -> sessions.Session:
    """Look up a session and acquire its driver lock without using retired entries."""
    with SESSIONS_STORAGE._lock:
        session = SESSIONS_STORAGE.sessions.get(session_id)
    if session is None:
        raise SessionNotFoundError("The session doesn't exist.")
    return _acquire_live_session_lock(session, session_id)


def _cmd_sessions_cleanup(req: V1RequestBase) -> V1ResponseBase:
    destroyed = SESSIONS_STORAGE.cleanup()
    return V1ResponseBase({"status": STATUS_OK, "message": f"Cleaned up {len(destroyed)} session(s).", "sessions": destroyed})


def _cmd_sessions_get(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.get' command.")

    session = _get_session_locked(session_id)
    try:
        driver = session.driver
        logger.debug(f"sessions.get (session_id={session_id})")

        result = ChallengeResolutionResultT({})
        result.url = driver.current_url
        result.title = _safe_driver_call(lambda: driver.title, None)
        result.response = utils.unwrap_response(driver, _safe_driver_call(lambda: driver.page_source, None))
        result.cookies = _safe_driver_call(driver.get_cookies, [])
        result.userAgent = _safe_driver_call(lambda: driver.execute_script("return navigator.userAgent"), None)

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Session info retrieved successfully."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _cmd_sessions_eval(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.eval' command.")
    script = req.script
    if script is None:
        raise RuntimeError("Request parameter 'script' is mandatory in 'sessions.eval' command.")

    session = _get_session_locked(session_id)
    try:
        driver = session.driver
        logger.debug(f"sessions.eval (session_id={session_id})")

        try:
            result = driver.execute_script(script)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Error executing script: {e}")

        result_obj = ChallengeResolutionResultT({})
        result_obj.evalResult = result
        result_obj.url = driver.current_url
        result_obj.cookies = _safe_driver_call(driver.get_cookies, [])

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Script executed successfully."
        res.solution = result_obj
        return res
    finally:
        session.lock.release()


def _cmd_sessions_network(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.network' command.")

    session = _get_session_locked(session_id)
    try:
        driver = session.driver
        logger.debug(f"sessions.network (session_id={session_id})")

        parsed_logs = utils.get_performance_log(driver)

        result = ChallengeResolutionResultT({})
        result.networkLogs = parsed_logs
        result.url = driver.current_url

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = f"Retrieved {len(parsed_logs)} network log entries."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _cmd_sessions_click(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.click' command.")
    selector = req.selector
    if selector is None:
        raise RuntimeError("Request parameter 'selector' is mandatory in 'sessions.click' command.")

    session = _get_session_locked(session_id)
    try:
        operation_started = time.monotonic()
        operation_deadline = _session_capture_deadline(req, operation_started)
        driver = get_browser_context(session.driver)
        logger.debug(f"sessions.click (session_id={session_id}, selector={selector})")

        download_capture = BrowserDownloadCapture(driver) if req.download else None
        captured_download = None
        try:
            if download_capture is not None:
                download_capture.arm()
            try:
                element = driver.find_element(By.XPATH, selector)
                if not element.is_displayed():
                    raise RuntimeError("Element is not displayed.")
                if element.get_attribute("disabled"):
                    raise RuntimeError("Element is disabled.")
                _human_like_click(driver, element)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"Error clicking element: {e}")

            if download_capture is not None:
                captured_download = download_capture.collect(operation_deadline)
        finally:
            if download_capture is not None:
                download_capture.close()

        result = ChallengeResolutionResultT({})
        result.url = driver.current_url
        result.cookies = _safe_driver_call(driver.get_cookies, [])
        if captured_download is not None:
            _apply_captured_download_result(result, captured_download)

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Element clicked successfully."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _cmd_sessions_action(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.action' command.")
    actions = req.actions
    if actions is None:
        raise RuntimeError("Request parameter 'actions' is mandatory in 'sessions.action' command.")

    session = _get_session_locked(session_id)
    try:
        operation_started = time.monotonic()
        operation_deadline = _session_capture_deadline(req, operation_started)
        driver = get_browser_context(session.driver)
        logger.debug(f"sessions.action (session_id={session_id}, actions={len(actions)})")

        download_capture = BrowserDownloadCapture(driver) if req.download else None
        captured_download = None
        try:
            if download_capture is not None:
                download_capture.arm()
            try:
                action_results = _execute_actions(driver, actions)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"Error executing actions: {e}")

            if download_capture is not None:
                captured_download = download_capture.collect(operation_deadline)
        finally:
            if download_capture is not None:
                download_capture.close()

        result = ChallengeResolutionResultT({})
        result.url = driver.current_url
        result.title = _safe_driver_call(lambda: driver.title, None)
        result.cookies = _safe_driver_call(driver.get_cookies, [])
        eval_values = [r for r in action_results if r is not None]
        if eval_values:
            result.evalResult = eval_values if len(eval_values) > 1 else eval_values[0]
        if captured_download is not None:
            _apply_captured_download_result(result, captured_download)

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Actions executed successfully."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _clear_session_context(driver: BrowserContext) -> None:
    """Clear cookies, storage, cache, IndexedDB and service workers, then navigate to about:blank."""
    logger.debug("Clearing session context...")

    # 1. Cookies
    try:
        driver.delete_all_cookies()
        logger.debug("Cookies cleared")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Cookie clear failed: {e}")

    # 2. localStorage / sessionStorage
    try:
        driver.execute_script("try { localStorage.clear(); } catch(e) {} try { sessionStorage.clear(); } catch(e) {}")
        logger.debug("Storage cleared")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Storage clear failed: {e}")

    # 3. Browser cache via CDP
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCache", {})
        logger.debug("Browser cache cleared")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Browser cache clear failed: {e}")

    # 4. IndexedDB
    try:
        driver.execute_script("""
            var dbs = indexedDB.databases ? indexedDB.databases() : Promise.resolve([]);
            dbs.then(function(list) {
                list.forEach(function(db) {
                    if (db.name) indexedDB.deleteDatabase(db.name);
                });
            });
        """)
        logger.debug("IndexedDB cleared")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"IndexedDB clear failed: {e}")

    # 5. Service workers
    try:
        driver.execute_script("""
            if (navigator.serviceWorker && navigator.serviceWorker.getRegistrations) {
                navigator.serviceWorker.getRegistrations().then(function(regs) {
                    regs.forEach(function(reg) { reg.unregister(); });
                });
            }
        """)
        logger.debug("Service workers unregistered")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Service worker unregister failed: {e}")

    # 6. Navigate to about:blank
    try:
        driver.get("about:blank")
        logger.debug("Navigated to about:blank")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Navigate to about:blank failed: {e}")


def _cmd_sessions_clear(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.clear' command.")

    session = _get_session_locked(session_id)
    try:
        driver = get_browser_context(session.driver)
        logger.debug(f"sessions.clear (session_id={session_id})")

        try:
            _clear_session_context(driver)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Error clearing session context: {e}")

        result = ChallengeResolutionResultT({})
        result.url = driver.current_url
        result.title = _safe_driver_call(lambda: driver.title, None)
        result.cookies = _safe_driver_call(driver.get_cookies, [])

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Session context cleared successfully."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _cmd_sessions_screenshot(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.screenshot' command.")

    session = _get_session_locked(session_id)
    try:
        driver = session.driver
        logger.debug(f"sessions.screenshot (session_id={session_id})")

        try:
            screenshot_b64 = driver.get_screenshot_as_base64()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Error capturing screenshot: {e}")

        result = ChallengeResolutionResultT({})
        result.screenshot = screenshot_b64
        result.url = driver.current_url
        result.title = _safe_driver_call(lambda: driver.title, None)

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Screenshot captured successfully."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _cmd_sessions_cdp(req: V1RequestBase) -> V1ResponseBase:
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.cdp' command.")

    session = _get_session_locked(session_id)
    try:
        driver = session.driver
        cdp_cmd = req.cdp.get("cmd") if req.cdp else None
        cdp_params = req.cdp.get("params", {}) if req.cdp else {}
        if not cdp_cmd:
            raise RuntimeError("Request parameter 'cdp.cmd' is mandatory in 'sessions.cdp' command.")
        logger.debug(f"sessions.cdp (session_id={session_id}, cmd={cdp_cmd})")

        try:
            cdp_result = driver.execute_cdp_cmd(cdp_cmd, cdp_params)
            remember_user_download_behavior(driver, cdp_cmd, cdp_params)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Error executing CDP command: {e}")

        result = ChallengeResolutionResultT({})
        result.url = driver.current_url
        result.evalResult = cdp_result

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "CDP command executed successfully."
        res.solution = result
        return res
    finally:
        session.lock.release()


def _cmd_sessions_fetch(req: V1RequestBase) -> V1ResponseBase:
    """Same-origin fetch() executed in the session's current page context.

    Unlike request.post there is no navigation: the request runs with the
    page's real origin, cookies and request metadata. A challenged endpoint
    returns the challenge HTML as the body (challenged=true) — the client
    cannot execute the interstitial, this command only preserves honest
    request context and response semantics.
    """
    session_id = req.session
    if session_id is None:
        raise RuntimeError("Request parameter 'session' is mandatory in 'sessions.fetch' command.")
    if req.url is None:
        raise RuntimeError("Request parameter 'url' is mandatory in 'sessions.fetch' command.")

    session = _get_session_locked(session_id)
    try:
        driver = session.driver
        current_url = driver.current_url or ""
        fetch_url = urljoin(current_url, req.url)
        current_origin = urlparse(current_url)
        fetch_origin = urlparse(fetch_url)
        if (fetch_origin.scheme, fetch_origin.netloc) != (current_origin.scheme, current_origin.netloc):
            raise RuntimeError(f"'sessions.fetch' only supports same-origin URLs (page origin: {current_origin.scheme}://{current_origin.netloc}).")

        method = (req.method or "GET").upper()
        if method in ("GET", "HEAD") and req.body is not None:
            raise RuntimeError(f"Cannot send a body with {method} in 'sessions.fetch'.")

        headers_dict: dict[str, str] = {}
        for header in req.headers or []:
            if isinstance(header, dict) and "name" in header and "value" in header:
                headers_dict[str(header["name"])] = str(header["value"])
            elif isinstance(header, str) and ":" in header:
                name, value = header.split(":", 1)
                headers_dict[name.strip()] = value.strip()

        timeout_ms = int(req.timeoutMs) if req.timeoutMs else 30000
        allow_cross_origin = bool(req.allowCrossOriginRedirect)
        logger.debug(f"sessions.fetch (session_id={session_id}, {method} {fetch_url}, allowCrossOriginRedirect={allow_cross_origin})")

        # The sync script endpoint awaits the returned promise under the
        # WebDriver script timeout (default ~30s); align it so timeoutMs is the
        # real bound instead of the driver killing the script first.
        script_timeout_seconds = timeout_ms / 1000 + 10
        try:
            driver.set_script_timeout(script_timeout_seconds)
        except Exception:  # noqa: BLE001
            logger.debug("sessions.fetch: could not set script timeout; fetch may be bounded by the driver default")
        try:
            fetch_result = driver.execute_script(
                """
                var url = arguments[0], method = arguments[1], headers = arguments[2], body = arguments[3], timeoutMs = arguments[4], sameOrigin = arguments[5];
                var controller = new AbortController();
                var timer = setTimeout(function() { controller.abort(); }, timeoutMs);
                // mode:'same-origin' makes a cross-origin redirect a network
                // error, so a 307/308 cannot forward body/headers to another
                // origin before the Python-side final-URL check runs.
                // allowCrossOriginRedirect requests use CORS mode instead —
                // the target must then permit the cross-origin exchange.
                var opts = {method: method, headers: headers, credentials: 'include', signal: controller.signal};
                if (sameOrigin) { opts.mode = 'same-origin'; }
                if (body !== null && method !== 'GET' && method !== 'HEAD') { opts.body = body; }
                return fetch(url, opts).then(function(r) {
                    return r.text().then(function(t) {
                        clearTimeout(timer);
                        var h = {};
                        r.headers.forEach(function(v, k) { h[k] = v; });
                        return {status: r.status, statusText: r.statusText, headers: h, body: t, redirected: r.redirected, url: r.url};
                    });
                }).catch(function(e) {
                    clearTimeout(timer);
                    return {error: e.toString()};
                });
                """,
                fetch_url,
                method,
                headers_dict,
                req.body,
                timeout_ms,
                not allow_cross_origin,
            )
        finally:
            try:
                driver.set_script_timeout(30)
            except Exception:  # noqa: BLE001
                logger.debug("sessions.fetch: could not restore script timeout")
        if not isinstance(fetch_result, dict):
            raise TypeError("sessions.fetch returned an unexpected result.")
        if fetch_result.get("error"):
            raise RuntimeError(f"sessions.fetch failed: {fetch_result['error']}")

        # With same-origin mode the browser already refuses cross-origin
        # redirects; this check is a defensive assertion. With
        # allowCrossOriginRedirect the redirect may legitimately land on
        # another origin — it is reported, not rejected.
        final_url = fetch_result.get("url") or fetch_url
        final_origin = urlparse(final_url)
        cross_origin_redirect = (final_origin.scheme, final_origin.netloc) != (current_origin.scheme, current_origin.netloc)
        if cross_origin_redirect and not allow_cross_origin:
            raise RuntimeError(
                f"'sessions.fetch' response redirected to a different origin ({final_origin.scheme}://{final_origin.netloc}); "
                f"page origin is {current_origin.scheme}://{current_origin.netloc}."
            )
        if cross_origin_redirect:
            logger.warning(
                f"sessions.fetch response redirected cross-origin to {final_origin.scheme}://{final_origin.netloc} (allowed by allowCrossOriginRedirect)"
            )

        body = fetch_result.get("body") or ""
        resp_headers = fetch_result.get("headers") or {}
        challenged = _is_challenge_response(resp_headers) or _looks_like_challenge_html(body)
        if challenged:
            logger.warning("sessions.fetch response is a WAF challenge, not the application response.")

        result = ChallengeResolutionResultT({})
        result.url = driver.current_url
        result.status = fetch_result.get("status")
        result.headers = resp_headers
        result.response = body
        result.challenged = challenged
        result.evalResult = {
            "status": fetch_result.get("status"),
            "statusText": fetch_result.get("statusText"),
            "headers": resp_headers,
            "body": body,
            "redirected": fetch_result.get("redirected"),
            "url": fetch_result.get("url"),
            "challenged": challenged,
            "crossOriginRedirect": cross_origin_redirect,
        }
        result.cookies = _safe_driver_call(driver.get_cookies, [])

        res = V1ResponseBase({})
        res.status = STATUS_OK
        res.message = "Fetch executed successfully."
        res.solution = result
        session.request_count += 1
        session.touch()
        return res
    finally:
        session.lock.release()


def _get_session_driver(session_id: str, req: V1RequestBase, req_stealth_mode: str | None) -> tuple[Any, bool]:
    """Retrieve or create a session and return it along with the lock state."""
    ttl = timedelta(minutes=req.session_ttl_minutes) if req.session_ttl_minutes is not None else None
    max_runtime = timedelta(seconds=req.sessionMaxRuntime) if req.sessionMaxRuntime is not None else None
    idle_timeout = timedelta(seconds=req.sessionIdleTimeout) if req.sessionIdleTimeout is not None else None
    session, fresh = SESSIONS_STORAGE.get(
        session_id,
        ttl,
        proxy=req.proxy,
        stealth_mode=req_stealth_mode,
        user_agent=req.userAgent,
        accept_language=req.acceptLanguage,
        max_runtime=max_runtime,
        idle_timeout=idle_timeout,
        create_if_missing=False,
    )

    if fresh:
        logger.debug(f"new session created to perform the request (session_id={session_id})")
    else:
        logger.debug(f"existing session is used to perform the request (session_id={session_id}, lifetime={session.lifetime()!s}, ttl={ttl!s})")

    # Acquire lock to prevent concurrent access to the same session. The
    # post-acquisition identity check prevents use of an entry retired by
    # destroy/cleanup/rotation while this thread was waiting.
    logger.debug(f"acquiring session lock (session_id={session_id})")
    _acquire_live_session_lock(session, session_id)
    logger.debug(f"session lock acquired (session_id={session_id})")
    return session, True


def _create_one_off_driver(req: V1RequestBase, req_stealth_mode: str | None) -> BrowserContext:
    """Create a fresh browser context for a single request."""
    logging_prefs = {"performance": "ALL"} if req.recordHar else None
    driver = get_browser_context(utils.get_webdriver(req.proxy, stealth_mode=req_stealth_mode, logging_prefs=logging_prefs))
    if req.userAgent is not None:
        utils.apply_user_agent_override(driver, req.userAgent, req.acceptLanguage or utils.get_config_accept_language())
    logger.debug("New instance of webdriver has been created to perform the request")
    return driver


def _terminate_disposable_chromedriver(driver: WebDriver | BrowserContext) -> bool:
    """Stop a one-off ChromeDriver without waiting for its graceful shutdown endpoint."""
    if utils.get_current_platform() == "nt":
        return False

    raw_driver = getattr(driver, "__dict__", {}).get("_driver", driver)
    process = getattr(getattr(raw_driver, "service", None), "process", None)
    if process is None:
        return False

    try:
        if process.poll() is not None:
            return False
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
        logger.debug("Terminated ChromeDriver after a disposable request timed out")
        return True
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Could not terminate ChromeDriver after request timeout: {e}")
    return False


def _resolve_enabled_services(req: V1RequestBase, session: Any) -> tuple[list[str], bool]:
    """Resolve the effective enabledServices list for a request and split off
    the datadome pseudo-service. Returns (challenge_services, datadome_reporting).

    A plugin-registered 'datadome' service (FLARESOLVERR_PLUGINS_DIR) stays in
    the dispatch list; otherwise datadome remains reporting-only."""
    enabled_services = req.enabledServices
    if enabled_services is None and session is not None:
        enabled_services = session.enabled_services
    if enabled_services is None:
        enabled_services = list(sessions.DEFAULT_ENABLED_SERVICES)
    datadome_reporting = "datadome" in enabled_services
    if datadome_reporting and SERVICE_MANAGER.get_service("datadome") is not None:
        return list(enabled_services), datadome_reporting
    return [name for name in enabled_services if name != "datadome"], datadome_reporting


def _teardown_after_challenge(driver, session, lock_acquired: bool, download_capture) -> None:
    """Post-request browser cleanup: close the download capture, park the
    session, release its lock, and destroy one-off drivers."""
    # Give the worker a brief chance to restore the browser download
    # override before parking/quitting can race that restoration. The
    # per-driver capture lock remains the hard synchronization boundary if
    # an expired worker needs longer.
    if download_capture is not None:
        download_capture.wait_closed(0.5)
        download_capture.invalidate()
    # Park the session on about:blank so the solved page stops consuming
    # resources while idle. Done before releasing the lock so no other
    # request can pick the session up mid-navigation.
    if session is not None and driver is not None and utils.get_config_session_auto_park():
        _park_session(driver, session.session_id)
    # Release session lock only if this thread acquired it
    if lock_acquired and session is not None:
        session.lock.release()
        logger.debug(f"session lock released (session_id={session.session_id})")
    # Quit one-off webdriver instances created for non-session requests
    if session is None and driver is not None:
        try:
            if utils.PLATFORM_VERSION == "nt":
                driver.close()
            driver.quit()
            logger.debug("A used instance of webdriver has been destroyed")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Failed to quit webdriver: {e}")
        if download_capture is not None:
            download_capture.cleanup_after_driver_teardown()
        # Clean up any leaked temp dirs (e.g. if get_webdriver failed
        # after creating the proxy extension temp dir)
        utils._cleanup_orphaned_temp_dirs()


def _resolve_challenge(req: V1RequestBase, method: str) -> ChallengeResolutionT:
    max_timeout = req.maxTimeout if req.maxTimeout is not None else 60000
    timeout = int(max_timeout) / 1000
    driver = None
    session = None
    lock_acquired = False
    download_capture = None
    req_stealth_mode = _resolve_request_stealth_mode(req)
    try:
        if req.session:
            session, lock_acquired = _get_session_driver(req.session, req, req_stealth_mode)
            driver = get_browser_context(session.driver)
        else:
            driver = _create_one_off_driver(req, req_stealth_mode)
        challenge_services, datadome_reporting = _resolve_enabled_services(req, session)
        if req.waitInSeconds and req.waitInSeconds > 0 and req.waitInSeconds >= timeout * 0.8:
            logger.warning(f"waitInSeconds ({req.waitInSeconds}s) is close to maxTimeout ({timeout}s); the request may time out before the wait completes.")
        operation_deadline = time.monotonic() + timeout
        if req.download and not req.returnOnlyCookies:
            download_capture = BrowserDownloadCapture(driver)
        challenge_result = func_timeout(
            timeout, _evil_logic, (req, driver, method, challenge_services, download_capture, operation_deadline, datadome_reporting)
        )
        if session is not None:
            session.request_count += 1
            session.touch()
        return cast(ChallengeResolutionT, challenge_result)
    except FunctionTimedOut:
        msg = f"Error solving the challenge. Timeout after {timeout} seconds."
        # A wedged ChromeDriver can make Selenium's graceful shutdown spend
        # another 10s in /shutdown. Kill only disposable drivers; sessions must
        # stay usable after the worker deadline fires.
        if session is None and driver is not None:
            _terminate_disposable_chromedriver(driver)
        _abort_pending_raw_post(driver)
        details = _failure_details(driver, req, method, session, req_stealth_mode)
        if details is not None:
            raise ChallengeError(msg, details=details)
        raise RuntimeError(msg)
    except SessionNotFoundError:
        raise
    except Exception as e:
        msg = "Error solving the challenge. " + str(e).replace("\n", "\\n")
        _abort_pending_raw_post(driver)
        # Generic errors lose evidence today; attach a bounded snapshot when a
        # driver exists so crash/navigation failures are diagnosable too.
        details = _failure_details(driver, req, method, session, req_stealth_mode)
        if details is not None:
            raise ChallengeError(msg, details=details) from e
        raise RuntimeError(msg) from e
    finally:
        _teardown_after_challenge(driver, session, lock_acquired, download_capture)


def _park_session(driver: WebDriver | BrowserContext, session_id: str) -> None:
    """Stop the current page workload without destroying a persistent session."""
    try:
        driver.get("about:blank")
        logger.debug(f"Persistent session parked on about:blank (session_id={session_id})")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not park persistent session (session_id={session_id}): {e}")


def _failure_details(
    driver: WebDriver | BrowserContext | None,
    req: V1RequestBase,
    method: str,
    session: Any,
    req_stealth_mode: str | None,
) -> dict[str, Any] | None:
    """Collect bounded failure evidence for a failed request, if possible.

    Prefers service-specific debug info over the generic browser snapshot.
    Never raises.
    """
    if driver is None:
        return None
    try:
        detected = getattr(driver, "_flaresolverr_detected_service", None)
    except Exception:  # noqa: BLE001
        detected = None
    details: dict[str, Any] | None = None
    if detected is not None:
        svc = SERVICE_MANAGER.get_service(detected)
        if svc is not None:
            try:
                details = svc.get_debug_info(get_browser_context(driver), stealth_mode=req_stealth_mode)
            except Exception:  # noqa: BLE001
                details = None
    if details is None:
        try:
            details = utils.collect_failure_evidence(driver, stealth_mode=req_stealth_mode)
        except Exception:  # noqa: BLE001
            return None
    try:
        details["failureKind"] = _classify_failure(driver, detected, details)
    except Exception:  # noqa: BLE001
        logger.debug("Could not classify failure kind")
    details["request"] = {
        "cmd": req.cmd,
        "method": method,
        "url": req.url,
        "hasPostData": req.postData is not None or req.postDataRaw is not None,
        "postDataContentType": req.postDataContentType,
    }
    details["session"] = session.session_id if session is not None else None
    return details


def _classify_failure(driver: WebDriver | BrowserContext, detected_service: str | None, evidence: dict[str, Any]) -> str:
    """Classify a request failure into a coarse category for diagnostics.

    Categories: browser_crash (driver unresponsive), nav_error (Chrome net
    error or failed document load), challenge_denied (the last document
    response carried cf-mitigated: challenge), challenge_timeout (a challenge
    was detected and is still present), solver_timeout (anything else).
    """
    try:
        driver.execute_script("return 1")
    except Exception:  # noqa: BLE001
        return "browser_crash"

    response = evidence.get("response") or {}
    if response.get("navError") or (evidence.get("currentUrl") or "").startswith("chrome-error://"):
        return "nav_error"
    if response.get("cfMitigated") == "challenge":
        return "challenge_denied"
    if detected_service is not None:
        return "challenge_timeout"
    return "solver_timeout"


def _resolve_request_stealth_mode(req: V1RequestBase) -> str | None:
    if req.stealthMode is not None:
        return utils.normalize_stealth_mode(req.stealthMode)
    if req.stealth is not None:
        return utils.normalize_stealth_mode(req.stealth)
    return None


def _get_turnstile_token(driver: BrowserContext, tabs: int) -> str | None:
    token_input = driver.find_element(By.CSS_SELECTOR, "input[name='cf-turnstile-response']")
    current_value = token_input.get_attribute("value")
    # The widget may already be solved before the first click (the navigation
    # forces a clean document, so a present value is a fresh token that will
    # not change again) - return it instead of burning 30 click attempts.
    if current_value:
        logger.info("Turnstile token already present before the first click, returning it")
        return current_value
    for attempt in range(30):
        # Cloudflare can add the checkbox only after its automatic checks. The
        # direct CDP click waits for the real control and avoids moving focus
        # through the widget links before it exists.
        if click_turnstile(driver):
            time.sleep(_random_delay(1.0, 2.0))
        else:
            cloudflare_svc = SERVICE_MANAGER.get_service("cloudflare")
            if isinstance(cloudflare_svc, CloudflareService):
                cloudflare_svc._click_verify(driver, num_tabs=tabs)
        turnstile_token = token_input.get_attribute("value")
        if turnstile_token and turnstile_token != current_value:
            logger.info("Turnstile token obtained")
            return turnstile_token
        logger.debug("Failed to extract token possibly click failed")

        # reset focus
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
        time.sleep(1)
    logger.warning("Failed to extract turnstile token after 30 attempts")
    return None


def _wait_turnstile_result(driver: BrowserContext, start_url: str, initial_token: str | None, timeout: float) -> tuple[bool, str | None]:
    """Poll until Turnstile returns a new token or the page navigates away
    (the site consumed the token). Returns (solved, token)."""
    last_token = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            current_url = driver.current_url
        except Exception:  # noqa: BLE001
            current_url = start_url
        if current_url != start_url:
            logger.info("Turnstile solved, the page navigated to: " + current_url)
            return True, last_token
        token = get_turnstile_response(driver)
        if token and token != initial_token:
            last_token = token
            # give the site's callback a moment to consume the token and redirect
            time.sleep(1)
            try:
                if driver.current_url != start_url:
                    continue
            except Exception:  # noqa: BLE001
                logger.debug("current_url read failed while waiting for post-token redirect")
            logger.info(f"Turnstile token: {token}")
            return True, token
        time.sleep(0.5)
    return False, None


def _get_turnstile_token_by_click(driver: BrowserContext, start_url: str) -> str | None:
    initial_token = get_turnstile_response(driver)

    # managed widgets may pass without interaction
    solved, token = _wait_turnstile_result(driver, start_url, initial_token, TURNSTILE_AUTO_PASS_WAIT)
    if solved:
        logger.info("Turnstile passed without clicking")
        return token

    for attempt in range(1, TURNSTILE_MAX_CLICK_ATTEMPTS + 1):
        logger.debug(f"Turnstile click attempt {attempt}/{TURNSTILE_MAX_CLICK_ATTEMPTS}")
        if click_turnstile(driver):
            solved, token = _wait_turnstile_result(driver, start_url, initial_token, TURNSTILE_RESULT_WAIT)
            if solved:
                return token
            logger.debug("No Turnstile token after the click")
        else:
            # no visible checkbox: an invisible/managed widget may still pass on its own after the first wait
            solved, token = _wait_turnstile_result(driver, start_url, initial_token, 1)
            if solved:
                logger.info("Turnstile passed without clicking")
                return token
        if attempt >= 2 and reset_turnstile(driver):
            # after an error the widget does not accept more clicks until it is reset
            logger.debug("Turnstile widget reset")
            time.sleep(2)
    raise RuntimeError(f"Turnstile not solved after {TURNSTILE_MAX_CLICK_ATTEMPTS} click attempts.")


def _resolve_turnstile_captcha(req: V1RequestBase, driver: BrowserContext) -> str | None:
    turnstile_token = None
    if req.tabs_till_verify is not None or req.turnstile == "click":
        if req.url is None:
            raise RuntimeError("Request parameter 'url' is mandatory in request commands.")
        logger.debug(f"Navigating to... {req.url} in order to pass the turnstile challenge")
        # Reused sessions can retain a stale token when a URL only changes its
        # fragment; force a clean document before navigating to the target.
        driver.get("about:blank")
        driver.get(req.url)

        # Single-page applications can render the Turnstile widget after the
        # initial document load; bound the wait so missing widgets do not hang.
        turnstile_challenge_found = False
        if req.turnstile == "click":
            # embedded widgets are usually rendered by the site's JS some time after the page load
            turnstile_challenge_found = wait_for_turnstile(driver, TURNSTILE_RENDER_TIMEOUT)
            if turnstile_challenge_found:
                logger.info("Turnstile challenge detected. Iframe found.")
        else:
            try:
                driver.wait_for_presence(By.CSS_SELECTOR, TURNSTILE_SELECTORS[0], TURNSTILE_WAIT_TIMEOUT_SECONDS)
                turnstile_challenge_found = True
                logger.info("Turnstile challenge detected. Selector found: " + TURNSTILE_SELECTORS[0])
            except Exception:  # noqa: BLE001
                logger.debug("Turnstile challenge not found")
        if turnstile_challenge_found:
            if req.turnstile == "click":
                turnstile_token = _get_turnstile_token_by_click(driver=driver, start_url=driver.current_url)
            else:
                # Reached only when req.turnstile != "click", so the outer
                # condition already proved tabs_till_verify is set.
                turnstile_token = _get_turnstile_token(driver=driver, tabs=cast(int, req.tabs_till_verify))
        else:
            logger.debug("Turnstile challenge not found")
    return turnstile_token


def _configure_blocked_media(req: V1RequestBase, driver: BrowserContext) -> None:
    disable_media = utils.get_config_disable_media()
    if req.disableMedia is not None:
        disable_media = req.disableMedia
    if not disable_media:
        return
    try:
        logger.debug("Network.setBlockedURLs: %s", BLOCK_MEDIA_URL_PATTERNS)
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": BLOCK_MEDIA_URL_PATTERNS})
    except Exception:  # noqa: BLE001
        # if CDP commands are not available or fail, ignore and continue
        logger.debug("Network.setBlockedURLs failed or unsupported on this webdriver")


def _set_custom_headers(req: V1RequestBase, driver: BrowserContext) -> None:
    if req.headers is None or len(req.headers) == 0:
        return
    try:
        logger.debug(f"Setting custom headers: {_redact_headers_for_log(req.headers)}")
        # Convert headers list to dict for CDP
        headers_dict = {}
        for header in req.headers:
            if isinstance(header, dict) and "name" in header and "value" in header:
                headers_dict[header["name"]] = header["value"]
            elif isinstance(header, str) and ":" in header:
                # Support "Name: Value" format
                name, value = header.split(":", 1)
                headers_dict[name.strip()] = value.strip()
        if headers_dict:
            driver.execute_cdp_cmd("Network.enable", {})
            driver.execute_cdp_cmd("Network.setExtraHTTPHeaders", {"headers": headers_dict})
            logger.debug(f"Custom headers set: {headers_dict}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to set custom headers: {e}")


def _navigate_request(req: V1RequestBase, driver: BrowserContext, method: str, target_url: str) -> str | None:
    logger.debug(f"Navigating to... {req.url}")
    if method == "POST":
        _post_request(req, driver)
        return None
    if req.tabs_till_verify is None and req.turnstile != "click":
        driver.get(target_url)
        return None
    return _resolve_turnstile_captcha(req, driver)


def _set_request_cookies(req: V1RequestBase, driver: BrowserContext, target_url: str) -> None:
    if req.cookies is None or len(req.cookies) == 0:
        return
    logger.debug("Setting cookies...")
    # Navigate to the origin first so Chrome accepts domain-scoped cookies,
    # but skip if we're already on the same origin.
    parsed = urlparse(target_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    current = urlparse(driver.current_url)
    current_origin = f"{current.scheme}://{current.netloc}"
    if current_origin != origin:
        driver.get(origin)
    for cookie in req.cookies:
        if not isinstance(cookie, dict) or "name" not in cookie:
            raise RuntimeError(f"Each cookie must be an object with at least a 'name' field, got: {cookie!r}")
        driver.delete_cookie(cookie["name"])
        try:
            driver.add_cookie(cookie)
        except InvalidCookieDomainException:
            # The browser only accepts cookies for the current page's host, and
            # the site may have redirected to another host (e.g. an ad page), so
            # skip this cookie instead of failing the whole request.
            logger.warning(f"Skipping cookie '{cookie.get('name')}': its domain '{cookie.get('domain')}' does not match the page {driver.current_url}")


def _raise_if_access_denied(driver: BrowserContext, page_title: str) -> None:
    for title in ACCESS_DENIED_TITLES:
        if page_title.startswith(title):
            raise RuntimeError("Cloudflare has blocked this request. Probably your IP is banned for this site, check in your web browser.")
    for selector in ACCESS_DENIED_SELECTORS:
        found_elements = driver.find_elements(By.CSS_SELECTOR, selector)
        if len(found_elements) > 0:
            raise RuntimeError("Cloudflare has blocked this request. Probably your IP is banned for this site, check in your web browser.")


def _raise_if_navigation_error(driver: BrowserContext) -> None:
    """Raise a Selenium-like network error for Chromium net error pages.

    Chrome 147 can render `chrome-error://chromewebdata/` pages instead of
    raising WebDriver exceptions on navigation failures. Integration tests and
    API compatibility expect the legacy net::ERR_* error path.
    """
    current_url = (driver.current_url or "").lower()
    page_title = (driver.title or "").strip()
    page_source = driver.page_source or ""

    has_browser_error_markers = (
        current_url.startswith("chrome-error://")
        or 'id="main-frame-error"' in page_source
        or 'class="neterror"' in page_source
        or page_title in {"This site can’t be reached", "This page can’t be reached"}
    )
    if not has_browser_error_markers:
        return

    match = _NET_ERROR_CODE_RE.search(page_source)
    if match is not None:
        raise RuntimeError(f"Message: unknown error: net::{match.group(0)}")
    raise RuntimeError("Message: unknown error: net::ERR_FAILED")


def _find_and_scroll_element(driver: BrowserContext, selector: str, timeout: float, delay_min: float, delay_max: float) -> Any:
    """Wait for element by XPath, scroll it into view, and pause."""
    el = driver.wait_for_presence(By.XPATH, selector, timeout)
    # scrollIntoView alone races pages with CSS `scroll-behavior: smooth`: the
    # click/fill below would land on the mid-animation position.
    utils._scroll_element_into_view_stable(driver, el)
    time.sleep(_random_delay(delay_min, delay_max))
    return el


def _execute_actions(driver: BrowserContext, actions: list) -> list[Any | None]:
    """Execute a list of browser actions after page load (fill forms, click, wait, eval).

    Returns a list of results, one per action. Non-eval actions return None.
    """
    default_action_timeout = 15
    eval_results: list[Any | None] = []
    for i, action in enumerate(actions):
        if not isinstance(action, dict):
            raise TypeError(f"Action at index {i} is not an object (got {type(action).__name__}), expected dict with 'type' key.")
        action_type = action.get("type")
        selector = action.get("selector")
        if action_type == "fill":
            if selector is None:
                raise RuntimeError("Action 'fill' requires a 'selector' field.")
            el = _find_and_scroll_element(driver, selector, default_action_timeout, 0.3, 0.6)
            # Focus the field with a full mouse-approach trajectory: a bare
            # action-chain jump+click is exactly the robotic input pattern
            # behavior-scored captchas (FCaptcha) key on.
            utils._human_like_click(driver, el)
            time.sleep(_random_delay(0.1, 0.2))
            el.clear()
            # Type character-by-character with realistic inter-key delays
            for ch in action.get("value", ""):
                el.send_keys(ch)
                time.sleep(random.uniform(0.06, 0.18))  # nosec B311
            logger.debug(f"Action fill: selector={selector}")
        elif action_type == "click":
            if selector is None:
                raise RuntimeError("Action 'click' requires a 'selector' field.")
            logger.debug(f"Action click: waiting for selector={selector}")
            el = _find_and_scroll_element(driver, selector, default_action_timeout, 0.2, 0.4)
            logger.debug("Action click: element found, scrolling")
            if action.get("humanLike"):
                _human_like_click(driver, el)
            else:
                logger.debug("Action click: performing action chain click")
                try:
                    # Use a small non-zero offset to avoid exact-center click detection
                    _s = el.size
                    _max_dx = max(4, _s.get("width", 30) // 4)
                    _max_dy = max(4, _s.get("height", 16) // 4)
                    _dx = int(random.uniform(2, _max_dx) * random.choice([-1, 1]))  # nosec B311
                    _dy = int(random.uniform(-_max_dy, _max_dy))  # nosec B311
                    click_point = None
                    try:
                        rect = driver.execute_script(utils._ELEMENT_RECT_SCRIPT, el)
                        click_point = (rect["x"] + rect["width"] / 2.0 + _dx, rect["y"] + rect["height"] / 2.0 + _dy)
                    except Exception as measure_error:  # noqa: BLE001
                        logger.debug("Action click: pointer position measurement failed: %s", measure_error)
                    driver.action_chain().move_to_element_with_offset(el, _dx, _dy).pause(_random_delay(0.05, 0.15)).click().perform()
                    if click_point is not None:
                        driver._flaresolverr_mouse_pos = click_point  # pyright: ignore[reportAttributeAccessIssue]
                except Exception:  # noqa: BLE001
                    try:
                        alert_text = driver.get_alert_text()
                        logger.debug(f"Action click: dismissing alert: {alert_text!r}")
                        driver.dismiss_alert()
                    except Exception as alert_err:  # noqa: BLE001
                        logger.debug(f"Action click: alert already gone: {alert_err}")
            logger.debug(f"Action click: done selector={selector}")
        elif action_type == "wait_for":
            if selector is None:
                raise RuntimeError("Action 'wait_for' requires a 'selector' field.")
            timeout_ms = action.get("timeout")
            wait_timeout = timeout_ms / 1000.0 if timeout_ms is not None else default_action_timeout
            logger.debug(f"Action wait_for: selector={selector}, timeout={wait_timeout}s")
            driver.wait_for_visibility(By.XPATH, selector, wait_timeout)
            # Brief grace period: the element is visible but sibling JS signals may
            # still be writing their final values into the DOM.
            time.sleep(0.5)
            logger.debug(f"Action wait_for done: selector={selector}")
        elif action_type == "wait":
            seconds = float(action.get("seconds", 1))
            logger.debug(f"Action wait: {seconds}s")
            time.sleep(seconds)
        elif action_type == "eval":
            # issue #38 - eval supports an optional returnResult flag.
            # Defaults to True for backward compatibility.
            script = action.get("script", "")
            should_return = action.get("returnResult", True)
            logger.debug(f"Action eval: script={script[:80]!r}")
            try:
                result = driver.execute_script(script)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"Error executing eval action: {e}")
            if should_return:
                eval_results.append(result)
            else:
                eval_results.append(None)
            continue
        elif action_type == "clear_context":
            logger.debug("Action clear_context")
            try:
                _clear_session_context(driver)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"Error executing clear_context action: {e}")
        else:
            logger.warning(f"Unknown action type: {action_type!r}")
        eval_results.append(None)
    return eval_results


def _get_download_content(driver: BrowserContext, url: str) -> tuple[str, bool, dict[str, str] | None]:
    """Get raw page content for download mode.

    Tries CDP Page.getResourceContent first, then falls back to a JS fetch.
    Returns (content, is_binary, headers_dict_or_none).
    """
    # Try CDP Page.getResourceContent first
    try:
        driver.execute_cdp_cmd("Page.enable", {})
        resource = driver.execute_cdp_cmd("Page.getResourceContent", {"url": url})
        content = resource.get("content", "")
        is_base64 = resource.get("base64Encoded", False)
        if is_base64:
            return content, True, None
        return content, False, None
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Page.getResourceContent failed: {e}")

    # Fallback: JS fetch with FileReader data URL
    script = """
        return fetch(arguments[0], {credentials: 'include'})
            .then(r => r.blob())
            .then(blob => new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onloadend = () => resolve({
                    dataUrl: reader.result,
                    type: blob.type,
                    size: blob.size
                });
                reader.onerror = reject;
                reader.readAsDataURL(blob);
            }));
    """
    try:
        result = driver.execute_script(script, url)
        data_url = result.get("dataUrl", "")
        content_type = result.get("type", "")
        size = result.get("size", 0)
        if data_url.startswith("data:"):
            comma_idx = data_url.index(",")
            content = data_url[comma_idx + 1 :]
            is_binary = utils.is_binary_content_type(content_type)
            headers: dict[str, str] | None = {}
            if content_type:
                headers["Content-Type"] = content_type
            if size:
                headers["Content-Length"] = str(size)
            return content, is_binary, headers
    except Exception as e:  # noqa: BLE001
        logger.debug(f"JS fetch fallback failed: {e}")

    # Ultimate fallback: page_source
    page_source = _safe_driver_call(lambda: driver.page_source, "")
    return page_source or "", False, None


def _consume_driver_stash(driver: BrowserContext, attr: str) -> str | None:
    """Read and clear a stashed value so it surfaces only in the response of
    the request that produced it - stashes must not leak into later responses
    on the same session (tokens expire server-side)."""
    value = getattr(driver, attr, None)
    if value:
        setattr(driver, attr, None)
        return value
    return None


def _run_request_actions_and_collect_download(
    req: V1RequestBase,
    driver: BrowserContext,
    challenge_res: ChallengeResolutionResultT,
    download_capture: BrowserDownloadCapture | None,
    operation_deadline: float | None,
) -> CapturedDownload | None:
    """Run response-shaping actions/waits and collect a browser download."""
    if req.returnOnlyCookies:
        return None

    # Actions and waits run BEFORE capturing the final URL/status/body so a
    # navigation triggered by an action (or during waitInSeconds) is reflected
    # consistently across all result fields.
    if req.actions:
        action_results = _execute_actions(driver, req.actions)
        eval_values = [r for r in action_results if r is not None]
        if eval_values:
            challenge_res.evalResult = eval_values if len(eval_values) > 1 else eval_values[0]

    if req.waitInSeconds and req.waitInSeconds > 0:
        logger.info("Waiting " + str(req.waitInSeconds) + " seconds before returning the response...")
        time.sleep(req.waitInSeconds)

    if not req.download or download_capture is None:
        return None
    if operation_deadline is None:
        timeout_ms = int(req.maxTimeout) if req.maxTimeout is not None else 60000
        operation_deadline = time.monotonic() + timeout_ms / 1000
    return download_capture.collect(operation_deadline)


def _record_datadome_match(
    req: V1RequestBase,
    challenge_res: ChallengeResolutionResultT,
    report_state: dict[str, bool],
    body: Any,
    headers: dict[str, Any] | None,
    final_url: str | None,
) -> None:
    """Mark an opted-in response when it carries explicit DataDome evidence."""
    if report_state.get("matched"):
        return
    content_type = utils._header_lookup(headers or {}, "content-type")
    if looks_like_datadome_response(
        body,
        content_type=str(content_type) if content_type is not None else None,
        request_url=req.url,
        final_url=final_url,
    ):
        report_state["matched"] = True
        challenge_res.challenged = True


def _populate_response_content(
    req: V1RequestBase,
    driver: BrowserContext,
    challenge_res: ChallengeResolutionResultT,
    doc_headers: dict[str, Any],
    raw_post: dict[str, Any] | None,
    raw_headers: dict[str, str],
    captured_download: CapturedDownload | None,
    datadome_report: dict[str, bool] | None = None,
) -> None:
    """Populate response body, binary flag and content-specific headers."""
    if req.returnOnlyCookies:
        if datadome_report is not None:
            if isinstance(raw_post, dict):
                _record_datadome_match(req, challenge_res, datadome_report, raw_post.get("body"), raw_headers, challenge_res.url)
            else:
                body = _safe_driver_call(lambda: driver.page_source, "")
                _record_datadome_match(req, challenge_res, datadome_report, body, doc_headers, challenge_res.url)
        return
    challenge_res.headers = dict(doc_headers)

    if req.download:
        if captured_download is not None:
            logger.debug("_build_challenge_result: using captured browser download %r", captured_download.filename)
            _apply_captured_download_result(challenge_res, captured_download)
        else:
            logger.debug("_build_challenge_result: reading download content")
            content, is_binary, download_headers = _get_download_content(driver, challenge_res.url or req.url or "")
            challenge_res.response = content
            challenge_res.isBinary = is_binary
            if download_headers:
                challenge_res.headers = download_headers
            if datadome_report is not None and not is_binary:
                _record_datadome_match(req, challenge_res, datadome_report, challenge_res.response, challenge_res.headers, challenge_res.url)
    elif isinstance(raw_post, dict) and raw_post.get("body") is not None:
        # An empty string body is legitimate (e.g. 204) - `is not None`
        # keeps it instead of falling back to page_source.
        logger.debug("_build_challenge_result: reading raw POST result")
        challenge_res.response = raw_post["body"]
        if raw_headers:
            challenge_res.headers = raw_headers
        if datadome_report is not None:
            # Second pass with the post-navigation URL: the first pass in
            # _build_challenge_result only knows the request URL, so the
            # strict interstitial-stub host check misses cross-host redirects.
            _record_datadome_match(req, challenge_res, datadome_report, raw_post["body"], raw_headers, challenge_res.url)
    else:
        logger.debug("_build_challenge_result: reading page_source")
        challenge_res.response = utils.retry_driver_read(lambda: driver.page_source)
        content_type = utils._header_lookup(doc_headers, "content-type")
        challenge_res.response = utils.unwrap_response(driver, challenge_res.response, str(content_type) if content_type is not None else None)
        if datadome_report is not None:
            _record_datadome_match(req, challenge_res, datadome_report, challenge_res.response, doc_headers, challenge_res.url)

    if not challenge_res.challenged and _looks_like_challenge_html(challenge_res.response):
        logger.warning("Document body is a WAF challenge page, not the application response.")
        challenge_res.challenged = True


def _build_challenge_result(
    req: V1RequestBase,
    driver: BrowserContext,
    turnstile_token: str | None,
    doc_evidence: dict[str, Any] | None = None,
    download_capture: BrowserDownloadCapture | None = None,
    operation_deadline: float | None = None,
    datadome_report: dict[str, bool] | None = None,
) -> ChallengeResolutionResultT:
    challenge_res = ChallengeResolutionResultT({})
    challenge_res.turnstile_token = turnstile_token
    # The captcha services stash solved tokens on the driver object (same
    # pattern as the raw POST result) since ChallengeService.resolve cannot
    # return values through the manager interface. Consume-and-clear: tokens
    # expire server-side, so a stale stash must not leak into responses of
    # later requests on the same session.
    challenge_res.fcaptcha_token = _consume_driver_stash(driver, "_flaresolverr_fcaptcha_token")
    challenge_res.privatecaptcha_token = _consume_driver_stash(driver, "_flaresolverr_privatecaptcha_token")
    challenge_res.altcha_payload = _consume_driver_stash(driver, "_flaresolverr_altcha_payload")

    # postDataRaw stashes the real XHR result on the driver object (immune to
    # later navigation); window globals remain the fallback for flows where
    # the stash is absent. Read it first — actions below may navigate.
    raw_post = _read_raw_post_result(req, driver)

    # Challenge classification is independent of body output so
    # returnOnlyCookies responses are still flagged honestly.
    raw_headers: dict[str, str] = {}
    if isinstance(raw_post, dict):
        raw_headers = _parse_raw_headers(raw_post.get("headers"))
        raw_body = raw_post.get("body")
        if _is_challenge_response(raw_headers) or _looks_like_challenge_html(raw_body):
            logger.warning("Raw POST response is a WAF challenge, not the application response.")
            challenge_res.challenged = True
        if datadome_report is not None:
            _record_datadome_match(req, challenge_res, datadome_report, raw_body, raw_headers, None)

    captured_download = _run_request_actions_and_collect_download(req, driver, challenge_res, download_capture, operation_deadline)

    logger.debug("_build_challenge_result: reading current_url")
    challenge_res.url = utils.retry_driver_read(lambda: driver.current_url)
    logger.debug("_build_challenge_result: reading userAgent")
    challenge_res.userAgent = utils.retry_driver_read(lambda: utils.get_user_agent(driver))

    # Drain the performance log once, after actions/waits, so status, headers
    # and HAR all describe the final document exchange (draining empties the
    # queue — later consumers would see nothing).
    try:
        perf_entries = utils.get_performance_log(driver)
    except Exception:  # noqa: BLE001
        logger.debug("Performance log unavailable; response status/headers will be unknown")
        perf_entries = []
    if doc_evidence is None:
        try:
            doc_evidence = utils.get_document_response_evidence(driver, entries=perf_entries)
        except Exception:  # noqa: BLE001
            doc_evidence = {}
    challenge_res.status, doc_headers = _resolve_document_result(doc_evidence)
    if _is_challenge_response(doc_headers):
        logger.warning("Document response is a WAF challenge, not the application response.")
        challenge_res.challenged = True

    if isinstance(raw_post, dict) and raw_post.get("status") is not None:
        # The XHR response is the answer; the bootstrap document GET only
        # established origin context.
        challenge_res.status = raw_post["status"]

    _populate_response_content(req, driver, challenge_res, doc_headers, raw_post, raw_headers, captured_download, datadome_report)

    # Get cookies after waiting to ensure all challenge cookies are captured
    logger.debug("_build_challenge_result: reading cookies")
    challenge_res.cookies = utils.retry_driver_read(lambda: driver.get_cookies())

    if req.returnScreenshot:
        challenge_res.screenshot = driver.get_screenshot_as_base64()

    if req.recordHar:
        challenge_res.har = utils.performance_logs_to_har(perf_entries)

    return challenge_res


def _read_raw_post_result(req: V1RequestBase, driver: BrowserContext) -> dict[str, Any] | None:
    """Read the completed postDataRaw XHR result.

    The Python-side stash written by _post_request_raw survives later
    navigation; the window globals remain the fallback for flows where the
    stash is absent. `typeof` guards preserve legitimate empty bodies.
    """
    if req.postDataRaw is None:
        return None
    result = getattr(driver, "_flaresolverr_raw_post_result", None)
    if result is None:
        result = utils.retry_driver_read(
            lambda: driver.execute_script(
                "return {"
                "status: typeof window.__flaresolverr_raw_post_status === 'undefined' ? null : window.__flaresolverr_raw_post_status, "
                "headers: typeof window.__flaresolverr_raw_post_headers === 'undefined' ? null : window.__flaresolverr_raw_post_headers, "
                "body: typeof window.__flaresolverr_raw_post_body === 'undefined' ? null : window.__flaresolverr_raw_post_body};"
            )
        )
    return result if isinstance(result, dict) else None


def _resolve_document_result(doc_evidence: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Turn document evidence into (status, headers) for the API result.

    When the selected exchange could not be tied to the top-level frame it
    may describe an iframe — keep it for diagnostics but report status as
    unknown and attribute no document headers. Cookie values never reach the
    header map (already exposed via solution.cookies).
    """
    if doc_evidence.get("mainFrameIdentified", True) is False:
        logger.debug("Document evidence could not be tied to the main frame; reporting status as unknown")
        return None, {}
    status = doc_evidence.get("status")
    headers = {k: v for k, v in (doc_evidence.get("headers") or {}).items() if str(k).lower() != "set-cookie"}
    return status, headers


def _parse_raw_headers(raw_headers: Any) -> dict[str, str]:
    """Parse an XMLHttpRequest.getAllResponseHeaders() block into a dict."""
    parsed: dict[str, str] = {}
    if not isinstance(raw_headers, str):
        return parsed
    for line in raw_headers.splitlines():
        name, sep, value = line.partition(":")
        if sep and name.strip():
            parsed[name.strip()] = value.strip()
    return parsed


def _looks_like_challenge_html(body: Any) -> bool:
    """Heuristic: does a response body contain a WAF challenge page?"""
    if not isinstance(body, str):
        return False
    return (
        "_cf_chl_opt" in body
        or "cf-challenge" in body
        or "Just a moment" in body
        or "Vercel Security Checkpoint" in body
        or "/__ray_static/" in body
        or "POWBlock" in body
        or "pbchal" in body
    )


def _is_challenge_response(headers: dict[str, str]) -> bool:
    """True when WAF response headers mark the exchange as a challenge."""
    return utils._header_lookup(headers, "cf-mitigated") == "challenge" or utils._header_lookup(headers, "x-vercel-mitigated") == "challenge"


def _remove_js_injection(driver: BrowserContext, identifiers: list[str]) -> None:
    """Remove previously added Page.addScriptToEvaluateOnNewDocument scripts."""
    for script_id in identifiers:
        try:
            driver.execute_cdp_cmd("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script_id})
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Failed to remove injected script {script_id}: {e}")


def _apply_js_injection(req: V1RequestBase, driver: BrowserContext, point: str) -> list[str]:
    """Apply declarative JS injections for the given lifecycle point.

    Collects all scripts from req.scriptInject whose point matches the
    current lifecycle stage and injects them.

    Returns a list of CDP identifiers for document_start scripts so they
    can be removed after the request (preventing accumulation across
    multiple requests on the same session).
    """
    identifiers: list[str] = []
    if not utils.get_config_js_injection_enabled():
        if req.scriptInject is not None:
            logger.warning("JS injection fields ignored because JS_INJECTION_ENABLED is not set to true.")
        return identifiers

    if req.scriptInject is None or len(req.scriptInject) == 0:
        return identifiers

    point_lc = point.lower()
    matched = []
    for item in req.scriptInject:
        if not isinstance(item, dict):
            continue
        script = item.get("script", "")
        if not script:
            continue
        item_point = (item.get("point") or "document_idle").lower()
        if item_point == point_lc:
            matched.append(script)

    if not matched:
        return identifiers

    for script in matched:
        logger.info(f"Applying JS injection at '{point}'")
        if point == "document_start":
            try:
                result = driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})
                script_id = result.get("identifier") if isinstance(result, dict) else None
                if script_id:
                    identifiers.append(script_id)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Failed to inject script at document_start: {e}")
        else:
            try:
                driver.execute_script(script)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Failed to inject script at {point}: {e}")
    return identifiers


def _evil_logic(
    req: V1RequestBase,
    driver: BrowserContext,
    method: str,
    enabled_services: list[str],
    download_capture: BrowserDownloadCapture | None = None,
    operation_deadline: float | None = None,
    datadome_reporting: bool = False,
) -> ChallengeResolutionT:
    if req.url is None:
        raise RuntimeError("Request parameter 'url' is mandatory in request commands.")
    target_url = req.url

    res = ChallengeResolutionT({})
    res.status = STATUS_OK
    res.message = ""

    # Drain any stale performance log entries so failure-evidence and HAR
    # capture only cover this request's traffic. driver.get_log() is
    # destructive, so this also prevents leftover entries from prior commands
    # on the same session from accumulating. Best-effort: backends or test
    # doubles without performance logs must not fail the request.
    try:
        utils.get_performance_log(driver)
    except Exception:  # noqa: BLE001
        logger.debug("Performance log drain skipped (backend has no performance log)")

    _configure_blocked_media(req, driver)
    _set_custom_headers(req, driver)
    injected_ids = _apply_js_injection(req, driver, "document_start")
    try:
        # Set cookies before the main navigation so the request is sent once.
        # We first load the origin to establish cookie domain scope, then set
        # cookies and perform the actual navigation.
        _set_request_cookies(req, driver, target_url)
        if download_capture is not None:
            download_capture.arm()
        turnstile_token = _navigate_request(req, driver, method, target_url)

        # wait for the page
        if utils.get_config_log_html():
            logger.debug(f"Response HTML:\n{driver.page_source}")
        page_title = driver.title

        _apply_js_injection(req, driver, "document_end")
        _raise_if_navigation_error(driver)
        _raise_if_access_denied(driver, page_title)
        detected_service = SERVICE_MANAGER.detect(driver, enabled_services)
        outcome_message = ""
        if detected_service is not None:
            driver._flaresolverr_detected_service = detected_service  # pyright: ignore[reportAttributeAccessIssue]
            effective_solver = req.captchaSolver if req.captchaSolver is not None else get_config_captcha_solver()
            # Solve every detected challenge, not just the first: pages can
            # stack an interstitial gate (cloudflare) on top of embedded
            # widgets (fcaptcha, privatecaptcha). Re-detecting after each
            # resolve also catches widgets that only mount after an
            # interstitial navigation. A service that re-detects without ever
            # clearing is skipped on the second pass so the loop terminates.
            solved_services: list[str] = []
            first_detection = True
            while detected_service is not None and detected_service not in solved_services:
                solver_used = False
                # Try external captcha solver first if configured
                if first_detection and effective_solver != "default":
                    solver_type = _detect_captcha_type(driver)
                    if solver_type:
                        logger.info(f"Attempting to solve {solver_type} captcha with {effective_solver} solver")
                        solver_used = SOLVER_MANAGER.solve(driver, solver_type, effective_solver)
                        if solver_used:
                            logger.info(f"Captcha solved successfully with {effective_solver}")

                if not solver_used:
                    # Fall back to default challenge resolution
                    logger.debug("_evil_logic: resolving challenge for service=%s", detected_service)
                    SERVICE_MANAGER.resolve(driver, detected_service)
                    logger.debug("_evil_logic: challenge resolution finished")

                solved_services.append(detected_service)
                first_detection = False
                utils.wait_for_page_stable(driver)
                detected_service = SERVICE_MANAGER.detect(driver, enabled_services)

            outcome_message = "Challenge solved!"
            if not datadome_reporting:
                logger.info(outcome_message)
                res.message = outcome_message
            logger.debug("_evil_logic: waiting for post-challenge page to stabilize")
            utils.wait_for_page_stable(driver)
        elif turnstile_token or (req.turnstile == "click" and driver.current_url != req.url):
            # the site may consume the token and navigate away before it can be read
            outcome_message = "Turnstile solved!"
            if not datadome_reporting:
                logger.info(outcome_message)
                res.message = outcome_message
        else:
            outcome_message = "Challenge not detected!"
            if not datadome_reporting:
                logger.info(outcome_message)
                res.message = outcome_message

        _apply_js_injection(req, driver, "document_idle")
        logger.debug("_evil_logic: building challenge result")
        datadome_report = {"matched": False} if datadome_reporting else None
        build_kwargs: dict[str, Any] = {}
        if download_capture is not None:
            build_kwargs["download_capture"] = download_capture
        if operation_deadline is not None:
            build_kwargs["operation_deadline"] = operation_deadline
        if datadome_report is not None:
            build_kwargs["datadome_report"] = datadome_report
        res.result = _build_challenge_result(req, driver, turnstile_token, **build_kwargs)
        if datadome_reporting:
            if datadome_report is not None and datadome_report["matched"]:
                outcome_message = "Challenge detected."
            logger.info(outcome_message)
            res.message = outcome_message
        logger.debug("_evil_logic: challenge result built successfully")
        return res
    finally:
        try:
            if injected_ids:
                _remove_js_injection(driver, injected_ids)
        finally:
            if download_capture is not None:
                download_capture.close()


def _detect_captcha_type(driver: BrowserContext) -> str | None:
    """Detect the type of captcha present on the page.

    Returns:
        String identifying the captcha type, or None if not detected.
    """
    # Check for hCaptcha
    hcaptcha_elements = driver.find_elements(By.CSS_SELECTOR, ".h-captcha, iframe[src*='hcaptcha.com']")
    if hcaptcha_elements:
        logger.debug("hCaptcha detected on page")
        return "hcaptcha"

    # Check for reCAPTCHA
    recaptcha_elements = driver.find_elements(By.CSS_SELECTOR, ".g-recaptcha, iframe[src*='google.com/recaptcha']")
    if recaptcha_elements:
        logger.debug("reCAPTCHA detected on page")
        return "recaptcha"

    # Check for Turnstile (already handled separately, but for completeness)
    turnstile_elements = driver.find_elements(By.CSS_SELECTOR, "input[name='cf-turnstile-response'], #turnstile-wrapper")
    if turnstile_elements:
        logger.debug("Turnstile detected on page")
        return "turnstile"

    logger.debug("No specific captcha type detected")
    return None


def _post_request_raw(req: V1RequestBase, driver: BrowserContext) -> None:
    if req.url is None:
        raise RuntimeError("Request parameter 'url' is mandatory in request commands.")
    if req.postDataRaw is None:
        raise RuntimeError("Request parameter 'postDataRaw' is mandatory for raw POST requests.")

    target_url = req.url
    post_data = req.postDataRaw
    content_type = req.postDataContentType or "application/x-www-form-urlencoded"

    # Build headers dict for JavaScript
    headers_dict = {"Content-Type": content_type}
    if req.headers:
        for header in req.headers:
            if isinstance(header, dict) and "name" in header and "value" in header:
                headers_dict[header["name"]] = header["value"]
            elif isinstance(header, str) and ":" in header:
                name, value = header.split(":", 1)
                headers_dict[name.strip()] = value.strip()

    headers_json = json.dumps(headers_dict)

    # Navigate to the target URL first to establish the correct origin,
    # then perform the raw POST via asynchronous XHR. The response is kept in
    # window globals (status, headers, body) instead of being written into the
    # document, so the application page state is preserved and the real HTTP
    # status is available for the result.
    driver.get(target_url)

    script = f"""
    (function() {{
        var xhr = new XMLHttpRequest();
        xhr.open('POST', {json.dumps(target_url)}, true);
        var headers = {headers_json};
        for (var name in headers) {{
            if (headers.hasOwnProperty(name)) {{
                xhr.setRequestHeader(name, headers[name]);
            }}
        }}
        window.__flaresolverr_raw_post_xhr = xhr;
        xhr.onload = function() {{
            window.__flaresolverr_raw_post_status = xhr.status;
            window.__flaresolverr_raw_post_headers = xhr.getAllResponseHeaders();
            window.__flaresolverr_raw_post_body = xhr.responseText;
            window.__flaresolverr_raw_post_done = true;
        }};
        xhr.onerror = function() {{
            window.__flaresolverr_raw_post_error = 'Network error';
            window.__flaresolverr_raw_post_done = true;
        }};
        xhr.onabort = function() {{
            window.__flaresolverr_raw_post_error = 'Aborted';
            window.__flaresolverr_raw_post_done = true;
        }};
        try {{
            xhr.send({json.dumps(post_data)});
        }} catch (e) {{
            window.__flaresolverr_raw_post_error = e.toString();
            window.__flaresolverr_raw_post_done = true;
        }}
    }})();
    """

    driver.execute_script(script)

    # Wait for the script to complete
    wait_timeout = 60
    wait_start = time.time()
    completed = False
    while time.time() - wait_start < wait_timeout:
        try:
            done = driver.execute_script("return window.__flaresolverr_raw_post_done")
        except Exception:  # noqa: BLE001
            done = None
        if done:
            completed = True
            break
        time.sleep(0.1)

    if not completed:
        # Abort the in-flight XHR so a retained session does not keep a
        # still-running request, then surface an explicit timeout failure.
        _abort_pending_raw_post(driver)
        raise RuntimeError(f"Raw POST request did not complete within {wait_timeout} seconds.")

    error = driver.execute_script("return window.__flaresolverr_raw_post_error")
    if error:
        raise RuntimeError(f"Raw POST request failed: {error}")

    # Stash the completed result on the Python-side driver object so a later
    # challenge-resolution navigation cannot wipe the window globals holding
    # the response. `typeof` guards preserve a legitimate empty body, which
    # `|| null` would collapse into the page-source fallback.
    result = utils.retry_driver_read(
        lambda: driver.execute_script(
            "return {"
            "status: typeof window.__flaresolverr_raw_post_status === 'undefined' ? null : window.__flaresolverr_raw_post_status, "
            "headers: typeof window.__flaresolverr_raw_post_headers === 'undefined' ? null : window.__flaresolverr_raw_post_headers, "
            "body: typeof window.__flaresolverr_raw_post_body === 'undefined' ? null : window.__flaresolverr_raw_post_body};"
        )
    )
    if isinstance(result, dict):
        driver._flaresolverr_raw_post_result = result  # pyright: ignore[reportAttributeAccessIssue]


def _abort_pending_raw_post(driver: WebDriver | BrowserContext | None) -> None:
    """Abort a still-running postDataRaw XHR, if any.

    Called on request timeout/failure before the session lock is released —
    an XHR left running could still mutate session state after the API call
    already returned an error.
    """
    if driver is None:
        return
    try:
        driver.execute_script("try { if (window.__flaresolverr_raw_post_xhr) window.__flaresolverr_raw_post_xhr.abort(); } catch (e) {}")
    except Exception:  # noqa: BLE001
        logger.debug("Could not abort in-flight raw POST XHR")


def _post_request(req: V1RequestBase, driver: BrowserContext) -> None:
    if req.url is None:
        raise RuntimeError("Request parameter 'url' is mandatory in request commands.")
    if req.postDataRaw is not None:
        _post_request_raw(req, driver)
        return
    if req.postData is None:
        raise RuntimeError("Request parameter 'postData' is mandatory for POST requests.")
    post_form = f'<form id="hackForm" action="{escape(req.url, quote=True)}" method="POST">'
    query_string = req.postData.removeprefix("?")
    for name, value in parse_qsl(query_string, keep_blank_values=True):
        if name == "submit":
            continue
        post_form += f'<input type="text" name="{escape(name, quote=True)}" value="{escape(value, quote=True)}"><br>'
    post_form += "</form>"
    html_content = f"""
        <!DOCTYPE html>
        <html>
        <body>
            {post_form}
            <script>document.getElementById('hackForm').submit();</script>
        </body>
        </html>"""
    driver.get("data:text/html;charset=utf-8," + quote(html_content, safe=""))
