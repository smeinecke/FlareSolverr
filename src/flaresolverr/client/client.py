"""FlareSolverrClient for interacting with the FlareSolverr API."""

from __future__ import annotations

import logging
from typing import Any

import requests

from flaresolverr import session_routing

from .models import (
    Cookie,
    Header,
    HealthResponse,
    IndexResponse,
    ProxyConfig,
    V1Response,
)

logger = logging.getLogger(__name__)


class FlareSolverrError(Exception):
    """Exception raised for FlareSolverr API errors."""

    def __init__(self, message: str, response: V1Response | None = None):
        super().__init__(message)
        self.response = response


class _SessionManager:
    """Internal class for session management API calls."""

    def __init__(self, client: FlareSolverrClient):
        self._client = client

    def create(
        self,
        session_id: str | None = None,
        proxy: ProxyConfig | None = None,
        stealth: bool | None = None,
        stealth_mode: str | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        session_max_runtime: int | None = None,
        session_idle_timeout: int | None = None,
    ) -> V1Response:
        """Create a new browser session.

        Sessions retain cookies and persist browser state until destroyed.
        Using sessions speeds up requests since it avoids launching a new
        browser instance for every request.

        When running behind a load balancer, omit `session_id` so the create
        request can be placed on a backend with free capacity. The backend
        returns the canonical owner-encoded session ID, and this client sends
        that ID identically in the JSON body and X-FlareSolverr-Session header
        on subsequent requests. Explicit IDs are accepted only when they already
        use the canonical '<owner>.v1.<32 lowercase hex>' format.

        Args:
            session_id: Optional canonical session ID. Normally omitted so the server generates and returns one.
            proxy: Optional proxy configuration for this session.
            stealth: Optional boolean stealth toggle (legacy shorthand).
            stealth_mode: Optional stealth mode enum (off|standard|csp-safe).
            user_agent: Optional custom browser user agent for the session.
            accept_language: Optional Accept-Language override for the session.
            enabled_services: Optional list of challenge service names to enable for this session.
            session_max_runtime: Optional per-session max lifetime in seconds.
            session_idle_timeout: Optional per-session idle timeout in seconds.

        Returns:
            V1Response containing the session ID on success.

        Raises:
            FlareSolverrError: If the session cannot be created.
        """
        payload: dict[str, Any] = {}
        if proxy is not None:
            payload["proxy"] = proxy.to_dict()
        if stealth is not None:
            payload["stealth"] = stealth
        if stealth_mode is not None:
            payload["stealthMode"] = stealth_mode
        if user_agent is not None:
            payload["userAgent"] = user_agent
        if accept_language is not None:
            payload["acceptLanguage"] = accept_language
        if enabled_services is not None:
            payload["enabledServices"] = enabled_services
        if session_max_runtime is not None:
            payload["sessionMaxRuntime"] = session_max_runtime
        if session_idle_timeout is not None:
            payload["sessionIdleTimeout"] = session_idle_timeout

        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/create")

    def list(self) -> V1Response:
        """List all active sessions.

        Returns:
            V1Response containing the list of session IDs.
        """
        payload: dict[str, Any] = {}
        return self._client._post_v1(payload, path="/v1/sessions/list")

    def destroy(self, session_id: str) -> V1Response:
        """Destroy a browser session.

        Properly shuts down the browser instance and frees up resources.
        Always destroy sessions when you're done using them.

        Args:
            session_id: The session ID to destroy.

        Returns:
            V1Response confirming the session was removed.

        Raises:
            FlareSolverrError: If the session doesn't exist.
        """
        return self._client._delete(f"/v1/sessions/{session_id}", session=session_id)

    def get(self, session_id: str) -> V1Response:
        """Get current info from a session: URL, title, cookies, page source, userAgent.

        Args:
            session_id: The session ID to query.

        Returns:
            V1Response with session info in the `solution` field.
        """
        payload: dict[str, Any] = {}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/get")

    def eval(self, session_id: str, script: str) -> V1Response:
        """Execute JavaScript in a session and return the result.

        Args:
            session_id: The session ID to execute JS in.
            script: The JavaScript code to execute.

        Returns:
            V1Response with `solution.evalResult` containing the JS return value.
        """
        payload: dict[str, Any] = {"script": script}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/eval")

    def network(self, session_id: str) -> V1Response:
        """Retrieve Chrome DevTools performance/network logs from a session.

        Requires the session to have been created with performance logging enabled.

        Args:
            session_id: The session ID to retrieve logs from.

        Returns:
            V1Response with `solution.networkLogs` containing parsed CDP events.
        """
        payload: dict[str, Any] = {}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/network")

    def click(self, session_id: str, selector: str) -> V1Response:
        """Click an element in a session using an XPath selector.

        Args:
            session_id: The session ID to click in.
            selector: XPath selector for the element to click.

        Returns:
            V1Response confirming the click was performed.
        """
        payload: dict[str, Any] = {"selector": selector}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/click")

    def action(self, session_id: str, actions: list[dict]) -> V1Response:
        """Execute a list of browser actions in a session.

        Actions are the same format as used in request.get/actions. Supported types:
        - {"type": "fill", "selector": "//input", "value": "text"}
        - {"type": "click", "selector": "//button", "humanLike": false}
        - {"type": "wait_for", "selector": "//div"}
        - {"type": "wait", "seconds": 2}
        - {"type": "eval", "script": "return document.title", "returnResult": true}
        - {"type": "clear_context"}

        Args:
            session_id: The session ID to execute actions in.
            actions: List of action dicts.

        Returns:
            V1Response with the session state after actions complete.
        """
        payload: dict[str, Any] = {"actions": actions}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/action")

    def screenshot(self, session_id: str) -> V1Response:
        """Capture a screenshot of the current session page.

        Args:
            session_id: The session ID to capture.

        Returns:
            V1Response with `solution.screenshot` containing a Base64-encoded PNG.
        """
        payload: dict[str, Any] = {}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/screenshot")

    def clear(self, session_id: str) -> V1Response:
        """Clear the browser context of a session without closing it.

        Clears cookies, localStorage, sessionStorage, browser cache, IndexedDB,
        and unregisters service workers, then navigates to about:blank.

        Args:
            session_id: The session ID to clear.

        Returns:
            V1Response with the session state after clearing.
        """
        payload: dict[str, Any] = {}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/clear")

    def cdp(self, session_id: str, cdp: dict[str, Any]) -> V1Response:
        """Execute a Chrome DevTools Protocol (CDP) command on the session.

        Args:
            session_id: The session ID to target.
            cdp: Dictionary with "cmd" (CDP command name) and optional "params"
                 (dictionary of CDP command parameters).

        Returns:
            V1Response with `solution.evalResult` containing the CDP result.
        """
        payload: dict[str, Any] = {"cdp": cdp}
        return self._client._post_v1(payload, session=session_id, path="/v1/sessions/cdp")


class _RequestManager:
    """Internal class for request API calls (GET and POST)."""

    def __init__(self, client: FlareSolverrClient):
        self._client = client

    def get(
        self,
        url: str,
        *,
        session: str | None = None,
        session_ttl_minutes: int | None = None,
        session_max_runtime: int | None = None,
        session_idle_timeout: int | None = None,
        max_timeout: int = 60000,
        cookies: list[Cookie] | None = None,
        headers: list[Header] | None = None,
        return_only_cookies: bool = False,
        return_screenshot: bool = False,
        proxy: ProxyConfig | None = None,
        wait_in_seconds: int | None = None,
        disable_media: bool = False,
        tabs_till_verify: int | None = None,
        actions: list[dict] | None = None,
        captcha_solver: str | None = None,
        stealth: bool | None = None,
        stealth_mode: str | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        script_inject: list[dict] | None = None,
    ) -> V1Response:
        """Send a GET request through FlareSolverr.

        Args:
            url: The URL to request (mandatory).
            session: Optional session ID for persistent browser state.
            session_ttl_minutes: Optional TTL for automatic session rotation.
            session_max_runtime: Optional per-session max lifetime in seconds.
            session_idle_timeout: Optional per-session idle timeout in seconds.
            max_timeout: Maximum time in ms to wait for challenge resolution (default: 60000).
            cookies: Optional cookies to send with the request.
            headers: Optional custom HTTP headers.
            return_only_cookies: If True, only return cookies (no HTML, headers, etc.).
            return_screenshot: If True, capture a screenshot as base64 PNG.
            proxy: Optional proxy configuration.
            wait_in_seconds: Optional wait after solving challenge before returning.
            disable_media: If True, block images/CSS/fonts to speed up loading.
            tabs_till_verify: Fallback Tab count for Turnstile; a locatable checkbox is clicked directly.
            actions: Optional list of browser actions to perform after page load.
            captcha_solver: Optional captcha solver name (default: "default").
            stealth: Optional per-request stealth mode override.
            stealth_mode: Optional stealth mode enum override (off|standard|csp-safe).
            user_agent: Optional custom browser user agent override.
            accept_language: Optional Accept-Language override for this request.
            enabled_services: Optional list of challenge service names to enable for this request.

        Returns:
            V1Response containing the solution.

        Raises:
            FlareSolverrError: If the request fails or times out.
        """
        payload = self._build_payload(
            cmd="request.get",
            url=url,
            session_ttl_minutes=session_ttl_minutes,
            session_max_runtime=session_max_runtime,
            session_idle_timeout=session_idle_timeout,
            max_timeout=max_timeout,
            cookies=cookies,
            headers=headers,
            return_only_cookies=return_only_cookies,
            return_screenshot=return_screenshot,
            proxy=proxy,
            wait_in_seconds=wait_in_seconds,
            disable_media=disable_media,
            tabs_till_verify=tabs_till_verify,
            actions=actions,
            captcha_solver=captcha_solver,
            stealth=stealth,
            stealth_mode=stealth_mode,
            user_agent=user_agent,
            accept_language=accept_language,
            enabled_services=enabled_services,
            script_inject=script_inject,
        )
        return self._client._post_v1(payload, session=session, path="/v1/request/get")

    def post(
        self,
        url: str,
        post_data: str | None = None,
        *,
        post_data_raw: str | None = None,
        post_data_content_type: str | None = None,
        session: str | None = None,
        session_ttl_minutes: int | None = None,
        session_max_runtime: int | None = None,
        session_idle_timeout: int | None = None,
        max_timeout: int = 60000,
        cookies: list[Cookie] | None = None,
        headers: list[Header] | None = None,
        return_only_cookies: bool = False,
        return_screenshot: bool = False,
        proxy: ProxyConfig | None = None,
        wait_in_seconds: int | None = None,
        disable_media: bool = False,
        tabs_till_verify: int | None = None,
        actions: list[dict] | None = None,
        captcha_solver: str | None = None,
        stealth: bool | None = None,
        stealth_mode: str | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        script_inject: list[dict] | None = None,
    ) -> V1Response:
        """Send a POST request through FlareSolverr.

        Args:
            url: The URL to request (mandatory).
            post_data: Form data as application/x-www-form-urlencoded string (e.g., "a=b&c=d").
            post_data_raw: Raw body content sent without form encoding.
            post_data_content_type: Content-Type header for raw body (default: application/x-www-form-urlencoded).
            session: Optional session ID for persistent browser state.
            session_ttl_minutes: Optional TTL for automatic session rotation.
            session_max_runtime: Optional per-session max lifetime in seconds.
            session_idle_timeout: Optional per-session idle timeout in seconds.
            max_timeout: Maximum time in ms to wait for challenge resolution (default: 60000).
            cookies: Optional cookies to send with the request.
            headers: Optional custom HTTP headers.
            return_only_cookies: If True, only return cookies (no HTML, headers, etc.).
            return_screenshot: If True, capture a screenshot as base64 PNG.
            proxy: Optional proxy configuration.
            wait_in_seconds: Optional wait after solving challenge before returning.
            disable_media: If True, block images/CSS/fonts to speed up loading.
            actions: Optional list of browser actions to perform after page load.
            captcha_solver: Optional captcha solver name (default: "default").
            stealth: Optional per-request stealth mode override.
            stealth_mode: Optional stealth mode enum override (off|standard|csp-safe).
            user_agent: Optional custom browser user agent override.
            accept_language: Optional Accept-Language override for this request.
            enabled_services: Optional list of challenge service names to enable for this request.

        Returns:
            V1Response containing the solution.

        Raises:
            FlareSolverrError: If the request fails or times out.
        """
        payload = self._build_payload(
            cmd="request.post",
            url=url,
            post_data=post_data,
            post_data_raw=post_data_raw,
            post_data_content_type=post_data_content_type,
            session_ttl_minutes=session_ttl_minutes,
            session_max_runtime=session_max_runtime,
            session_idle_timeout=session_idle_timeout,
            max_timeout=max_timeout,
            cookies=cookies,
            headers=headers,
            return_only_cookies=return_only_cookies,
            return_screenshot=return_screenshot,
            proxy=proxy,
            wait_in_seconds=wait_in_seconds,
            disable_media=disable_media,
            tabs_till_verify=tabs_till_verify,
            actions=actions,
            captcha_solver=captcha_solver,
            stealth=stealth,
            stealth_mode=stealth_mode,
            user_agent=user_agent,
            accept_language=accept_language,
            enabled_services=enabled_services,
            script_inject=script_inject,
        )
        return self._client._post_v1(payload, session=session, path="/v1/request/post")

    def _build_payload(
        self,
        *,
        cmd: str,
        url: str,
        post_data: str | None = None,
        post_data_raw: str | None = None,
        post_data_content_type: str | None = None,
        session_ttl_minutes: int | None = None,
        session_max_runtime: int | None = None,
        session_idle_timeout: int | None = None,
        max_timeout: int = 60000,
        cookies: list[Cookie] | None = None,
        headers: list[Header] | None = None,
        return_only_cookies: bool = False,
        return_screenshot: bool = False,
        proxy: ProxyConfig | None = None,
        wait_in_seconds: int | None = None,
        disable_media: bool = False,
        tabs_till_verify: int | None = None,
        actions: list[dict] | None = None,
        captcha_solver: str | None = None,
        stealth: bool | None = None,
        stealth_mode: str | None = None,
        user_agent: str | None = None,
        accept_language: str | None = None,
        enabled_services: list[str] | None = None,
        script_inject: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Build the API request payload."""
        payload: dict[str, Any] = {
            "cmd": cmd,
            "url": url,
            "maxTimeout": max_timeout,
        }

        if post_data is not None:
            payload["postData"] = post_data
        if post_data_raw is not None:
            payload["postDataRaw"] = post_data_raw
        if post_data_content_type is not None:
            payload["postDataContentType"] = post_data_content_type
        if session_ttl_minutes is not None:
            payload["session_ttl_minutes"] = session_ttl_minutes
        if session_max_runtime is not None:
            payload["sessionMaxRuntime"] = session_max_runtime
        if session_idle_timeout is not None:
            payload["sessionIdleTimeout"] = session_idle_timeout
        if cookies is not None:
            payload["cookies"] = [{"name": c.name, "value": c.value} for c in cookies]
        if headers is not None:
            payload["headers"] = [h.to_dict() for h in headers]
        if return_only_cookies:
            payload["returnOnlyCookies"] = True
        if return_screenshot:
            payload["returnScreenshot"] = True
        if proxy is not None:
            payload["proxy"] = proxy.to_dict()
        if wait_in_seconds is not None:
            payload["waitInSeconds"] = wait_in_seconds
        if disable_media:
            payload["disableMedia"] = True
        if tabs_till_verify is not None:
            payload["tabs_till_verify"] = tabs_till_verify
        if actions is not None:
            payload["actions"] = actions
        if captcha_solver is not None:
            payload["captchaSolver"] = captcha_solver
        if stealth is not None:
            payload["stealth"] = stealth
        if stealth_mode is not None:
            payload["stealthMode"] = stealth_mode
        if user_agent is not None:
            payload["userAgent"] = user_agent
        if accept_language is not None:
            payload["acceptLanguage"] = accept_language
        if enabled_services is not None:
            payload["enabledServices"] = enabled_services
        if script_inject is not None:
            payload["scriptInject"] = script_inject

        return payload


class FlareSolverrClient:
    """Client for interacting with the FlareSolverr API.

    This client provides a Pythonic interface to all FlareSolverr API endpoints,
    including session management, GET/POST requests, and health checks.

    Attributes:
        base_url: The base URL of the FlareSolverr service.
        timeout: HTTP timeout for API requests in seconds.

    Example:
        >>> client = FlareSolverrClient("http://localhost:8191")
        >>> response = client.request.get("https://example.com")
        >>> print(response.solution.response)
    """

    def __init__(self, base_url: str = "http://localhost:8191", timeout: float = 120.0, api_token: str | None = None):
        """Initialize the FlareSolverr client.

        Args:
            base_url: The base URL of the FlareSolverr service (default: http://localhost:8191).
            timeout: HTTP timeout for API requests in seconds (default: 120).
            api_token: Optional bearer token required by servers configured with API_TOKEN.
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.api_token = api_token
        self.sessions = _SessionManager(self)
        self.request = _RequestManager(self)

    def _request_headers(self, session: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        if session is not None:
            session_routing.parse_session_id(session)
            headers[session_routing.SESSION_HEADER] = session
        return headers

    def health(self, details: bool = False) -> HealthResponse:
        """Check the health status of the FlareSolverr service.

        Args:
            details: If True, include active requests and open session metadata.

        Returns:
            HealthResponse with status "ok" if the service is healthy.

        Raises:
            requests.RequestException: If the health check fails.
        """
        url = f"{self.base_url}/health"
        params = {"details": "true"} if details else None
        response = requests.get(url, params=params, timeout=self.timeout)
        response.raise_for_status()
        return HealthResponse.from_dict(response.json())

    def index(self) -> IndexResponse:
        """Get the FlareSolverr service information.

        Returns:
            IndexResponse containing the version and user agent string.

        Raises:
            requests.RequestException: If the request fails.
        """
        url = f"{self.base_url}/"
        response = requests.get(url, timeout=self.timeout)
        response.raise_for_status()
        return IndexResponse.from_dict(response.json())

    def _post_v1(self, payload: dict[str, Any], session: str | None = None, path: str | None = None) -> V1Response:
        """Internal method to POST to a v1 API endpoint.

        Args:
            payload: The JSON payload to send.
            session: Optional session ID to send via X-FlareSolverr-Session header.
            path: Optional URL path (e.g., "/v1/sessions/create"). Defaults to "/v1".

        Returns:
            Parsed V1Response.

        Raises:
            FlareSolverrError: If the API returns an error status.
            requests.RequestException: If the HTTP request fails.
        """
        url = f"{self.base_url}{path or '/v1'}"
        headers = self._request_headers(session)
        if session is not None:
            existing = payload.get("session")
            if existing is not None and existing != session:
                raise ValueError("payload session and header session differ")
            payload["session"] = session

        logger.debug(f"POST {url} with payload: {payload}")
        response = requests.post(url, headers=headers, json=payload, timeout=self.timeout)

        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            response.raise_for_status()
            raise FlareSolverrError(f"Invalid JSON response: {response.text}")

        v1_response = V1Response.from_dict(data)

        if not v1_response.is_ok:
            raise FlareSolverrError(v1_response.message or "Unknown API error", v1_response)

        return v1_response

    def _delete(self, path: str, session: str | None = None) -> V1Response:
        """Internal method to DELETE a v1 API endpoint.

        Args:
            path: URL path (e.g., "/v1/sessions/my-id").
            session: Optional session ID to send via X-FlareSolverr-Session header.

        Returns:
            Parsed V1Response.

        Raises:
            FlareSolverrError: If the API returns an error status.
            requests.RequestException: If the HTTP request fails.
        """
        url = f"{self.base_url}{path}"
        headers = self._request_headers(session)

        logger.debug(f"DELETE {url}")
        response = requests.delete(url, headers=headers, timeout=self.timeout)

        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            response.raise_for_status()
            raise FlareSolverrError(f"Invalid JSON response: {response.text}")

        v1_response = V1Response.from_dict(data)

        if not v1_response.is_ok:
            raise FlareSolverrError(v1_response.message or "Unknown API error", v1_response)

        return v1_response
