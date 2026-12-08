"""Integration tests for owner-routed HAProxy session balancing."""

import json
import os
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

pytestmark = pytest.mark.integration


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _haproxy_available() -> bool:
    try:
        subprocess.run(["haproxy", "-v"], capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def _canonical(owner: str, fill: str = "0") -> str:
    return f"{owner}.v1.{fill * 32}"


class _EchoHandler(BaseHTTPRequestHandler):
    backend_id = "unknown"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"backend": self.backend_id}).encode())

    do_POST = do_GET


class _EchoServer:
    def __init__(self, backend_id: str, port: int):
        handler = type("Handler", (_EchoHandler,), {"backend_id": backend_id})
        self.server = HTTPServer(("127.0.0.1", port), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class _AgentHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.sendall(self.server.response_line.encode())  # type: ignore[attr-defined]
        finally:
            self.request.close()


class _AgentServer:
    def __init__(self, response_line: str, port: int):
        class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", port), _AgentHandler)
        self.server.response_line = response_line  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def set_state(self, response_line: str):
        self.server.response_line = response_line  # type: ignore[attr-defined]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class _HAProxyHarness:
    def __init__(self, test: unittest.TestCase):
        self.backend1 = _EchoServer("backend-1", _find_free_port())
        self.backend2 = _EchoServer("backend-2", _find_free_port())
        self.agent1 = _AgentServer("ready 100%\n", _find_free_port())
        self.agent2 = _AgentServer("ready 100%\n", _find_free_port())
        for item in (self.backend1, self.backend2, self.agent1, self.agent2):
            item.start()
        self.port = _find_free_port()
        self.cfg = tempfile.NamedTemporaryFile(mode="w", suffix=".cfg", delete=False)  # noqa: SIM115
        self.map_file = tempfile.NamedTemporaryFile(mode="w", suffix=".map", delete=False)  # noqa: SIM115
        self.map_file.write("fs1 fs1\nfs2 fs2\n")
        self.map_file.close()
        self.proc = None

    def config_text(self) -> str:
        return f"""global
    maxconn 4096

defaults
    mode http
    timeout connect 1s
    timeout client 5s
    timeout server 5s
    option httpchk GET /health
    http-check expect status 200

frontend fs
    bind 127.0.0.1:{self.port}
    acl has_id req.fhdr_cnt(X-FlareSolverr-Session) gt 0
    acl one_id req.fhdr_cnt(X-FlareSolverr-Session) eq 1
    acl valid_id req.fhdr(X-FlareSolverr-Session) -m reg ^[a-z0-9][a-z0-9-]{{0,23}}[.]v1[.][0-9a-f]{{32}}$
    http-request deny deny_status 400 if has_id !one_id
    http-request deny deny_status 400 if has_id !valid_id
    http-request set-var(txn.fs_server) req.fhdr(X-FlareSolverr-Session),field(1,.),map_str({self.map_file.name}) if has_id
    http-request deny deny_status 400 if has_id !{{ var(txn.fs_server) -m found }}
    use_backend owned if has_id
    default_backend placement

backend placement
    balance random
    server fs1 127.0.0.1:{self.backend1.server.server_port} check weight 100 agent-check agent-port {self.agent1.server.server_address[1]} agent-inter 200
    server fs2 127.0.0.1:{self.backend2.server.server_port} check weight 100 agent-check agent-port {self.agent2.server.server_address[1]} agent-inter 200

backend owned
    no option redispatch
    retries 0
    use-server %[var(txn.fs_server)] if {{ var(txn.fs_server) -m found }}
    server fs1 127.0.0.1:{self.backend1.server.server_port} check weight 0
    server fs2 127.0.0.1:{self.backend2.server.server_port} check weight 0
"""

    def start(self):
        self.cfg.write(self.config_text())
        self.cfg.close()
        self.proc = subprocess.Popen(["haproxy", "-f", self.cfg.name, "-db"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                requests.get(f"http://127.0.0.1:{self.port}/", timeout=0.3)
                return
            except requests.RequestException:
                time.sleep(0.1)
        self.stop()
        raise RuntimeError("HAProxy did not start")

    def reload(self):
        assert self.proc is not None
        self.proc.terminate()
        self.proc.wait(timeout=3)
        self.start()

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for item in (self.backend1, self.backend2, self.agent1, self.agent2):
            item.stop()
        for f in (self.cfg.name, self.map_file.name):
            try:
                os.unlink(f)
            except FileNotFoundError:
                pass


@pytest.mark.skipif(not _haproxy_available(), reason="haproxy binary not available")
class TestHAProxyOwnerRouting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.harness = _HAProxyHarness(cls)
        cls.harness.start()

    @classmethod
    def tearDownClass(cls):
        cls.harness.stop()

    def request(self, session=None):
        headers = {"X-FlareSolverr-Session": session} if session else {}
        return requests.get(f"http://127.0.0.1:{self.harness.port}/", headers=headers, timeout=3)

    def backend(self, session=None):
        res = self.request(session)
        self.assertEqual(res.status_code, 200)
        return res.json()["backend"]

    def test_owner_prefix_deterministically_selects_backend(self):
        for _ in range(8):
            self.assertEqual(self.backend(_canonical("fs1")), "backend-1")
            self.assertEqual(self.backend(_canonical("fs2", "1")), "backend-2")

    def test_malformed_and_unknown_owner_are_rejected_at_proxy(self):
        self.assertEqual(self.request("legacy").status_code, 400)
        self.assertEqual(self.request(_canonical("unknown")).status_code, 400)

    def test_headerless_requests_use_placement_pool(self):
        self.assertIn(self.backend(), {"backend-1", "backend-2"})

    def test_reload_keeps_same_owner_decision(self):
        first = self.backend(_canonical("fs1"))
        self.harness.reload()
        for _ in range(3):
            self.assertEqual(self.backend(_canonical("fs1")), first)

    def test_drained_owner_still_receives_existing_sessions_and_ready_recovers(self):
        self.harness.agent1.set_state("drain\n")
        time.sleep(0.8)
        self.assertEqual(self.backend(_canonical("fs1")), "backend-1")
        fresh = [self.backend() for _ in range(20)]
        self.assertNotIn("backend-1", fresh)
        self.harness.agent1.set_state("ready 100%\n")
        time.sleep(0.8)
        recovered = [self.backend() for _ in range(40)]
        self.assertIn("backend-1", recovered)


class TestHAProxyFlareSolverrEndToEnd(unittest.TestCase):
    """Real-cluster flow when HAPROXY_URL is provided by Docker CI."""

    @classmethod
    def setUpClass(cls):
        cls.base = os.environ.get("HAPROXY_URL", "").rstrip("/")
        if not cls.base:
            raise unittest.SkipTest("HAPROXY_URL not set")
        try:
            requests.get(f"{cls.base}/health", timeout=5)
        except requests.RequestException:
            raise unittest.SkipTest("HAProxy cluster not reachable")

    def _post(self, path, payload, session=None):
        headers = {"X-FlareSolverr-Session": session} if session else {}
        if session:
            payload = dict(payload, session=session)
        return requests.post(f"{self.base}{path}", json=payload, headers=headers, timeout=90)

    def test_create_reuse_destroy_and_missing_session_404(self):
        create = self._post("/v1/sessions/create", {})
        self.assertEqual(create.status_code, 200, create.text)
        body = create.json()
        session_id = body.get("session")
        self.assertRegex(session_id, r"^fs[12]\.v1\.[0-9a-f]{32}$")
        self.assertTrue(body.get("sessionCreated"))

        try:
            reuse = self._post(
                "/v1/request/get",
                {"cmd": "request.get", "url": "https://example.com", "maxTimeout": 30000},
                session=session_id,
            )
            self.assertEqual(reuse.status_code, 200, reuse.text)
            self.assertEqual(reuse.json().get("session"), session_id)
        finally:
            delete = requests.delete(
                f"{self.base}/v1/sessions/{session_id}",
                headers={"X-FlareSolverr-Session": session_id},
                timeout=20,
            )
            self.assertEqual(delete.status_code, 200, delete.text)

        missing = self._post(
            "/v1/request/get",
            {"cmd": "request.get", "url": "https://example.com", "maxTimeout": 1000},
            session=session_id,
        )
        self.assertEqual(missing.status_code, 404)
        self.assertIn("doesn't exist", missing.json().get("message", ""))

    def test_legacy_id_is_rejected(self):
        res = self._post("/v1/request/get", {"cmd": "request.get", "url": "https://example.com"}, session="legacy")
        self.assertEqual(res.status_code, 400)
