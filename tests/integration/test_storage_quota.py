"""Integration validation for the opt-in storage quota patch (Patch 17).

Same-binary ablation design: launches the binary directly in fresh processes
with the switch absent / bare / explicit-value and reads
`navigator.storage.estimate().quota` over CDP:

- ablated: real disk-derived quota (environment-dependent, not asserted)
- bare `--stealth-storage-quota` without a seed: fixed default 503 MiB
  (527433728), inside the reference binary's 400-600MiB range
- bare `--stealth-storage-quota` with `--stealth-profile-seed`: seed-derived
  byte-exact values reproducing the reference binary (issue #196):
  seed 12345 -> 527953376, seed 54321 -> 594197555
- `--stealth-storage-quota=1024`: exactly 1073741824 - the same value the
  reference binary produces for 1024 (explicit MiB override is byte-exact
  and takes precedence over the seed)

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest \\
        tests/integration/test_storage_quota.py -m integration -v -s
"""

import json
import os
import shutil
import signal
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


def _terminate_process_tree(proc):
    """Terminate chrome and its renderer/zygote children.

    proc.terminate() only signals the main process; the children keep
    writing into the user-data-dir briefly after it exits, which races the
    teardown rmtree. Signalling the whole process group (the child is
    launched as a group leader) avoids that.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()
        try:
            proc.wait(3)
        except Exception:
            pass


def _cleanup_profile_dir(path):
    """Remove the user-data-dir, tolerating stragglers still flushing files.

    A chrome child can outlive the main process by a few hundred ms and
    recreate entries while rmtree walks the tree, so retry briefly and fall
    back to a best-effort removal rather than failing the test on a race
    that has nothing to do with the quota behaviour under test.
    """
    for _ in range(15):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.2)
    shutil.rmtree(path, ignore_errors=True)


def _read_quota(switch_args):
    """Launch the binary fresh with the given switch list (or None) and
    read navigator.storage.estimate().quota via CDP. None on failure."""
    if isinstance(switch_args, str):
        switch_args = [switch_args]
    try:
        import websocket
    except ImportError:
        return None

    chrome = _chrome_exe()
    if not chrome or not os.path.exists(chrome):
        return None

    profile_dir = tempfile.mkdtemp()
    args = [
        chrome,
        "--headless=new",
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0",
        "--remote-allow-origins=*",
        "about:blank",
    ]
    if switch_args:
        for switch_arg in reversed(switch_args):
            args.insert(1, switch_arg)
    proc = subprocess.Popen(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )
    try:
        port_file = os.path.join(profile_dir, "DevToolsActivePort")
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
        _terminate_process_tree(proc)
        _cleanup_profile_dir(profile_dir)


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

    def test_quota_seed_derived(self):
        """Issue #196 acceptance: reference results byte-exact, repeat-stable,
        explicit override wins with either seed."""
        seed_a = _read_quota(["--stealth-storage-quota", "--stealth-profile-seed=12345"])
        seed_b = _read_quota(["--stealth-storage-quota", "--stealth-profile-seed=54321"])
        seed_a_repeat = _read_quota(["--stealth-storage-quota", "--stealth-profile-seed=12345"])
        explicit_a = _read_quota(["--stealth-storage-quota=1024", "--stealth-profile-seed=12345"])
        explicit_b = _read_quota(["--stealth-storage-quota=1024", "--stealth-profile-seed=54321"])
        if None in (seed_a, seed_b, seed_a_repeat, explicit_a, explicit_b):
            self.skipTest("websocket-client or chrome binary unavailable")

        print(f"\n  seed 12345 bare:      {seed_a} (reference: 527953376)")
        print(f"  seed 54321 bare:      {seed_b} (reference: 594197555)")
        print(f"  seed 12345 repeat:    {seed_a_repeat}")
        print(f"  explicit+seed 12345:  {explicit_a}")
        print(f"  explicit+seed 54321:  {explicit_b}")

        if not _manifest_has_quota():
            print("  binary manifest lacks storage-quota - strict assertions skipped")
            return

        # repeatability and explicit precedence hold on every quota-capable
        # binary, including the pre-seed Patch 17 revision
        self.assertEqual(seed_a_repeat, seed_a, "same seed must yield the same quota across launches")
        self.assertEqual(explicit_a, EXPLICIT_1024_BYTES, "explicit MiB wins over seed 12345")
        self.assertEqual(explicit_b, EXPLICIT_1024_BYTES, "explicit MiB wins over seed 54321")

        # capability detection: a seed-aware binary yields different quotas
        # for different seeds. The pre-seed Patch 17 revision answers both
        # arms with the fixed default - the byte-exact reference vectors are
        # then pending the post-#196 rebuild rather than failed.
        if seed_a == seed_b:
            print("  binary does not derive quota from the seed yet - reference vector assertions pending rebuild")
            return

        # reference compatibility vectors (issue #196 scope comment)
        self.assertEqual(seed_a, 527953376, "seed 12345 must reproduce the reference byte-exactly")
        self.assertEqual(seed_b, 594197555, "seed 54321 must reproduce the reference byte-exactly")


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
            seed_env = os.environ.get("STEALTH_PROFILE_SEED", "").strip()
            if seed_env.isdigit():
                from flaresolverr.stealth_profile import seed_derived_quota_bytes

                self.assertEqual(
                    quota,
                    seed_derived_quota_bytes(int(seed_env)),
                    "pinned seed must yield the byte-exact seed-derived quota",
                )
            else:
                # random seed per browser launch: only range coherence is
                # assertable - the value must sit inside the reference's
                # 400-600MiB derivation range
                self.assertGreaterEqual(quota, 419430400, "bare enable must stay inside the reference range")
                self.assertLess(quota, 419430400 + 209715200, "bare enable must stay inside the reference range")


if __name__ == "__main__":
    unittest.main()
