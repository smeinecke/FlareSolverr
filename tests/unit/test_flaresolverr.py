import json
import multiprocessing
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
from bottle import HTTPResponse

pytest.importorskip("func_timeout")
from flaresolverr import flaresolverr


def test_main_invokes_freeze_support_before_posix_startup(monkeypatch) -> None:
    """Frozen Linux children must be intercepted before starting the server.

    Python 3.14 uses forkserver by default on Unix, so multiprocessing support
    is required in frozen POSIX executables as well as on Windows.
    """

    class FreezeSupportCalled(Exception):
        pass

    class StartupContinued(Exception):
        pass

    def fake_freeze_support() -> None:
        raise FreezeSupportCalled

    def startup_continued() -> None:
        raise StartupContinued

    monkeypatch.setattr(multiprocessing, "freeze_support", fake_freeze_support)
    monkeypatch.setattr(flaresolverr.utils, "get_config_log_html", startup_continued)

    with pytest.raises(FreezeSupportCalled):
        runpy.run_path(str(Path(flaresolverr.__file__)), run_name="__main__")


def test_default_error_handler_returns_json_body(monkeypatch) -> None:
    fake_response = SimpleNamespace(content_type=None)
    monkeypatch.setattr(flaresolverr, "response", fake_response)

    bottle = flaresolverr.JSONErrorBottle()
    payload = bottle.default_error_handler(SimpleNamespace(body="Not found", status_code=404))

    assert fake_response.content_type == "application/json"
    assert json.loads(payload) == {"error": "Not found", "status_code": 404}


def test_index_returns_serialized_endpoint_response(monkeypatch) -> None:
    endpoint_value = object()
    monkeypatch.setattr(flaresolverr.flaresolverr_service, "index_endpoint", lambda: endpoint_value)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda value: {"wrapped": value is endpoint_value})

    assert flaresolverr.index() == {"wrapped": True}


def test_health_returns_serialized_endpoint_response(monkeypatch) -> None:
    endpoint_value = object()
    monkeypatch.setattr(flaresolverr.flaresolverr_service, "health_endpoint", lambda details=False: endpoint_value)
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(query=SimpleNamespace(get=lambda key, default="": default)))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda value: {"wrapped": value is endpoint_value})

    assert flaresolverr.health() == {"wrapped": True}


def test_health_passes_details_true_for_query_true(monkeypatch) -> None:
    captured = {"details": None}

    def fake_health_endpoint(details=False):
        captured["details"] = details
        return object()

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "health_endpoint", fake_health_endpoint)
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(query=SimpleNamespace(get=lambda key, default="": "true" if key == "details" else default)))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _value: {})

    flaresolverr.health()
    assert captured["details"] is True


def test_health_passes_details_true_for_query_1(monkeypatch) -> None:
    captured = {"details": None}

    def fake_health_endpoint(details=False):
        captured["details"] = details
        return object()

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "health_endpoint", fake_health_endpoint)
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(query=SimpleNamespace(get=lambda key, default="": "1" if key == "details" else default)))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _value: {})

    flaresolverr.health()
    assert captured["details"] is True


def test_health_passes_details_false_for_empty_query(monkeypatch) -> None:
    captured = {"details": None}

    def fake_health_endpoint(details=False):
        captured["details"] = details
        return object()

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "health_endpoint", fake_health_endpoint)
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(query=SimpleNamespace(get=lambda key, default="": default)))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _value: {})

    flaresolverr.health()
    assert captured["details"] is False


def test_controller_v1_uses_env_proxy_url_only(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", "http://proxy:8080")
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False, ok=True)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda res: {"ok": getattr(res, "ok", False)})

    result = flaresolverr.controller_v1()

    assert captured["req"].proxy == {"url": "http://proxy:8080"}
    assert result == {"ok": True}


def test_controller_v1_uses_env_proxy_with_credentials(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", "http://proxy:8080")
    monkeypatch.setattr(flaresolverr, "env_proxy_username", "user")
    monkeypatch.setattr(flaresolverr, "env_proxy_password", "pass")

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1()

    assert captured["req"].proxy == {"url": "http://proxy:8080", "username": "user", "password": "pass"}


def test_controller_v1_keeps_explicit_proxy_from_request(monkeypatch) -> None:
    explicit_proxy = {"url": "http://explicit:9999"}
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={"cmd": "request.get", "proxy": explicit_proxy}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", "http://env:8080")
    monkeypatch.setattr(flaresolverr, "env_proxy_username", "user")
    monkeypatch.setattr(flaresolverr, "env_proxy_password", "pass")

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1()

    assert captured["req"].proxy == explicit_proxy


def test_controller_v1_sets_500_status_when_error_flagged(monkeypatch) -> None:
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    fake_response = SimpleNamespace(status=200)
    monkeypatch.setattr(flaresolverr, "response", fake_response)
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: SimpleNamespace(__error_500__=True, message="err"))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda res: {"message": res.message})

    result = flaresolverr.controller_v1()

    assert fake_response.status == 500
    assert result == {"message": "err"}


def test_controller_v1_sets_429_status_when_limit_reached(monkeypatch) -> None:
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    fake_response = SimpleNamespace(status=200)
    monkeypatch.setattr(flaresolverr, "response", fake_response)
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: SimpleNamespace(__error_429__=True, message="too busy"))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda res: {"message": res.message})

    result = flaresolverr.controller_v1()

    assert fake_response.status == 429
    assert result == {"message": "too busy"}


def test_controller_v1_uses_session_header_when_body_empty(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda name: "header-session-123" if name == "X-FlareSolverr-Session" else None),
    )
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1()

    assert captured["req"].session == "header-session-123"


def test_controller_v1_rejects_conflicting_body_and_header_sessions(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(
            json={"cmd": "request.get", "session": "body-session-456"},
            get_header=lambda name: "header-session-123" if name == "X-FlareSolverr-Session" else None,
        ),
    )
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    result = flaresolverr.controller_v1()

    assert captured["req"] is None
    assert result["status"] == "error"
    assert "Conflicting session IDs" in result["message"]


def test_controller_v1_ignores_missing_session_header(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda _name: None),
    )
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1()

    assert captured["req"].session is None


def test_controller_v1_path_injects_cmd_from_url(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1_path("sessions", "create")

    assert captured["req"].cmd == "sessions.create"


def test_controller_v1_path_overrides_body_cmd(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda _name: None),
    )
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1_path("sessions", "destroy")

    assert captured["req"].cmd == "sessions.destroy"


def test_controller_v1_path_sets_500_status_when_error_flagged(monkeypatch) -> None:
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    fake_response = SimpleNamespace(status=200)
    monkeypatch.setattr(flaresolverr, "response", fake_response)
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: SimpleNamespace(__error_500__=True, message="err"))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda res: {"message": res.message})

    result = flaresolverr.controller_v1_path("request", "get")

    assert fake_response.status == 500
    assert result == {"message": "err"}


def test_controller_v1_path_sets_429_status_when_limit_reached(monkeypatch) -> None:
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    fake_response = SimpleNamespace(status=200)
    monkeypatch.setattr(flaresolverr, "response", fake_response)
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: SimpleNamespace(__error_429__=True, message="too busy"))
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda res: {"message": res.message})

    result = flaresolverr.controller_v1_path("request", "post")

    assert fake_response.status == 429
    assert result == {"message": "too busy"}


def test_controller_v1_sessions_create_explicit_route(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1_sessions_create()

    assert captured["req"].cmd == "sessions.create"


def test_controller_v1_sessions_destroy_explicit_route_uses_url_session(monkeypatch) -> None:
    captured = {"req": None}

    # DELETE requests often have no body (request.json is None)
    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(json=None, get_header=lambda _name: None),
    )
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1_sessions_destroy("url-session-456")

    assert captured["req"].cmd == "sessions.destroy"
    assert captured["req"].session == "url-session-456"


def test_controller_v1_sessions_destroy_rejects_conflicting_url_and_body_sessions(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(json={"session": "body-session-123"}, get_header=lambda _name: None),
    )
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    result = flaresolverr.controller_v1_sessions_destroy("url-session-456")

    assert captured["req"] is None
    assert result["status"] == "error"
    assert "Conflicting session IDs" in result["message"]


def test_controller_v1_request_get_explicit_route(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1_request_get()

    assert captured["req"].cmd == "request.get"


def test_controller_v1_request_post_explicit_route(monkeypatch) -> None:
    captured = {"req": None}

    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "response", SimpleNamespace(status=200))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_username", None)
    monkeypatch.setattr(flaresolverr, "env_proxy_password", None)

    def fake_controller(req):
        captured["req"] = req
        return SimpleNamespace(__error_500__=False)

    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", fake_controller)
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1_request_post()

    assert captured["req"].cmd == "request.post"


def test_v1_auth_disabled_by_default(monkeypatch) -> None:
    called = {"value": False}
    monkeypatch.setattr(flaresolverr, "api_token", None)
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda _name: None))
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(
        flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: called.__setitem__("value", True) or SimpleNamespace(__error_500__=False)
    )
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    flaresolverr.controller_v1()

    assert called["value"] is True


def test_v1_auth_rejects_missing_or_wrong_bearer(monkeypatch) -> None:
    monkeypatch.setattr(flaresolverr, "api_token", "secret-token")
    monkeypatch.setattr(flaresolverr, "request", SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda _name, _default=None: "Bearer wrong"))
    monkeypatch.setattr(flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: pytest.fail("unauthorized request reached dispatcher"))

    with pytest.raises(HTTPResponse) as exc_info:
        flaresolverr.controller_v1()

    assert exc_info.value.status_code == 401
    assert json.loads(exc_info.value.body)["status_code"] == 401


def test_v1_auth_accepts_configured_bearer(monkeypatch) -> None:
    called = {"value": False}
    monkeypatch.setattr(flaresolverr, "api_token", "secret-token")
    monkeypatch.setattr(
        flaresolverr,
        "request",
        SimpleNamespace(json={"cmd": "request.get"}, get_header=lambda name, _default=None: "Bearer secret-token" if name == "Authorization" else None),
    )
    monkeypatch.setattr(flaresolverr, "env_proxy_url", None)
    monkeypatch.setattr(
        flaresolverr.flaresolverr_service, "controller_v1_endpoint", lambda _req: called.__setitem__("value", True) or SimpleNamespace(__error_500__=False)
    )
    monkeypatch.setattr(flaresolverr.utils, "object_to_dict", lambda _res: {"ok": True})

    result = flaresolverr.controller_v1()

    assert called["value"] is True
    assert result == {"ok": True}
