import json
import logging

logger = logging.getLogger(__name__)
import multiprocessing

multiprocessing.freeze_support()

import os
import secrets
import signal
import sys
import time
from typing import Any, cast

import certifi
from bottle import Bottle, HTTPResponse, ServerAdapter, request, response, run
from waitress import serve

from flaresolverr import agent_check, flaresolverr_service, session_routing, utils
from flaresolverr.bottle_plugins import prometheus_plugin
from flaresolverr.bottle_plugins.error_plugin import error_plugin
from flaresolverr.bottle_plugins.logger_plugin import logger_plugin
from flaresolverr.dtos import STATUS_ERROR, V1RequestBase


def _load_plugins() -> None:
    """Import every .py module in FLARESOLVERR_PLUGINS_DIR at startup.

    Each plugin module registers itself with SERVICE_MANAGER / SOLVER_MANAGER
    on import. Failures are logged and skipped so a broken plugin cannot stop
    the server."""
    plugins_dir = os.environ.get("FLARESOLVERR_PLUGINS_DIR", "").strip()
    if not plugins_dir:
        return
    import glob
    import importlib.util

    if not os.path.isdir(plugins_dir):
        # a typo here silently disables every plugin otherwise
        logger.error(f"FLARESOLVERR_PLUGINS_DIR does not exist: {plugins_dir}")
        return

    # late imports: the managers must be fully initialized before plugins
    # register against them, and importing them here keeps module import order
    # unaffected for embedders that never call _load_plugins.
    from flaresolverr.captcha_solvers import SOLVER_MANAGER
    from flaresolverr.services import SERVICE_MANAGER

    for path in sorted(glob.glob(os.path.join(plugins_dir, "*.py"))):
        name = f"flaresolverr_plugin_{os.path.splitext(os.path.basename(path))[0]}"
        # Snapshot the registration tables so a plugin that fails midway can be
        # rolled back completely: import failure must not leave half-initialized
        # services or solvers in the dispatch chain. Restoring the full table
        # (not just added keys) also undoes a failed plugin replacing an
        # existing registration.
        services_before = dict(SERVICE_MANAGER._services)
        solvers_before = dict(SOLVER_MANAGER._solvers)
        try:
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            logger.info(f"Loaded plugin: {path}")
        except (Exception, SystemExit) as e:  # noqa: BLE001
            # SystemExit is caught deliberately, not by accident: plugins are
            # trusted code, but the documented invariant is that a broken
            # plugin - including one that calls sys.exit or pulls in a library
            # that does - cannot stop the server. KeyboardInterrupt still
            # propagates: that is the operator stopping the process, not a
            # plugin defect.
            sys.modules.pop(name, None)
            SERVICE_MANAGER._services.clear()
            SERVICE_MANAGER._services.update(services_before)
            SOLVER_MANAGER._solvers.clear()
            SOLVER_MANAGER._solvers.update(solvers_before)
            logger.error(f"Failed to load plugin {path}: {e}")


env_proxy_url = os.environ.get("PROXY_URL", None)
env_proxy_username = os.environ.get("PROXY_USERNAME", None)
env_proxy_password = os.environ.get("PROXY_PASSWORD", None)
api_token = os.environ.get("API_TOKEN", None)


class JSONErrorBottle(Bottle):
    """
    Handle 404 errors
    """

    def default_error_handler(self, res) -> str:
        response.content_type = "application/json"
        return json.dumps({"error": res.body, "status_code": res.status_code})


app: Any = JSONErrorBottle()


@app.route("/")  # pyright: ignore[reportCallIssue]
def index() -> dict[str, Any]:
    """
    Show welcome message
    """
    res = flaresolverr_service.index_endpoint()
    return utils.object_to_dict(res)


@app.route("/health")  # pyright: ignore[reportCallIssue]
def health() -> dict[str, Any]:
    """
    Healthcheck endpoint.
    This endpoint is special because it doesn't print traces
    """
    details_raw = request.query.get("details", "").lower()  # pyright: ignore[reportAttributeAccessIssue]
    details = details_raw in ("true", "1")
    res = flaresolverr_service.health_endpoint(details=details)
    return utils.object_to_dict(res)


def _require_v1_auth() -> None:
    """Enforce optional bearer auth for /v1 without changing the default API."""
    if not api_token:
        return
    supplied = request.get_header("Authorization", "")
    expected = f"Bearer {api_token}"
    if not supplied or not secrets.compare_digest(supplied, expected):
        raise HTTPResponse(
            status=401,
            body=json.dumps({"error": 'Unauthorized. Send a valid token as "Authorization: Bearer <token>".', "status_code": 401}),
            headers={"Content-Type": "application/json"},
        )


def _v1_protocol_error(message: str, status_code: int = 400) -> dict[str, Any]:
    """Return a normal v1 error envelope for pre-dispatch protocol failures."""
    response.status = status_code
    now_ms = int(time.time() * 1000)
    return {
        "status": STATUS_ERROR,
        "message": "Error: " + message,
        "startTimestamp": now_ms,
        "endTimestamp": now_ms,
        "version": utils.get_flaresolverr_version(),
    }


def _session_header_values() -> list[str]:
    """Return all X-FlareSolverr-Session values, tolerating unit-test shims."""
    headers_obj = getattr(request, "headers", None)
    if headers_obj is not None and hasattr(headers_obj, "getall"):
        return list(headers_obj.getall(session_routing.SESSION_HEADER))
    get_header = getattr(request, "get_header", None)
    if get_header is None:
        return []
    value = get_header(session_routing.SESSION_HEADER)
    return [value] if value is not None else []


def _validate_session_representations(data: dict[str, Any], path_session: str | None = None) -> str | None:
    """Validate body/header/path session consistency and return the effective ID.

    Raises ValueError with a client-facing message for protocol violations.
    Canonical ownership/format validation happens in the service layer so direct
    service calls are subject to the same rules.
    """
    body_present = "session" in data
    body_session = data.get("session") if body_present else None
    header_values = _session_header_values()

    if len(header_values) > 1:
        raise ValueError(f"Ambiguous duplicate {session_routing.SESSION_HEADER} headers.")
    header_session = header_values[0] if header_values else None

    representations: list[tuple[str, str]] = []
    if body_present:
        if body_session is None or not isinstance(body_session, str) or body_session == "":
            raise ValueError("JSON field 'session' must be a non-empty canonical session ID when present.")
        representations.append(("body", body_session))
    if path_session is not None:
        if not isinstance(path_session, str) or path_session == "":
            raise ValueError("URL session must be a non-empty canonical session ID when present.")
        representations.append(("url", path_session))
    if header_session is not None:
        if not isinstance(header_session, str) or header_session == "":
            raise ValueError(f"Header '{session_routing.SESSION_HEADER}' must be a non-empty canonical session ID when present.")
        representations.append(("header", header_session))

    if not representations:
        data.pop("session", None)
        return None

    distinct = {value for _source, value in representations}
    if len(distinct) != 1:
        raise ValueError("Conflicting session IDs in JSON body, URL path and X-FlareSolverr-Session header; all supplied representations must be identical.")

    if session_routing.require_session_header_enabled() and (body_present or path_session is not None) and header_session is None:
        raise ValueError(
            f"Header '{session_routing.SESSION_HEADER}' is required for session-scoped requests in this deployment and must match the body/path session."
        )

    effective = representations[0][1]
    data["session"] = effective
    return effective


def _process_v1_request(data: dict[str, Any], path_session: str | None = None) -> dict[str, Any]:
    """Process a v1 API request: validate routing inputs, inject env, dispatch."""
    _require_v1_auth()
    try:
        _validate_session_representations(data, path_session=path_session)
    except ValueError as e:
        return _v1_protocol_error(str(e), status_code=400)

    if ("proxy" not in data or not data.get("proxy")) and env_proxy_url is not None and (env_proxy_username is None and env_proxy_password is None):
        logger.info("Using proxy URL ENV")
        data["proxy"] = {"url": env_proxy_url}
    if ("proxy" not in data or not data.get("proxy")) and env_proxy_url is not None and (env_proxy_username is not None or env_proxy_password is not None):
        logger.info("Using proxy URL, username & password ENVs")
        data["proxy"] = {"url": env_proxy_url, "username": env_proxy_username, "password": env_proxy_password}
    req = V1RequestBase(data)
    res = flaresolverr_service.controller_v1_endpoint(req)
    if getattr(res, "__error_400__", False):
        response.status = 400
    elif getattr(res, "__error_404__", False):
        response.status = 404
    elif getattr(res, "__error_429__", False):
        response.status = 429
    elif getattr(res, "__error_500__", False):
        response.status = 500
    return utils.object_to_dict(res)


@app.post("/v1")  # pyright: ignore[reportCallIssue]
def controller_v1() -> dict[str, Any]:
    """
    Controller v1 (cmd in JSON body).
    """
    request_json = cast(Any, request.json)
    data = cast(dict[str, Any], request_json if isinstance(request_json, dict) else {})
    return _process_v1_request(data)


@app.post("/v1/sessions/create")  # pyright: ignore[reportCallIssue]
def controller_v1_sessions_create() -> dict[str, Any]:
    """Create a session via REST path."""
    request_json = cast(Any, request.json)
    data = cast(dict[str, Any], request_json if isinstance(request_json, dict) else {})
    data["cmd"] = "sessions.create"
    return _process_v1_request(data)


@app.route("/v1/sessions/<session_id>", method="DELETE")  # pyright: ignore[reportCallIssue]
def controller_v1_sessions_destroy(session_id: str) -> dict[str, Any]:
    """Destroy a session via REST path (session from URL)."""
    request_json = cast(Any, request.json)
    data = cast(dict[str, Any], request_json if isinstance(request_json, dict) else {})
    data["cmd"] = "sessions.destroy"
    return _process_v1_request(data, path_session=session_id)


@app.post("/v1/request/get")  # pyright: ignore[reportCallIssue]
def controller_v1_request_get() -> dict[str, Any]:
    """Send a GET request via REST path."""
    request_json = cast(Any, request.json)
    data = cast(dict[str, Any], request_json if isinstance(request_json, dict) else {})
    data["cmd"] = "request.get"
    return _process_v1_request(data)


@app.post("/v1/request/post")  # pyright: ignore[reportCallIssue]
def controller_v1_request_post() -> dict[str, Any]:
    """Send a POST request via REST path."""
    request_json = cast(Any, request.json)
    data = cast(dict[str, Any], request_json if isinstance(request_json, dict) else {})
    data["cmd"] = "request.post"
    return _process_v1_request(data)


@app.post("/v1/<group>/<command>")  # pyright: ignore[reportCallIssue]
def controller_v1_path(group: str, command: str) -> dict[str, Any]:
    """
    Controller v1 (cmd derived from URL path).

    Generic catch-all for all other commands not covered by explicit routes above.
    Allows HAProxy and other load balancers to route requests based on URL path
    without needing to parse the JSON body or use special headers.

    Examples:
        POST /v1/sessions/list     -> cmd = "sessions.list"
        POST /v1/sessions/get      -> cmd = "sessions.get"
        POST /v1/sessions/eval     -> cmd = "sessions.eval"
        POST /v1/sessions/action   -> cmd = "sessions.action"
    """
    request_json = cast(Any, request.json)
    data = cast(dict[str, Any], request_json if isinstance(request_json, dict) else {})
    data["cmd"] = f"{group}.{command}"
    return _process_v1_request(data)


if __name__ == "__main__":
    # check python version

    # fix ssl certificates for compiled binaries
    # https://github.com/pyinstaller/pyinstaller/issues/7229
    # https://stackoverflow.com/q/55736855
    os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
    os.environ["SSL_CERT_FILE"] = certifi.where()

    # validate configuration
    log_level = os.environ.get("LOG_LEVEL", "info").upper()
    log_file = os.environ.get("LOG_FILE", None)
    log_html = utils.get_config_log_html()
    headless = utils.get_config_headless()
    browser_wait_timeout = utils.get_config_browser_wait_timeout()
    server_host = os.environ.get("HOST", "0.0.0.0")
    server_port = int(os.environ.get("PORT", "8191"))

    # configure logger
    logger_format = "%(asctime)s %(levelname)-8s %(message)s"
    if log_level == "DEBUG":
        logger_format = "%(asctime)s %(levelname)-8s ReqId %(thread)s %(message)s"
    if log_file:
        log_file = os.path.realpath(log_file)
        log_path = os.path.dirname(log_file)
        os.makedirs(log_path, exist_ok=True)
        logging.basicConfig(
            format=logger_format, level=log_level, datefmt="%Y-%m-%d %H:%M:%S", handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(log_file)]
        )
    else:
        logging.basicConfig(format=logger_format, level=log_level, datefmt="%Y-%m-%d %H:%M:%S", handlers=[logging.StreamHandler(sys.stdout)])

    # disable warning traces from urllib3
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    logging.getLogger("selenium.webdriver.remote.remote_connection").setLevel(logging.WARNING)
    logging.getLogger("undetected_chromedriver").setLevel(logging.WARNING)

    logger.info(f"FlareSolverr {utils.get_flaresolverr_version()}")
    if not api_token and server_host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning("API_TOKEN is not set; the /v1 command API is unauthenticated. Configure API_TOKEN when exposing this service beyond localhost.")
    logger.debug("Debug log enabled")

    # Disable core dumps process-wide before any browser is spawned, so
    # Chromium children inherit the limit (issue #257).
    utils.configure_core_dump_limit()

    # Get current OS for global variable
    utils.get_current_platform()

    # Clean up leftover temp dirs from previous crashed sessions before any
    # webdriver is created, so we don't accidentally delete data for still
    # running sessions in other processes.
    utils._cleanup_orphaned_temp_dirs()

    # Validate cluster/session ownership configuration before browser startup.
    instance_id = session_routing.get_instance_id()
    logger.info(f"FlareSolverr instance ID: {instance_id}")

    # load external plugins (FLARESOLVERR_PLUGINS_DIR): every .py module in the
    # directory is imported at startup and registers itself with the service /
    # solver managers.
    _load_plugins()

    # test browser installation
    flaresolverr_service.test_browser_installation()

    # start session cleanup thread
    flaresolverr_service.SESSIONS_STORAGE.start_cleanup(interval_seconds=30)

    # register signal handlers to gracefully destroy all sessions on shutdown
    def _shutdown_handler(signum, frame) -> None:
        sig_name = signal.Signals(signum).name
        logger.info(f"Received {sig_name}, shutting down and cleaning up sessions...")
        flaresolverr_service.SESSIONS_STORAGE.stop_cleanup()
        destroyed = flaresolverr_service.SESSIONS_STORAGE.destroy_all()
        if destroyed:
            logger.info(f"Destroyed {len(destroyed)} session(s) during shutdown.")
        utils.stop_xvfb_display()
        logger.info("Shutdown complete.")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown_handler)
    signal.signal(signal.SIGINT, _shutdown_handler)

    # start HAProxy agent-check TCP server (optional)
    agent_check_port = utils.get_config_agent_check_port()
    if agent_check_port:
        agent_check_host = utils.get_config_agent_check_host()
        agent_check.start_agent_check_server(agent_check_host, agent_check_port)

    # start bootle plugins
    # plugin order is important
    app.install(logger_plugin)
    app.install(error_plugin)
    prometheus_plugin.setup()
    app.install(prometheus_plugin.prometheus_plugin)

    # start webserver
    # default server 'wsgiref' does not support concurrent requests
    # https://github.com/FlareSolverr/FlareSolverr/issues/680
    # https://github.com/Pylons/waitress/issues/31
    if os.environ.get("FLARESOLVERR_SINGLE_THREADED", "").lower() in ("1", "true"):
        # single-threaded wsgiref for testing Playwright backends
        run(app, host=server_host, port=server_port, quiet=True)  # pyright: ignore[reportArgumentType]
    else:

        class WaitressServerPoll(ServerAdapter):
            def run(self, handler) -> None:
                max_parallel = utils.get_config_max_parallel_requests()
                kwargs: dict[str, Any] = {"asyncore_use_poll": True}
                if max_parallel:
                    # /v1 admission is capped by the semaphore, not the thread
                    # pool. With threads == max_parallel, long-running solves
                    # occupy every worker and /health//metrics queue behind
                    # them until a solve finishes - measured 20s+ latency under
                    # saturation, enough for orchestrator health checks to kill
                    # the container (issue #267). Headroom threads cost little
                    # while idle and keep the trivial endpoints responsive.
                    kwargs["threads"] = max_parallel + 4
                serve(handler, host=self.host, port=self.port, **kwargs)

        run(app, host=server_host, port=server_port, quiet=True, server=WaitressServerPoll)  # pyright: ignore[reportArgumentType]
