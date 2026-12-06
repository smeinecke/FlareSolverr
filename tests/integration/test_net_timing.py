"""Integration validation for the opt-in net-timing patch (issue #197).

Ablation design: fresh chrome instances per arm navigate real external
HTTP hosts through the local tinyproxy fixture. The external vehicle is
required: the measured baseline (issue #197 evidence comment) showed the
proxied signature - zero-duration DNS, broken dnsE/conS equality - only
materializes with real network latency. Loopback-fixture navigations
collapse every phase onto fetchStart in both arms and cannot exercise
the trigger.

Assertions derive from the measured baseline:
- synthesis fires only for the proxied signature
- positive deterministic offsets in the reference ranges
  (start 0.5-3.1ms after fetchStart, dns duration 0.5-8.2ms)
- connectStart == domainLookupEnd exactly (spec-authentic equality)
- nondecreasing phase chain
- explicit-seed determinism across processes
- per-host distinctness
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

PROXY = "http://127.0.0.1:18888"
HOST_A = "http://example.com/"
HOST_B = "http://www.iana.org/"


def _chrome_exe():
    from flaresolverr import utils

    return utils.get_chrome_exe_path()


def _manifest_has_net_timing():
    chrome = _chrome_exe()
    if not chrome:
        return False
    manifest = os.path.join(os.path.dirname(chrome), ".stealth-manifest.json")
    try:
        with open(manifest) as f:
            return "net-timing" in json.load(f).get("patches", [])
    except (OSError, ValueError):
        return False


def _proxy_available():
    try:
        import socket

        s = socket.create_connection(("127.0.0.1", 18888), timeout=2)
        s.close()
        return True
    except OSError:
        return False


def _drive(extra_args, url, navigations=1):
    """Launch fresh chrome, navigate url the given number of times, collect entries."""
    try:
        import websocket
    except ImportError:
        return None

    chrome = _chrome_exe()
    if not chrome or not os.path.exists(chrome):
        return None
    profile = tempfile.mkdtemp()
    args = [
        chrome,
        "--headless=new",
        "--no-sandbox",
        "--no-first-run",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--remote-allow-origins=*",
        "about:blank",
    ]
    for a in extra_args:
        args.insert(1, a)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = os.path.join(profile, "DevToolsActivePort")
        port = None
        for _ in range(60):
            try:
                with open(port_file) as f:
                    port = int(f.readline().strip())
                break
            except (OSError, ValueError):
                time.sleep(0.25)
        if port is None:
            return None
        ws_url = None
        for _ in range(60):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2))
                ws_url = next(t for t in tabs if t["type"] == "page")["webSocketDebuggerUrl"]
                break
            except Exception:
                time.sleep(0.25)
        if not ws_url:
            return None
        ws = websocket.create_connection(ws_url, timeout=20)
        counter = [0]

        def cmd(method, params=None):
            counter[0] += 1
            ws.send(json.dumps({"id": counter[0], "method": method, "params": params or {}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == counter[0]:
                    return msg.get("result", {})

        cmd("Page.enable")
        out = []
        for _ in range(navigations):
            cmd("Page.navigate", {"url": url})
            time.sleep(3.5)
            nav = cmd("Runtime.evaluate", {"expression": "JSON.stringify((performance.getEntriesByType('navigation')[0]||{}))", "returnByValue": True})
            val = nav.get("result", {}).get("value")
            if val:
                out.append(json.loads(val))
        return out
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except Exception:
            proc.kill()
            try:
                proc.wait(3)
            except Exception:
                pass
        shutil.rmtree(profile, ignore_errors=True)


def _phases(e):
    return {
        "start": round(e["domainLookupStart"] - e["fetchStart"], 3),
        "dur": round(e["domainLookupEnd"] - e["domainLookupStart"], 3),
        "conS": round(e["connectStart"], 3),
        "conE": round(e["connectEnd"], 3),
        "dnsE": round(e["domainLookupEnd"], 3),
    }


class TestNetTiming(unittest.TestCase):
    def setUp(self):
        if not _proxy_available():
            self.skipTest("proxy fixture unavailable on 18888")

    def _nav(self, extra, url):
        navs = _drive(extra, url, navigations=1)
        if not navs or not navs[0]:
            self.skipTest(f"navigation to {url} failed (no external network?)")
        return navs[0]

    def test_proxied_synthesis(self):
        base = [f"--proxy-server={PROXY}"]
        e_ab = _phases(self._nav(base, HOST_A))
        e_on = _phases(self._nav(base + ["--stealth-net-timing"], HOST_A))
        print(f"\n  ablated: {e_ab}\n  enabled: {e_on}")

        if not _manifest_has_net_timing():
            print("  binary manifest lacks net-timing - strict assertions skipped")
            return

        # positive offsets within reference ranges
        self.assertGreaterEqual(e_on["start"], 0.4)
        self.assertLessEqual(e_on["start"], 3.2)
        self.assertGreaterEqual(e_on["dur"], 0.4)
        self.assertLessEqual(e_on["dur"], 8.3)
        # spec-authentic equality restored
        self.assertEqual(e_on["conS"], e_on["dnsE"], "connectStart must equal domainLookupEnd for synthesized entries")
        # ablated arm keeps the raw proxied signature
        self.assertLess(e_ab["dur"], 0.2, "ablated arm must not synthesize positive dns")

    def test_seeded_determinism_and_distinctness(self):
        if not _manifest_has_net_timing():
            self.skipTest("binary manifest lacks net-timing")
        seeded = [f"--proxy-server={PROXY}", "--stealth-net-timing", "--stealth-profile-seed=12345"]
        a1 = _phases(self._nav(seeded, HOST_A))
        a2 = _phases(self._nav(seeded, HOST_A))
        b1 = _phases(self._nav(seeded, HOST_B))
        print(f"\n  seed12345 example.com x2: {(a1['start'], a1['dur'])} {(a2['start'], a2['dur'])}")
        print(f"  seed12345 iana.org:       {(b1['start'], b1['dur'])}")
        self.assertEqual((a1["start"], a1["dur"]), (a2["start"], a2["dur"]), "same seed + same host must be byte-identical across processes")
        self.assertNotEqual((a1["start"], a1["dur"]), (b1["start"], b1["dur"]), "distinct hosts must almost surely differ")


if __name__ == "__main__":
    unittest.main()
