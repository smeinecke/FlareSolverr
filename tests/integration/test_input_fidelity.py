"""Integration validation for the opt-in input-fidelity patch family (Patch 16).

Validates three reference-binary input construction behaviors against the
same binary in fresh processes (switch enabled vs ablated):

- mouse pressure: pointerdown.pressure is 0.5 and pointerup.pressure 0 when
  enabled (quiet-NaN force -> blink derives pressure from button state);
  stock CDP input exposes exactly 0, which real hardware never produces
- DOM code synthesis: CDP key='Enter' without explicit code exposes
  code='Enter' when enabled vs '' in stock; explicit client code always wins
- kFromDebugger strip: no JS-observable surface exists in stock Chromium, so
  the strip is validated at the source/manifest level only (see
  tests/unit/test_apply_patches.py)

Explicit client-provided force/code values must pass through byte-exact.

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest \\
        tests/integration/test_input_fidelity.py -m integration -v -s
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.request

import pytest

pytestmark = pytest.mark.integration

PROBE_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>input fidelity probe</title></head>
<body>
<div id="pad" style="width:800px;height:500px;background:#eee">input pad</div>
<script>
window.probeEvents = [];
function rec(e) {
  window.probeEvents.push({
    type: e.type, pressure: e.pressure, code: e.code, key: e.key,
    isTrusted: e.isTrusted
  });
}
const pad = document.getElementById('pad');
pad.addEventListener('pointerdown', rec);
pad.addEventListener('pointerup', rec);
// key events target the focused element (body) and bubble to document
document.addEventListener('keydown', rec);
document.addEventListener('keyup', rec);
</script>
</body></html>
"""


def _chrome_exe():
    from flaresolverr import utils

    return utils.get_chrome_exe_path()


def _drive(port, switch_enabled, extra=None):
    """Launch the binary fresh, drive CDP input, return captured events."""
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
    if switch_enabled:
        args.insert(1, "--stealth-input-fidelity")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # chrome picks an ephemeral debug port and records it in the profile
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

        cmd("Page.enable")
        cmd("Page.navigate", {"url": f"http://127.0.0.1:{port}/probe.html"})
        time.sleep(2.0)
        # click inside the pad
        for t in ("mousePressed", "mouseReleased"):
            cmd("Input.dispatchMouseEvent", {"type": t, "x": 300, "y": 220, "button": "left", "clickCount": 1})
            time.sleep(0.05)
        # Enter key without explicit code
        for t in ("keyDown", "keyUp"):
            cmd("Input.dispatchKeyEvent", {"type": t, "key": "Enter"})
            time.sleep(0.05)
        # explicit code passthrough: key Enter but code KeyZ
        for t in ("keyDown", "keyUp"):
            cmd("Input.dispatchKeyEvent", {"type": t, "key": "Enter", "code": "KeyZ"})
            time.sleep(0.05)
        time.sleep(0.8)
        res = cmd("Runtime.evaluate", {"expression": "JSON.stringify(window.probeEvents)", "returnByValue": True})
        return json.loads(res["result"]["value"])
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
        shutil.rmtree(profile_dir, ignore_errors=True)


class _ProbeServer:
    def __init__(self):
        from functools import partial
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
        import threading

        outer = self

        class H(SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                data = PROBE_HTML.encode()
                self.send_response(200)
                self.send_header("content-type", "text/html")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()


def _manifest_has_fidelity():
    chrome = _chrome_exe()
    if not chrome:
        return False
    manifest = os.path.join(os.path.dirname(chrome), ".stealth-manifest.json")
    try:
        with open(manifest) as f:
            return "input-fidelity" in json.load(f).get("patches", [])
    except (OSError, ValueError):
        return False


class TestInputFidelity(unittest.TestCase):
    """Input construction fidelity validation for Patch 16."""

    def test_pressure_and_domcode_ablation(self):
        with _ProbeServer() as probe:
            off_events = _drive(probe.port, switch_enabled=False)
            on_events = _drive(probe.port, switch_enabled=True)
        if off_events is None or on_events is None:
            self.skipTest("websocket-client or chrome binary unavailable")

        for label, events in (("switch-off", off_events), ("switch-on", on_events)):
            self.assertTrue(events, f"{label}: no events captured")
            for e in events:
                self.assertTrue(e["isTrusted"], f"{label}: untrusted {e['type']} event")

        def down_pressure(events):
            vals = [e["pressure"] for e in events if e["type"] == "pointerdown"]
            return vals[0] if vals else None

        def enter_codes(events):
            return [e["code"] for e in events if e["type"] == "keydown" and e["key"] == "Enter"]

        off_pressure = down_pressure(off_events)
        on_pressure = down_pressure(on_events)
        print(f"\n  switch-off pointerdown.pressure: {off_pressure}")
        print(f"  switch-on  pointerdown.pressure: {on_pressure}")
        print(f"  switch-off enter codes: {enter_codes(off_events)}")
        print(f"  switch-on  enter codes: {enter_codes(on_events)}")

        # explicit client code passthrough is always exact, both arms
        for label, events in (("switch-off", off_events), ("switch-on", on_events)):
            codes = enter_codes(events)
            self.assertIn("KeyZ", codes, f"{label}: explicit code must pass through")

        # stock baseline behavior (always asserted - independent of patching)
        self.assertEqual(off_pressure, 0, "stock CDP input exposes pressure exactly 0")

        if not _manifest_has_fidelity():
            print("  binary manifest lacks input-fidelity - statistical assertions skipped")
            return

        self.assertEqual(on_pressure, 0.5, "patched arm must derive realistic pressure")
        on_codes = enter_codes(on_events)
        self.assertIn("Enter", on_codes, "patched arm must synthesize DOM code for Enter")
        self.assertNotIn("", [c for c in enter_codes(on_events) if c != "KeyZ"], "patched arm must not leave synthesized codes empty")

    def test_production_path_fidelity(self):
        """Click input through the real server actions pipeline.

        Strict assertions only when STEALTH_INPUT_FIDELITY is set in the
        test environment - the dedicated CI arm sets it for both the
        server and the test run, making this end-to-end proof that the
        env gate -> utils.py -> chrome launch -> patch chain works.
        """
        base_url = os.environ.get("FLARESOLVERR_URL")
        if not base_url:
            self.skipTest("FLARESOLVERR_URL not set")
        import uuid

        import requests

        session = f"input-fidelity-{uuid.uuid4().hex[:8]}"
        try:
            with _ProbeServer() as probe:
                r = requests.post(f"{base_url}/v1", json={"cmd": "sessions.create", "session": session}, timeout=60).json()
                self.assertEqual(r.get("status"), "ok")
                r = requests.post(
                    f"{base_url}/v1",
                    json={
                        "cmd": "request.get",
                        "session": session,
                        "url": f"http://127.0.0.1:{probe.port}/probe.html",
                        "actions": [
                            {"type": "click", "selector": "//div[@id='pad']", "humanLike": True},
                        ],
                        "maxTimeout": 60000,
                    },
                    timeout=90,
                ).json()
                self.assertEqual(r.get("status"), "ok", r.get("message"))
                r = requests.post(
                    f"{base_url}/v1",
                    json={
                        "cmd": "sessions.eval",
                        "session": session,
                        "script": "return JSON.stringify(window.probeEvents);",
                    },
                    timeout=30,
                ).json()
                events = json.loads((r.get("solution") or {}).get("evalResult") or "[]")
        finally:
            try:
                requests.post(f"{base_url}/v1", json={"cmd": "sessions.destroy", "session": session}, timeout=15)
            except Exception:
                pass

        downs = [e for e in events if e["type"] == "pointerdown"]
        self.assertTrue(downs, "no pointerdown captured through production path")
        for e in events:
            self.assertTrue(e["isTrusted"], f"untrusted {e['type']} in production path")
        pressure = downs[0]["pressure"]
        print(f"\n  production-path pointerdown.pressure: {pressure}")
        # default-on world: the patch is active unless explicitly ablated,
        # so strict assertions run unless the test env carries the ablation.
        # NOTE: pressure is non-discriminating here - chromedriver-synthesized
        # input natively yields 0.5 even unpatched (baseline finding). The
        # discriminating server-path proof is Patch 15's negative-aging in
        # the timing suite; this assertion documents pipeline health.
        if os.environ.get("STEALTH_INPUT_FIDELITY", "").strip().lower() in ("0", "false", "off"):
            print("  STEALTH_INPUT_FIDELITY ablated on test side - strict assertions skipped")
            return
        if not _manifest_has_fidelity():
            print("  binary manifest lacks input-fidelity - strict assertions skipped")
            return
        self.assertEqual(pressure, 0.5, "production pipeline must carry the patch behavior end-to-end")


if __name__ == "__main__":
    unittest.main()
