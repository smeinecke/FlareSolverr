"""Integration tests for owner-routed HAProxy session balancing."""

import csv
import http.client
import io
import json
import os
import shutil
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
    """Whether echo tests can launch HAProxy locally or through Docker."""
    if shutil.which("haproxy"):
        try:
            subprocess.run(["haproxy", "-v"], capture_output=True, check=True)
            return True
        except subprocess.CalledProcessError:
            pass
    return shutil.which("docker") is not None


def _canonical(owner: str, fill: str = "0") -> str:
    return f"{owner}.v1.{fill * 32}"


class _EchoHandler(BaseHTTPRequestHandler):
    backend_id = "unknown"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path == "/health" and not self.healthy:
            self.send_response(500)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"backend": self.backend_id}).encode())

    do_POST = do_GET


class _EchoServer:
    def __init__(self, backend_id: str, port: int):
        handler = type("Handler", (_EchoHandler,), {"backend_id": backend_id, "healthy": True})
        self.handler = handler
        self.server = HTTPServer(("127.0.0.1", port), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def set_healthy(self, healthy: bool):
        self.handler.healthy = healthy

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
        os.chmod(self.map_file.name, 0o644)
        self.proc = None
        self.docker_name = f"flaresolverr-haproxy-echo-{os.getpid()}-{self.port}"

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
        with open(self.cfg.name, "w", encoding="utf-8") as config_file:
            config_file.write(self.config_text())
        os.chmod(self.cfg.name, 0o644)
        if shutil.which("haproxy"):
            command = ["haproxy", "-f", self.cfg.name, "-db"]
        else:
            # The CI job does not install a host HAProxy binary. Docker's host
            # networking lets the container reach the loopback echo/agent servers
            # while exercising the same HAProxy 2.9 image as the real cluster.
            command = [
                "docker",
                "run",
                "--rm",
                "--name",
                self.docker_name,
                "--network",
                "host",
                "-v",
                f"{self.cfg.name}:{self.cfg.name}:ro",
                "-v",
                f"{self.map_file.name}:{self.map_file.name}:ro",
                "haproxy:2.9-alpine",
                "haproxy",
                "-f",
                self.cfg.name,
            ]
        self.proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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
        if shutil.which("haproxy"):
            self.proc.terminate()
            self.proc.wait(timeout=3)
        else:
            subprocess.run(["docker", "rm", "-f", self.docker_name], check=False, capture_output=True, timeout=5)
            self.proc.wait(timeout=3)
        self.start()

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            if shutil.which("haproxy"):
                self.proc.terminate()
            else:
                subprocess.run(["docker", "rm", "-f", self.docker_name], check=False, capture_output=True, timeout=5)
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

    def request_duplicate_headers(self, first, second):
        conn = http.client.HTTPConnection("127.0.0.1", self.harness.port, timeout=3)
        conn.putrequest("GET", "/")
        conn.putheader("X-FlareSolverr-Session", first)
        conn.putheader("X-FlareSolverr-Session", second)
        conn.endheaders()
        return conn.getresponse().status

    def test_owner_prefix_deterministically_selects_backend(self):
        for _ in range(8):
            self.assertEqual(self.backend(_canonical("fs1")), "backend-1")
            self.assertEqual(self.backend(_canonical("fs2", "1")), "backend-2")

    def _wait_status(self, session, wanted: int, timeout: float = 10.0) -> int:
        deadline = time.time() + timeout
        status = None
        while time.time() < deadline:
            status = self.request(session).status_code
            if status == wanted:
                return status
            time.sleep(0.2)
        self.fail(f"request status did not become {wanted} within {timeout}s (last: {status})")

    def test_agent_weights_prefer_backend_with_more_capacity(self):
        self.harness.agent1.set_state("ready 10%\n")
        self.harness.agent2.set_state("ready 100%\n")
        try:
            time.sleep(0.8)
            samples = [self.backend() for _ in range(100)]
            self.assertGreaterEqual(samples.count("backend-2"), 70, f"unexpected placement distribution: {samples}")
        finally:
            self.harness.agent1.set_state("ready 100%\n")
            time.sleep(0.5)

    def test_reachable_owner_failing_health_check_fails_closed(self):
        self.harness.backend1.set_healthy(False)
        try:
            self._wait_status(_canonical("fs1"), 503)
            self.assertEqual(self.backend(_canonical("fs2", "1")), "backend-2")
        finally:
            self.harness.backend1.set_healthy(True)
        self._wait_status(_canonical("fs1"), 200)

    def test_malformed_unknown_and_duplicate_owner_headers_are_rejected(self):
        self.assertEqual(self.request("legacy").status_code, 400)
        self.assertEqual(self.request(_canonical("unknown")).status_code, 400)
        duplicate = self.request_duplicate_headers(_canonical("fs1"), _canonical("fs1", "1"))
        self.assertEqual(duplicate, 400)

    def test_headerless_requests_use_placement_pool(self):
        self.assertIn(self.backend(), {"backend-1", "backend-2"})

    def test_reload_keeps_same_owner_decision(self):
        first = self.backend(_canonical("fs1"))
        self.harness.reload()
        for _ in range(3):
            self.assertEqual(self.backend(_canonical("fs1")), first)

    def test_z_down_owner_fails_closed_without_wrong_backend_fallback(self):
        # Keep this as the alphabetically-last echo test: it permanently stops
        # backend-1 for the shared class harness.
        self.harness.backend1.stop()
        deadline = time.time() + 5
        status = None
        while time.time() < deadline:
            status = self.request(_canonical("fs1")).status_code
            if status == 503:
                break
            time.sleep(0.2)
        self.assertEqual(status, 503)
        self.assertEqual(self.backend(_canonical("fs2", "1")), "backend-2")

    def test_drained_owner_still_receives_existing_sessions_and_ready_recovers(self):
        self.harness.agent1.set_state("drain\n")
        time.sleep(0.8)
        self.assertEqual(self.backend(_canonical("fs1")), "backend-1")
        fresh = [self.backend() for _ in range(20)]
        self.assertNotIn("backend-1", fresh)
        self.harness.agent2.set_state("drain\n")
        time.sleep(0.8)
        self.assertEqual(self.request().status_code, 503)
        self.assertEqual(self.backend(_canonical("fs1")), "backend-1")
        self.harness.agent2.set_state("ready 100%\n")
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

    def _delete_session(self, session_id):
        return requests.delete(
            f"{self.base}/v1/sessions/{session_id}",
            headers={"X-FlareSolverr-Session": session_id},
            timeout=30,
        )

    @staticmethod
    def _explicit_id(owner: str, index: int) -> str:
        return f"{owner}.v1.{index:032x}"

    def _create_session(self, session_id=None):
        return self._post("/v1/sessions/create", {}, session=session_id)

    def _eval_script(self, session_id, script):
        return self._post("/v1/sessions/eval", {"script": script}, session=session_id)

    def _health_owner(self, session_id):
        res = requests.get(
            f"{self.base}/health",
            headers={"X-FlareSolverr-Session": session_id},
            timeout=10,
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json().get("instanceId")

    def _stats_rows(self):
        stats_url = os.environ.get("HAPROXY_STATS_URL", "http://127.0.0.1:8404")
        try:
            res = requests.get(f"{stats_url}/stats;csv", timeout=3)
            if res.status_code != 200:
                return None
        except requests.RequestException:
            return None
        lines = res.text.splitlines()
        if not lines:
            return None
        lines[0] = lines[0].removeprefix("# ")
        return list(csv.DictReader(io.StringIO("\n".join(lines))))

    def _server_status(self, backend: str, server: str):
        rows = self._stats_rows()
        if rows is None:
            return None
        for row in rows:
            if row.get("pxname") == backend and row.get("svname") == server:
                return row.get("status")
        return None

    def _wait_server_status(self, backend: str, server: str, wanted: set[str], timeout: float = 10.0) -> str:
        deadline = time.time() + timeout
        status = None
        while time.time() < deadline:
            status = self._server_status(backend, server)
            if status is not None and any(status == item or status.startswith(item + " ") for item in wanted):
                return status
            time.sleep(0.4)
        self.fail(f"{backend}/{server} did not reach {sorted(wanted)} within {timeout}s (last status: {status})")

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

    def test_owner_prefix_routing_is_deterministic(self):
        fs1 = self._explicit_id("fs1", 100)
        fs2 = self._explicit_id("fs2", 101)
        for _ in range(3):
            self.assertEqual(self._health_owner(fs1), "fs1")
            self.assertEqual(self._health_owner(fs2), "fs2")

    def test_owner_sessions_keep_distinct_browser_state(self):
        ids = {
            "fs1": self._explicit_id("fs1", 201),
            "fs2": self._explicit_id("fs2", 202),
        }
        created = []
        try:
            for owner, session_id in ids.items():
                create = self._create_session(session_id)
                self.assertEqual(create.status_code, 200, create.text)
                created.append(session_id)

                navigate = self._post(
                    "/v1/request/get",
                    {"cmd": "request.get", "url": "https://example.com", "maxTimeout": 30000},
                    session=session_id,
                )
                self.assertEqual(navigate.status_code, 200, navigate.text)

                marker = f"browser-state-{owner}"
                script = "localStorage.setItem('haproxyOwnerState', " + json.dumps(marker) + "); return localStorage.getItem('haproxyOwnerState');"
                write = self._eval_script(session_id, script)
                self.assertEqual(write.status_code, 200, write.text)
                self.assertEqual(write.json().get("solution", {}).get("evalResult"), marker)

                # Navigate the same browser again before reading the value back.
                # A silently replaced browser on the wrong backend would have no
                # session at all; a fresh browser on the right backend would have
                # no localStorage value.
                navigate = self._post(
                    "/v1/request/get",
                    {"cmd": "request.get", "url": "https://example.com/?again", "maxTimeout": 30000},
                    session=session_id,
                )
                self.assertEqual(navigate.status_code, 200, navigate.text)

            for owner, session_id in ids.items():
                expected = f"browser-state-{owner}"
                read = self._eval_script(session_id, "return localStorage.getItem('haproxyOwnerState');")
                self.assertEqual(read.status_code, 200, read.text)
                self.assertEqual(read.json().get("solution", {}).get("evalResult"), expected)
        finally:
            for session_id in created:
                self._delete_session(session_id)

    def test_unknown_owner_is_rejected_at_proxy(self):
        res = requests.get(
            f"{self.base}/health",
            headers={"X-FlareSolverr-Session": self._explicit_id("unknown", 102)},
            timeout=10,
        )
        self.assertEqual(res.status_code, 400)

    def test_agent_drain_and_ready_drive_capacity_aware_placement(self):
        if self._server_status("placement", "fs1") is None:
            self.skipTest("HAProxy stats endpoint not available")

        fs1_health = requests.get(
            f"{self.base}/health",
            headers={"X-FlareSolverr-Session": self._explicit_id("fs1", 103)},
            timeout=10,
        ).json()
        if fs1_health.get("maxSessionCount") != 2:
            self.skipTest("drain test expects SESSION_MAX_COUNT=2 in the Docker fixture")

        created = []
        try:
            # Fill fs1. Explicit canonical creates are owner-routed and therefore
            # still reach fs1 even after HAProxy starts draining its placement entry.
            for index in (1, 2):
                session_id = self._explicit_id("fs1", index)
                res = self._create_session(session_id)
                self.assertEqual(res.status_code, 200, res.text)
                created.append(session_id)

            self._wait_server_status("placement", "fs1", {"DRAIN"})

            # Drain affects only placement. Existing owner-routed traffic still
            # reaches fs1 through the zero-weight owned pool.
            self.assertEqual(self._health_owner(self._explicit_id("fs1", 104)), "fs1")

            # With fs1 drained, a headerless create must be placed on fs2.
            probe = self._create_session()
            self.assertEqual(probe.status_code, 200, probe.text)
            probe_id = probe.json().get("session")
            self.assertRegex(probe_id, r"^fs2\.v1\.[0-9a-f]{32}$")
            created.append(probe_id)

            # Fill the remaining fs2 slot, then verify that fs1 becomes the only
            # eligible placement target again after its sessions are destroyed.
            fs2_fill = self._explicit_id("fs2", 2)
            res = self._create_session(fs2_fill)
            self.assertEqual(res.status_code, 200, res.text)
            created.append(fs2_fill)
            self._wait_server_status("placement", "fs2", {"DRAIN"})

            for session_id in list(created):
                if session_id.startswith("fs1."):
                    delete = self._delete_session(session_id)
                    self.assertEqual(delete.status_code, 200, delete.text)
                    created.remove(session_id)

            self._wait_server_status("placement", "fs1", {"UP"})
            self.assertTrue((self._server_status("placement", "fs2") or "").startswith("DRAIN"))

            recovered = self._create_session()
            self.assertEqual(recovered.status_code, 200, recovered.text)
            recovered_id = recovered.json().get("session")
            self.assertRegex(recovered_id, r"^fs1\.v1\.[0-9a-f]{32}$")
            created.append(recovered_id)
        finally:
            for session_id in created:
                self._delete_session(session_id)

    def test_legacy_id_is_rejected(self):
        res = self._post("/v1/request/get", {"cmd": "request.get", "url": "https://example.com"}, session="legacy")
        self.assertEqual(res.status_code, 400)
