"""Integration validation for the opt-in storage quota patch (Patch 17).

Same-binary ablation design: launches the binary directly in fresh processes
with the switch absent / bare / explicit-value and reads
`navigator.storage.estimate().quota` over CDP:

- ablated: real disk-derived quota (environment-dependent, not asserted)
- bare `--stealth-storage-quota`: deterministic default 503 MiB (527433728),
  inside the reference binary's 400-600MiB range
- `--stealth-storage-quota=1024`: exactly 1073741824 - the same value the
  reference binary produces for 1024 (explicit MiB override is byte-exact)

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest \\
        tests/integration/test_storage_quota.py -m integration -v -s
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
import urllib.request

import pytest

pytestmark = pytest.mark.integration

BARE_DEFAULT_BYTES = 503 << 20  # 527433728
EXPLICIT_1024_BYTES = 1024 << 20  # 1073741824, matches the reference exactly


def _chrome_exe():
    from flaresolverr import utils

    return utils.get_chrome_exe_path()


class _HttpOrigin:
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                data = b"<html><body>q</body></html>"
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()


def _read_quota(switch_arg):
    """Launch the binary fresh with the given quota switch (or None) and
    read navigator.storage.estimate().quota via CDP. None on failure."""
    try:
        import websocket
    except ImportError:
        return None

    chrome = _chrome_exe()
    if not chrome or not os.path.exists(chrome):
        return None

    profile_dir = tempfile.TemporaryDirectory()
    args = [
        chrome,
        "--headless=new",
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile_dir.name}",
        "--remote-debugging-port=0",
        "--remote-allow-origins=*",
        "about:blank",
    ]
    if switch_arg:
        args.insert(1, switch_arg)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = os.path.join(profile_dir.name, "DevToolsActivePort")
        debug_port = None
        for _ in range(60):
            try:
                with open(port_file) as f:
                    debug_port = int(f.readline().strip())
                break
            except (OSError, ValueError):
                time.sleep(0.25)
        if debug_port is None:
            return None
        ws_url = None
        for _ in range(60):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json", timeout=2))
                ws_url = next(t for t in tabs if t["type"] == "page")["webSocketDebuggerUrl"]
                break
            except Exception:
                time.sleep(0.25)
        if not ws_url:
            return None
        ws = websocket.create_connection(ws_url, timeout=15)
        counter = [0]

        def cmd(method, params=None):
            counter[0] += 1
            ws.send(json.dumps({"id": counter[0], "method": method, "params": params or {}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == counter[0]:
                    return msg.get("result", {})

        origin = _HttpOrigin()
        cmd("Page.enable")
        cmd("Page.navigate", {"url": f"http://127.0.0.1:{origin.port}/"})
        time.sleep(1.5)
        res = cmd("Runtime.evaluate", {"expression": "navigator.storage.estimate().then(e => window.__q = e.quota)", "returnByValue": True})
        quota = None
        for _ in range(30):
            res = cmd("Runtime.evaluate", {"expression": "window.__q", "returnByValue": True})
            quota = res.get("result", {}).get("value")
            if quota is not None:
                break
            time.sleep(0.2)
        origin.stop()
        return quota
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
        profile_dir.cleanup()


def _manifest_has_quota():
    chrome = _chrome_exe()
    if not chrome:
        return False
    manifest = os.path.join(os.path.dirname(chrome), ".stealth-manifest.json")
    try:
        with open(manifest) as f:
            return "storage-quota" in json.load(f).get("patches", [])
    except (OSError, ValueError):
        return False


class TestStorageQuota(unittest.TestCase):
    def test_quota_ablation(self):
        ablated = _read_quota(None)
        bare = _read_quota("--stealth-storage-quota")
        explicit = _read_quota("--stealth-storage-quota=1024")
        if ablated is None or bare is None or explicit is None:
            self.skipTest("websocket-client or chrome binary unavailable")

        print(f"\n  ablated quota:  {ablated}")
        print(f"  bare switch:    {bare}")
        print(f"  explicit=1024:  {explicit}")

        if not _manifest_has_quota():
            print("  binary manifest lacks storage-quota - strict assertions skipped")
            return

        self.assertEqual(bare, BARE_DEFAULT_BYTES, "bare switch must yield the deterministic in-range default")
        self.assertEqual(explicit, EXPLICIT_1024_BYTES, "explicit MiB override must be byte-exact (1024 -> 1073741824)")
        self.assertNotEqual(ablated, BARE_DEFAULT_BYTES, "ablated arm must not accidentally match the default")
        self.assertNotEqual(ablated, EXPLICIT_1024_BYTES, "ablated arm must not accidentally match the explicit value")


class TestStorageQuotaProductionPath(unittest.TestCase):
    def test_production_path_quota(self):
        """Read estimate().quota through the real server session pipeline.

        Strict assertions only when STEALTH_STORAGE_QUOTA is set in the test
        environment - the dedicated CI arm sets it for both the server and
        the test run, making this end-to-end proof of the env gate ->
        utils.py -> chrome launch -> patch chain.
        """
        base_url = os.environ.get("FLARESOLVERR_URL")
        if not base_url:
            self.skipTest("FLARESOLVERR_URL not set")
        import uuid

        import requests

        session = f"quota-{uuid.uuid4().hex[:8]}"
        quota = None
        origin = _HttpOrigin()
        try:
            r = requests.post(f"{base_url}/v1", json={"cmd": "sessions.create", "session": session}, timeout=60).json()
            self.assertEqual(r.get("status"), "ok")
            # a real http origin is required: opaque origins cannot estimate
            r = requests.post(
                f"{base_url}/v1",
                json={
                    "cmd": "request.get",
                    "session": session,
                    "url": f"http://127.0.0.1:{origin.port}/",
                    "maxTimeout": 60000,
                },
                timeout=90,
            ).json()
            requests.post(
                f"{base_url}/v1",
                json={
                    "cmd": "sessions.eval",
                    "session": session,
                    "script": "navigator.storage.estimate().then(e => { window.__qres = e.quota; }); return 0;",
                },
                timeout=30,
            ).json()
            for _ in range(25):
                r = requests.post(
                    f"{base_url}/v1",
                    json={
                        "cmd": "sessions.eval",
                        "session": session,
                        "script": "return String(window.__qres);",
                    },
                    timeout=30,
                ).json()
                val = (r.get("solution") or {}).get("evalResult")
                if val and val not in ("undefined", "None"):
                    quota = int(val)
                    break
                time.sleep(0.4)
        finally:
            requests.post(f"{base_url}/v1", json={"cmd": "sessions.destroy", "session": session}, timeout=30)
            origin.stop()

        print(f"\n  production-path quota: {quota}")
        self.assertIsNotNone(quota, "no quota read through production path")

        quota_env = os.environ.get("STEALTH_STORAGE_QUOTA", "").strip()
        if not quota_env or not _manifest_has_quota():
            print("  env/manifest not active - strict assertions skipped")
            return
        if quota_env.isdigit() and int(quota_env) > 0 and quota_env.lower() not in ("1", "true"):
            self.assertEqual(quota, int(quota_env) << 20, "explicit env value must pass through byte-exact")
        else:
            self.assertEqual(quota, BARE_DEFAULT_BYTES, "bare env enable must yield the deterministic default")


if __name__ == "__main__":
    unittest.main()
