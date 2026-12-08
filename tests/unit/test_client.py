"""Unit tests for the FlareSolverr Python client library."""

import inspect
from unittest.mock import MagicMock, patch

import pytest
import requests

from flaresolverr.client import ActionQueue, FlareSolverrClient, FlareSolverrError
from flaresolverr.client.models import (
    Action,
    Cookie,
    Header,
    HealthResponse,
    IndexResponse,
    ProxyConfig,
    V1Response,
)

CANONICAL_SESSION_ID = "fs1.v1." + "0" * 32


# ---------------------------------------------------------------------------
# ActionQueue
# ---------------------------------------------------------------------------


class TestActionQueue:
    def test_empty_queue(self):
        q = ActionQueue()
        assert len(q) == 0
        assert not q
        assert q.build() == []

    def test_wait(self):
        result = ActionQueue().wait(2.5).build()
        assert result == [{"type": "wait", "seconds": 2.5}]

    def test_fill(self):
        result = ActionQueue().fill("//input[@id='email']", "user@example.com").build()
        assert result == [{"type": "fill", "selector": "//input[@id='email']", "value": "user@example.com"}]

    def test_click_default(self):
        result = ActionQueue().click("//button").build()
        assert result == [{"type": "click", "selector": "//button"}]

    def test_click_human_like(self):
        result = ActionQueue().click("//button", human_like=True).build()
        assert result == [{"type": "click", "selector": "//button", "humanLike": True}]

    def test_wait_for(self):
        result = ActionQueue().wait_for("//div[@id='result']").build()
        assert result == [{"type": "wait_for", "selector": "//div[@id='result']"}]

    def test_eval(self):
        result = ActionQueue().eval("return document.title").build()
        assert result == [{"type": "eval", "script": "return document.title"}]

    def test_clear_context(self):
        result = ActionQueue().clear_context().build()
        assert result == [{"type": "clear_context"}]

    def test_chaining(self):
        result = ActionQueue().wait(1).fill("//input[@id='u']", "user").click("//button").wait_for("//div[@id='ok']").build()
        assert len(result) == 4
        assert result[0]["type"] == "wait"
        assert result[1]["type"] == "fill"
        assert result[2]["type"] == "click"
        assert result[3]["type"] == "wait_for"

    def test_internals_use_action_objects(self):
        q = ActionQueue().wait(1).fill("//x", "y").click("//btn")
        assert all(isinstance(a, Action) for a in q._actions)

    def test_build_returns_dicts(self):
        result = ActionQueue().wait(1).build()
        assert isinstance(result[0], dict)

    def test_build_returns_copy(self):
        q = ActionQueue().wait(1)
        a = q.build()
        a.append({"type": "extra"})
        assert len(q.build()) == 1

    def test_clear(self):
        q = ActionQueue().wait(1).fill("//x", "y")
        q.clear()
        assert len(q) == 0

    def test_bool_true(self):
        assert ActionQueue().wait(1)

    def test_bool_false(self):
        assert not ActionQueue()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TestAction:
    def test_fill_to_dict(self):
        a = Action(type="fill", selector="//input", value="hello")
        assert a.to_dict() == {"type": "fill", "selector": "//input", "value": "hello"}

    def test_click_human_like_to_dict(self):
        a = Action(type="click", selector="//btn", humanLike=True)
        assert a.to_dict() == {"type": "click", "selector": "//btn", "humanLike": True}

    def test_click_default_omits_human_like(self):
        a = Action(type="click", selector="//btn")
        assert "humanLike" not in a.to_dict()

    def test_wait_to_dict(self):
        a = Action(type="wait", seconds=2.5)
        assert a.to_dict() == {"type": "wait", "seconds": 2.5}

    def test_wait_for_to_dict(self):
        a = Action(type="wait_for", selector="//div")
        assert a.to_dict() == {"type": "wait_for", "selector": "//div"}


class TestCookie:
    def test_required_fields_only(self):
        c = Cookie(name="session", value=CANONICAL_SESSION_ID)
        assert c.name == "session"
        assert c.value == CANONICAL_SESSION_ID
        assert c.domain == ""
        assert c.path == "/"

    def test_full_construction(self):
        c = Cookie(name="cf", value="tok", domain=".example.com", path="/", secure=True)
        assert c.domain == ".example.com"
        assert c.secure is True

    def test_from_dict_full(self):
        data = {
            "name": "cf_clearance",
            "value": "xyz",
            "domain": ".example.com",
            "path": "/",
            "expires": 9999999999.0,
            "size": 40,
            "httpOnly": False,
            "secure": True,
            "session": False,
            "sameSite": "None",
        }
        c = Cookie.from_dict(data)
        assert c.name == "cf_clearance"
        assert c.value == "xyz"
        assert c.domain == ".example.com"
        assert c.secure is True
        assert c.sameSite == "None"

    def test_from_dict_minimal(self):
        c = Cookie.from_dict({"name": "x", "value": "y"})
        assert c.name == "x"
        assert c.domain == ""
        assert c.path == "/"


class TestProxyConfig:
    def test_to_dict_url_only(self):
        p = ProxyConfig(url="http://proxy:8080")
        assert p.to_dict() == {"url": "http://proxy:8080"}

    def test_to_dict_with_credentials(self):
        p = ProxyConfig(url="http://proxy:8080", username="u", password="p")
        d = p.to_dict()
        assert d["username"] == "u"
        assert d["password"] == "p"


class TestHeader:
    def test_to_dict(self):
        h = Header(name="X-Custom", value="value123")
        assert h.to_dict() == {"name": "X-Custom", "value": "value123"}


class TestV1Response:
    def _make_response_dict(self, **overrides):
        base = {
            "status": "ok",
            "message": "Challenge not detected!",
            "solution": {
                "url": "https://example.com",
                "status": 200,
                "headers": {},
                "response": "<html>...</html>",
                "cookies": [{"name": "cf", "value": "tok", "domain": ".example.com", "path": "/"}],
                "userAgent": "Mozilla/5.0",
            },
            "startTimestamp": 1000,
            "endTimestamp": 2000,
            "version": "3.5.2",
        }
        base.update(overrides)
        return base

    def test_is_ok(self):
        r = V1Response.from_dict(self._make_response_dict())
        assert r.is_ok is True

    def test_is_not_ok(self):
        r = V1Response.from_dict(self._make_response_dict(status="error"))
        assert r.is_ok is False

    def test_solution_parsed(self):
        r = V1Response.from_dict(self._make_response_dict())
        assert r.solution is not None
        assert r.solution.url == "https://example.com"
        assert r.solution.status == 200
        assert len(r.solution.cookies) == 1
        assert r.solution.cookies[0].name == "cf"

    def test_no_solution(self):
        r = V1Response.from_dict({"status": "ok", "message": "Session created.", "session": "abc"})
        assert r.solution is None
        assert r.session == "abc"

    def test_sessions_list(self):
        r = V1Response.from_dict({"status": "ok", "message": "", "sessions": ["s1", "s2"]})
        assert r.sessions == ["s1", "s2"]

    def test_turnstile_token(self):
        d = self._make_response_dict()
        d["solution"]["turnstile_token"] = "token123"
        r = V1Response.from_dict(d)
        assert r.solution is not None
        assert r.solution.turnstile_token == "token123"


class TestHealthResponse:
    def test_from_dict(self):
        h = HealthResponse.from_dict({"status": "ok"})
        assert h.status == "ok"


class TestIndexResponse:
    def test_from_dict(self):
        i = IndexResponse.from_dict({"msg": "FlareSolverr is ready!", "version": "3.5.2", "userAgent": "Mozilla/5.0"})
        assert i.msg == "FlareSolverr is ready!"
        assert i.version == "3.5.2"


# ---------------------------------------------------------------------------
# FlareSolverrClient - _build_payload
# ---------------------------------------------------------------------------


class TestRequestManagerPayload:
    def setup_method(self):
        self.client = FlareSolverrClient("http://localhost:8191")

    def _build_get_payload(self, **kwargs):
        return self.client.request._build_payload(cmd="request.get", url="https://example.com", **kwargs)

    def test_minimal_payload(self):
        p = self._build_get_payload()
        assert p == {"cmd": "request.get", "url": "https://example.com", "maxTimeout": 60000}

    def test_post_data(self):
        p = self.client.request._build_payload(cmd="request.post", url="https://x.com", post_data="a=1&b=2")
        assert p["postData"] == "a=1&b=2"

    def test_session_not_in_payload(self):
        p = self._build_get_payload()
        assert "session" not in p

    def test_cookies_serialized(self):
        c = Cookie(name="x", value="y")
        p = self._build_get_payload(cookies=[c])
        assert p["cookies"] == [{"name": "x", "value": "y"}]

    def test_headers_serialized(self):
        h = Header(name="Accept", value="text/html")
        p = self._build_get_payload(headers=[h])
        assert p["headers"] == [{"name": "Accept", "value": "text/html"}]

    def test_return_flags(self):
        p = self._build_get_payload(return_only_cookies=True, return_screenshot=True)
        assert p["returnOnlyCookies"] is True
        assert p["returnScreenshot"] is True

    def test_proxy(self):
        proxy = ProxyConfig(url="http://proxy:8080", username="u", password="p")
        p = self._build_get_payload(proxy=proxy)
        assert p["proxy"] == {"url": "http://proxy:8080", "username": "u", "password": "p"}

    def test_disable_media(self):
        p = self._build_get_payload(disable_media=True)
        assert p["disableMedia"] is True

    def test_disable_media_false_omitted(self):
        p = self._build_get_payload(disable_media=False)
        assert "disableMedia" not in p

    def test_tabs_till_verify(self):
        p = self._build_get_payload(tabs_till_verify=3)
        assert p["tabs_till_verify"] == 3

    def test_actions(self):
        actions = ActionQueue().click("//button").build()
        p = self._build_get_payload(actions=actions)
        assert p["actions"] == [{"type": "click", "selector": "//button"}]

    def test_captcha_solver(self):
        p = self._build_get_payload(captcha_solver="2captcha")
        assert p["captchaSolver"] == "2captcha"

    def test_stealth(self):
        p = self._build_get_payload(stealth=True)
        assert p["stealth"] is True

    def test_stealth_mode(self):
        p = self._build_get_payload(stealth_mode="csp-safe")
        assert p["stealthMode"] == "csp-safe"

    def test_user_agent(self):
        p = self._build_get_payload(user_agent="Mozilla/5.0 Test UA")
        assert p["userAgent"] == "Mozilla/5.0 Test UA"

    def test_stealth_none_omitted(self):
        p = self._build_get_payload()
        assert "stealth" not in p

    def test_post_method_has_tabs_till_verify(self):
        """post() exposes tabs_till_verify just like get()."""
        sig = inspect.signature(self.client.request.post)
        assert "tabs_till_verify" in sig.parameters


# ---------------------------------------------------------------------------
# FlareSolverrClient - HTTP layer (mocked)
# ---------------------------------------------------------------------------


class TestFlareSolverrClientHTTP:
    def _make_ok_response(self):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Challenge not detected!",
            "solution": {
                "url": "https://example.com",
                "status": 200,
                "headers": {},
                "response": "<html>hi</html>",
                "cookies": [],
                "userAgent": "Mozilla/5.0",
            },
            "startTimestamp": 1000,
            "endTimestamp": 2000,
            "version": "3.5.2",
        }
        mock_resp.raise_for_status = MagicMock()
        return mock_resp

    def test_get_request_posts_to_path_endpoint(self):
        client = FlareSolverrClient("http://localhost:8191")
        with patch("flaresolverr.client.client.requests.post") as mock_post:
            mock_post.return_value = self._make_ok_response()
            response = client.request.get("https://example.com")

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        assert call_kwargs[0][0] == "http://localhost:8191/v1/request/get"
        assert call_kwargs[1]["json"]["url"] == "https://example.com"
        assert response.is_ok

    def test_post_request(self):
        client = FlareSolverrClient("http://localhost:8191")
        with patch("flaresolverr.client.client.requests.post") as mock_post:
            mock_post.return_value = self._make_ok_response()
            client.request.post("https://example.com/login", "user=x&pass=y")

        call_kwargs = mock_post.call_args
        assert call_kwargs[0][0] == "http://localhost:8191/v1/request/post"
        payload = call_kwargs[1]["json"]
        assert payload["postData"] == "user=x&pass=y"

    def test_api_token_adds_bearer_header(self):
        client = FlareSolverrClient("http://localhost:8191", api_token="secret-token")
        with patch("flaresolverr.client.client.requests.post") as mock_post:
            mock_post.return_value = self._make_ok_response()
            client.request.get("https://example.com")

        headers = mock_post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer secret-token"
        assert headers["Content-Type"] == "application/json"

    def test_api_token_adds_bearer_header_to_delete(self):
        client = FlareSolverrClient("http://localhost:8191", api_token="secret-token")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "The session has been removed."}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.delete", return_value=mock_resp) as mock_delete:
            client.sessions.destroy(CANONICAL_SESSION_ID)

        headers = mock_delete.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer secret-token"
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID

    def test_error_status_raises(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "error", "message": "Timeout after 60 seconds."}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp), pytest.raises(FlareSolverrError) as exc_info:
            client.request.get("https://example.com")
        assert "Timeout" in str(exc_info.value)
        assert exc_info.value.response is not None

    def test_http_error_propagates(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.side_effect = ValueError("No JSON")
        mock_resp.raise_for_status.side_effect = requests.HTTPError("503")
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp), pytest.raises(requests.HTTPError):
            client.request.get("https://example.com")

    def test_health_endpoint(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok"}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.get", return_value=mock_resp) as mock_get:
            health = client.health()
        mock_get.assert_called_once_with("http://localhost:8191/health", params=None, timeout=120.0)
        assert health.status == "ok"

    def test_health_endpoint_with_details(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "activeRequests": [], "sessions": []}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.get", return_value=mock_resp) as mock_get:
            health = client.health(details=True)
        mock_get.assert_called_once_with("http://localhost:8191/health", params={"details": "true"}, timeout=120.0)
        assert health.status == "ok"

    def test_index_endpoint(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"msg": "FlareSolverr is ready!", "version": "3.5.2", "userAgent": "Mozilla/5.0"}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.get", return_value=mock_resp):
            idx = client.index()
        assert idx.version == "3.5.2"

    def test_base_url_trailing_slash_stripped(self):
        client = FlareSolverrClient("http://localhost:8191/")
        assert client.base_url == "http://localhost:8191"

    def test_session_create_with_explicit_id(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "Session created.", "session": CANONICAL_SESSION_ID}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.create(CANONICAL_SESSION_ID)
        assert r.session == CANONICAL_SESSION_ID
        headers = mock_post.call_args[1]["headers"]
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        payload = mock_post.call_args[1]["json"]
        assert payload["session"] == CANONICAL_SESSION_ID

    def test_session_create_omits_id_for_server_placement(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "Session created.", "session": "auto-id"}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.create()
        assert r.session == "auto-id"
        headers = mock_post.call_args[1]["headers"]
        assert "X-FlareSolverr-Session" not in headers
        payload = mock_post.call_args[1]["json"]
        assert "session" not in payload

    def test_session_create_with_stealth(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "Session created.", "session": CANONICAL_SESSION_ID}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            client.sessions.create(CANONICAL_SESSION_ID, stealth=True)
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["session"] == CANONICAL_SESSION_ID
        assert payload["stealth"] is True

    def test_session_create_with_stealth_mode(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "Session created.", "session": CANONICAL_SESSION_ID}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            client.sessions.create(CANONICAL_SESSION_ID, stealth_mode="csp-safe")
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["session"] == CANONICAL_SESSION_ID
        assert payload["stealthMode"] == "csp-safe"

    def test_session_create_with_user_agent(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "Session created.", "session": CANONICAL_SESSION_ID}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            client.sessions.create(CANONICAL_SESSION_ID, user_agent="Mozilla/5.0 Test UA")
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["session"] == CANONICAL_SESSION_ID
        assert payload["userAgent"] == "Mozilla/5.0 Test UA"

    def test_session_create_stealth(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "Session created.", "session": CANONICAL_SESSION_ID}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            client.sessions.create(CANONICAL_SESSION_ID, stealth=True, stealth_mode="csp-safe")
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["stealth"] is True
        assert payload["stealthMode"] == "csp-safe"
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["session"] == CANONICAL_SESSION_ID

    def test_session_destroy(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "The session has been removed."}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.delete", return_value=mock_resp) as mock_delete:
            client.sessions.destroy(CANONICAL_SESSION_ID)
        url = mock_delete.call_args[0][0]
        headers = mock_delete.call_args[1]["headers"]
        assert "/v1/sessions/" + CANONICAL_SESSION_ID in url
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID

    def test_session_clear(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Session context cleared successfully.",
            "solution": {
                "url": "about:blank",
                "title": "",
                "cookies": [],
            },
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.clear(CANONICAL_SESSION_ID)
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert r.solution.url == "about:blank"

    def test_session_list(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": "ok", "message": "", "sessions": ["s1", "s2"]}
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp):
            r = client.sessions.list()
        assert r.sessions == ["s1", "s2"]

    def test_session_get(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Session info retrieved successfully.",
            "solution": {
                "url": "https://example.com",
                "title": "Example",
                "response": "<html></html>",
                "cookies": [],
                "userAgent": "Mozilla/5.0",
            },
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.get(CANONICAL_SESSION_ID)
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert r.solution.url == "https://example.com"
        assert r.solution.title == "Example"

    def test_session_eval(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Script executed successfully.",
            "solution": {"evalResult": "Test Title", "url": "https://example.com", "cookies": []},
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.eval(CANONICAL_SESSION_ID, "return document.title")
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["script"] == "return document.title"
        assert r.solution.evalResult == "Test Title"

    def test_session_network(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Retrieved 42 network log entries.",
            "solution": {"networkLogs": [{"method": "Network.requestWillBeSent"}], "url": "https://example.com"},
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.network(CANONICAL_SESSION_ID)
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert len(r.solution.networkLogs) == 1

    def test_session_click(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Element clicked successfully.",
            "solution": {"url": "https://example.com", "cookies": []},
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.click(CANONICAL_SESSION_ID, "//button")
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["selector"] == "//button"
        assert r.solution.url == "https://example.com"

    def test_session_action(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Actions executed successfully.",
            "solution": {"url": "https://example.com", "cookies": []},
        }
        mock_resp.raise_for_status = MagicMock()
        actions = [{"type": "wait", "seconds": 1}]
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.action(CANONICAL_SESSION_ID, actions)
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["actions"] == actions
        assert r.solution.url == "https://example.com"

    def test_session_screenshot(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "Screenshot captured successfully.",
            "solution": {
                "screenshot": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
                "url": "https://example.com",
            },
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.screenshot(CANONICAL_SESSION_ID)
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert r.solution.screenshot.startswith("iVBOR")

    def test_session_cdp(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "CDP command executed successfully.",
            "solution": {"evalResult": {"result": {}}, "url": "https://example.com"},
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.cdp(CANONICAL_SESSION_ID, {"cmd": "Page.addScriptToEvaluateOnNewDocument", "params": {"source": "console.log('hi')"}})
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["cdp"] == {"cmd": "Page.addScriptToEvaluateOnNewDocument", "params": {"source": "console.log('hi')"}}
        assert r.solution.evalResult == {"result": {}}

    def test_session_cdp_without_params(self):
        client = FlareSolverrClient("http://localhost:8191")
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "ok",
            "message": "CDP command executed successfully.",
            "solution": {"evalResult": {}, "url": "https://example.com"},
        }
        mock_resp.raise_for_status = MagicMock()
        with patch("flaresolverr.client.client.requests.post", return_value=mock_resp) as mock_post:
            r = client.sessions.cdp(CANONICAL_SESSION_ID, {"cmd": "Runtime.enable"})
        payload = mock_post.call_args[1]["json"]
        headers = mock_post.call_args[1]["headers"]
        assert payload["session"] == CANONICAL_SESSION_ID
        assert headers["X-FlareSolverr-Session"] == CANONICAL_SESSION_ID
        assert payload["cdp"] == {"cmd": "Runtime.enable"}
        assert r.solution.evalResult == {}
