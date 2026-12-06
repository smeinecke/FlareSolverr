"""Integration validation for the opt-in input-timing patch (Patch 15).

Patch 15 reproduces the exact primitive recovered from the reference
proprietary Chromium 146 binary: when the CDP client omits an input timestamp, the
browser adds a deterministic 0-2999us offset derived from a Numerical
Recipes LCG over the folded live monotonic tick value. It does not age,
quantize, or clamp event timestamps, so enabled output may legitimately be
non-monotonic or slightly in the future.

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest \
        tests/integration/test_input_timing.py -m integration -v -s
"""

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = pytest.mark.integration

PROBE_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>input timing probe</title></head>
<body>
<div id="pad" style="width:800px;height:500px;background:#eee">input pad</div>
<input id="field" type="text" style="width:400px">
<script>
window.probeEvents = [];
function rec(e) {
  window.probeEvents.push({
    type: e.type, timeStamp: e.timeStamp, handlerNow: performance.now(),
    isTrusted: e.isTrusted, clientX: e.clientX, clientY: e.clientY,
    screenX: e.screenX, screenY: e.screenY, key: e.key || null
  });
}
for (const type of ['mousemove','mousedown','mouseup','keydown','keyup','click','pointermove']) {
  document.getElementById('pad').addEventListener(type, rec);
  document.getElementById('field').addEventListener(type, rec);
}
</script>
</body></html>
"""


def _chrome_exe():
    from flaresolverr import utils

    return utils.get_chrome_exe_path()


class _ProbeServer:
    def __init__(self):
        def handler(*args, **kwargs):
            class H(SimpleHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self2):
                    if self2.path in ("/", "/probe.html"):
                        data = PROBE_HTML.encode()
                        self2.send_response(200)
                        self2.send_header("content-type", "text/html")
                        self2.send_header("content-length", str(len(data)))
                        self2.end_headers()
                        self2.wfile.write(data)
                    else:
                        self2.send_error(404)

            H(*args, **kwargs)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()


def _drive_cdp_arm(port, switch_enabled):
    """Launch the binary fresh, drive CDP input, return captured events.

    Returns None when the websocket client is unavailable so callers can skip.
    """
    try:
        import websocket
    except ImportError:
        return None

    chrome = _chrome_exe()
    if not chrome or not os.path.exists(chrome):
        return None

    args = [
        chrome,
        "--headless=new",
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        f"--user-data-dir={tempfile.mkdtemp()}",
        "--remote-debugging-port=0",
        "--remote-allow-origins=*",
        "about:blank",
    ]
    if switch_enabled:
        args.insert(1, "--stealth-input-timing")
    # port=0 is not discoverable; use a fixed ephemeral-ish port per state
    args = [a if a != "--remote-debugging-port=0" else f"--remote-debugging-port={19500 + (1 if switch_enabled else 0)}" for a in args]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        debug_port = 19500 + (1 if switch_enabled else 0)
        ws_url = None
        for _ in range(60):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json", timeout=2))
                page = next(t for t in tabs if t["type"] == "page")
                ws_url = page["webSocketDebuggerUrl"]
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
        time.sleep(2.5)
        for i in range(25):
            cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 100 + i * 10, "y": 100 + i * 5})
            time.sleep(0.016)
        for t in ("mousePressed", "mouseReleased"):
            cmd("Input.dispatchMouseEvent", {"type": t, "x": 300, "y": 220, "button": "left", "clickCount": 1})
        cmd("Runtime.evaluate", {"expression": "document.getElementById('field').focus()"})
        for ch in "hi":
            for t in ("keyDown", "keyUp"):
                try:
                    cmd("Input.dispatchKeyEvent", {"type": t, "key": ch, **({"text": ch} if t == "keyDown" else {})})
                except Exception:
                    pass
                time.sleep(0.03)
        time.sleep(1.0)
        res = cmd("Runtime.evaluate", {"expression": "JSON.stringify(window.probeEvents)", "returnByValue": True})
        return json.loads(res["result"]["value"])
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()


def _stats(events):
    mm = [e for e in events if e["type"] == "mousemove"]
    aging = sorted(e["handlerNow"] - e["timeStamp"] for e in mm) or [0.0]
    mods = [e["timeStamp"] % 1.0 for e in mm]
    spread = (max(mods) - min(mods)) if mods else 0.0
    deltas = [b["timeStamp"] - a["timeStamp"] for a, b in zip(mm, mm[1:])]
    return {
        "n": len(events),
        "aging_min": aging[0],
        "aging_p50": aging[len(aging) // 2],
        "aging_max": aging[-1],
        "modulo_spread": spread,
        "delta_range": (max(deltas) - min(deltas)) if deltas else 0.0,
        "ordering_inversions": sum(1 for a, b in zip(mm, mm[1:]) if b["timeStamp"] < a["timeStamp"]),
        "negative_aging": sum(1 for e in events if e["handlerNow"] - e["timeStamp"] < -0.05),
    }


def _check_deterministic_invariants(testcase, events, label):
    testcase.assertTrue(events, f"{label}: no events captured")
    for e in events:
        testcase.assertTrue(e["isTrusted"], f"{label}: untrusted {e['type']} event")
    stats = _stats(events)
    return stats


class TestInputTiming(unittest.TestCase):
    """Input timestamp shape validation for Patch 15."""

    def test_cdp_input_invariants_and_reshaping(self):
        with _ProbeServer() as probe:
            off_events = _drive_cdp_arm(probe.port, switch_enabled=False)
            on_events = _drive_cdp_arm(probe.port, switch_enabled=True)
        if off_events is None or on_events is None:
            self.skipTest("websocket-client or chrome binary unavailable")

        off_stats = _check_deterministic_invariants(self, off_events, "switch-off")
        on_stats = _check_deterministic_invariants(self, on_events, "switch-on")
        print(f"\n  switch-off: {off_stats}")
        print(f"  switch-on:  {on_stats}")

        manifest = os.path.join(os.path.dirname(_chrome_exe()), ".stealth-manifest.json")
        patched = False
        try:
            with open(manifest) as f:
                patched = "input-timing" in json.load(f).get("patches", [])
        except (OSError, ValueError):
            pass
        if not patched:
            print("  binary manifest lacks input-timing - statistical assertions skipped")
            return
        # Exactness is validated at the source-patch level; in DOM the visible
        # effect is additional sub-3ms timestamp variance, not a new aging or
        # quantization shape. Require a wider inter-event delta range than the
        # switch-off arm without forbidding future/non-monotonic timestamps.
        self.assertGreater(
            on_stats["delta_range"],
            off_stats["delta_range"] + 0.5,
            "patched arm should show the recovered sub-3ms timestamp perturbation",
        )

    def test_production_action_path_invariants(self):
        """One clickthrough via the FlareSolverr server actions pipeline."""
        base_url = os.environ.get("FLARESOLVERR_URL")
        if not base_url:
            self.skipTest("FLARESOLVERR_URL not set")
        import uuid

        import requests

        session = f"input-timing-{uuid.uuid4().hex[:8]}"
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
                            {"type": "click", "selector": "//input[@id='field']", "humanLike": True},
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
                stats = _check_deterministic_invariants(self, events, "production-path")
                print(f"\n  production-path: {stats}")
        finally:
            try:
                requests.post(f"{base_url}/v1", json={"cmd": "sessions.destroy", "session": session}, timeout=30)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
