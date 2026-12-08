"""Coalesced-event compatibility contract (issue #195, phase 2).

Establishes what an application actually receives through the pointer-event
pipeline for ordinary interactions, independent of any fabrication proposal:
API availability vs. batch contents, application-level outcomes of a drag,
and pointer identity invariants. Driven through BOTH input paths - raw CDP
Input.dispatch* (the turnstile-click path) and chromedriver actions (the
server actions path) - because the baseline showed they are not the same.

Judged by application outcome, not absolute timestamps: every navigation
gets a fresh time origin, so cross-launch byte replay is meaningless here.
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = pytest.mark.integration

PROBE_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>coalesced contract probe</title></head>
<body>
<div id="zone-a" style="position:absolute;left:50px;top:50px;width:300px;height:200px;background:#dde">A</div>
<div id="zone-b" style="position:absolute;left:450px;top:50px;width:300px;height:200px;background:#ded">B</div>
<script>
window.apiShape = {
  hasGetCoalesced: typeof PointerEvent !== 'undefined' &&
    typeof PointerEvent.prototype.getCoalescedEvents === 'function',
  hasGetPredicted: typeof PointerEvent !== 'undefined' &&
    typeof PointerEvent.prototype.getPredictedEvents === 'function',
  isSecureContext: window.isSecureContext,
};
window.log = [];
function snap(e) {
  let coalesced = null, apiError = null;
  if (typeof e.getCoalescedEvents === 'function') {
    try {
      coalesced = e.getCoalescedEvents().map(c => ({
        x: c.clientX, y: c.clientY, ts: c.timeStamp,
        sx: c.screenX, sy: c.screenY,
      }));
    } catch (err) { apiError = String(err); }
  }
  window.log.push({
    type: e.type, target: e.target.id || '?', ts: e.timeStamp,
    x: e.clientX, y: e.clientY, sx: e.screenX, sy: e.screenY,
    buttons: e.buttons, button: e.button, pointerId: e.pointerId,
    pointerType: e.pointerType, isTrusted: e.isTrusted,
    pressure: e.pressure, movementX: e.movementX, movementY: e.movementY,
    coalescedCount: coalesced ? coalesced.length : null,
    coalesced: coalesced, coalescedError: apiError,
  });
}
for (const t of ['pointerdown','pointermove','pointerup','pointercancel']) {
  document.addEventListener(t, snap);
}
</script></body></html>
"""


def _chrome_exe():
    from flaresolverr import utils

    return utils.get_chrome_exe_path()


class _ProbeServer:
    def __init__(self):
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


class _RawCdpBrowser:
    """Fresh browser driven over the raw CDP websocket."""

    def __init__(self, extra_args=None):
        self.chrome = _chrome_exe()
        self.profile_dir = tempfile.mkdtemp()
        args = (
            [
                self.chrome,
                "--headless=new",
                "--no-sandbox",
                "--no-first-run",
                "--disable-dev-shm-usage",
                f"--user-data-dir={self.profile_dir}",
                "--remote-debugging-port=0",
                "--remote-allow-origins=*",
            ]
            + list(extra_args or [])
            + [
                "about:blank",
            ]
        )
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = os.path.join(self.profile_dir, "DevToolsActivePort")
        debug_port = None
        for _ in range(60):
            try:
                with open(port_file) as f:
                    debug_port = int(f.readline().strip())
                break
            except (OSError, ValueError):
                time.sleep(0.25)
        if debug_port is None:
            raise RuntimeError("no debug port")
        ws_url = None
        for _ in range(60):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json", timeout=2))
                ws_url = next(t for t in tabs if t["type"] == "page")["webSocketDebuggerUrl"]
                break
            except (OSError, ValueError, KeyError, StopIteration, json.JSONDecodeError):
                time.sleep(0.25)
        import websocket

        self.ws = websocket.create_connection(ws_url, timeout=15)
        self.counter = 0

    def cmd(self, method, params=None):
        self.counter += 1
        self.ws.send(json.dumps({"id": self.counter, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.counter:
                return msg.get("result", {})

    def navigate(self, url):
        self.cmd("Page.enable")
        self.cmd("Page.navigate", {"url": url})
        time.sleep(2.0)

    def eval_json(self, expr):
        res = self.cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return json.loads(res["result"]["value"])

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        shutil.rmtree(self.profile_dir, ignore_errors=True)


def _drive_raw_cdp_scenario(browser):
    """The contract scenarios driven through raw Input.dispatch* calls."""

    def move(x, y):
        browser.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})

    # 1. first move after navigation (no prior pointer position exists)
    move(100, 100)
    time.sleep(0.05)
    # 2. stationary pointer - same coordinates dispatched again
    move(100, 100)
    time.sleep(0.05)
    # 3. drag inside zone-a: press, move in steps, release at endpoint
    browser.cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": 150, "y": 120, "button": "left", "clickCount": 1})
    time.sleep(0.05)

    def drag_move(x, y):
        browser.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "left", "buttons": 1})

    for i in range(1, 6):
        drag_move(150 + i * 20, 120 + i * 10)
        time.sleep(0.03)
    browser.cmd("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 250, "y": 170, "button": "left", "clickCount": 1})
    time.sleep(0.05)
    # 4. boundary crossing: move from zone-a into zone-b in steps
    for i in range(1, 6):
        move(250 + i * 60, 150)
        time.sleep(0.03)


def _judge_application_outcome(testcase, log, label):
    """Application-level invariants that must hold regardless of batch shape."""
    testcase.assertTrue(log, f"{label}: no events recorded")
    for e in log:
        testcase.assertTrue(e["isTrusted"], f"{label}: untrusted {e['type']}")

    downs = [e for e in log if e["type"] == "pointerdown"]
    ups = [e for e in log if e["type"] == "pointerup"]
    testcase.assertEqual(len(downs), 1, f"{label}: expected exactly one pointerdown, got {len(downs)}")
    testcase.assertEqual(len(ups), 1, f"{label}: expected exactly one pointerup, got {len(ups)}")

    ids = {e["pointerId"] for e in log}
    testcase.assertEqual(len(ids), 1, f"{label}: pointer identity must survive the gesture, got {ids}")

    # button state during the drag: every move between down and up carries buttons=1
    down_idx = log.index(downs[0])
    up_idx = log.index(ups[0])
    testcase.assertLess(down_idx, up_idx, f"{label}: press must precede release")
    drag_moves = [e for e in log[down_idx + 1 : up_idx] if e["type"] == "pointermove"]
    testcase.assertTrue(drag_moves, f"{label}: no drag moves captured")
    for e in drag_moves:
        testcase.assertEqual(e["buttons"], 1, f"{label}: drag move at {e['x']},{e['y']} lost button state")
    post_moves = [e for e in log[up_idx + 1 :] if e["type"] == "pointermove"]
    for e in post_moves:
        testcase.assertEqual(e["buttons"], 0, f"{label}: post-release move at {e['x']},{e['y']} still has buttons set")

    # drag reaches the endpoint: the last move before release matches the release coordinates
    testcase.assertEqual(drag_moves[-1]["x"], 250, f"{label}: drag endpoint x diverged")
    testcase.assertEqual(drag_moves[-1]["y"], 170, f"{label}: drag endpoint y diverged")
    testcase.assertEqual(ups[0]["x"], 250)
    testcase.assertEqual(ups[0]["y"], 170)

    # boundary delivery: moves land in both zones, no event loss at the boundary
    targets = {e["target"] for e in log if e["type"] == "pointermove"}
    testcase.assertIn("zone-a", targets, f"{label}: zone-a never saw moves")
    testcase.assertIn("zone-b", targets, f"{label}: zone-b never saw moves - boundary loss")

    # coordinate fidelity: dispatched positions arrive unmangled (within 1px of integers we sent)
    first = next(e for e in log if e["type"] == "pointermove")
    testcase.assertAlmostEqual(first["x"], 100, delta=1.0)
    testcase.assertAlmostEqual(first["y"], 100, delta=1.0)


class TestInputCoalescedContract(unittest.TestCase):
    """What the application receives today, and the invariants any future
    fabrication must preserve."""

    def test_contract_via_raw_cdp(self):
        with _ProbeServer() as probe:
            browser = _RawCdpBrowser()
            try:
                browser.navigate(f"http://127.0.0.1:{probe.port}/probe.html")
                _drive_raw_cdp_scenario(browser)
                api_shape = browser.eval_json("JSON.stringify(window.apiShape)")
                log = browser.eval_json("JSON.stringify(window.log)")
            finally:
                browser.close()

        print(f"\n  api shape: {api_shape}")
        self.assertTrue(api_shape["isSecureContext"], "loopback must be a secure context for the API to be exposed")
        self.assertTrue(api_shape["hasGetCoalesced"], "getCoalescedEvents API must exist")

        _judge_application_outcome(self, log, "raw-cdp")

        # --- the batch shape record: what fabrication research has to match ---
        moves = [e for e in log if e["type"] == "pointermove"]
        counts = [e["coalescedCount"] for e in moves if e["coalescedCount"] is not None]
        print(f"  coalesced counts per move: {counts}")
        print(f"  moves: {len(moves)}, distinct counts: {sorted(set(counts))}")
        # today: stock chromium yields exactly one entry per CDP-dispatched move
        self.assertTrue(all(c == 1 for c in counts), "stock contract: every move exposes exactly one coalesced entry")
        # the single entry is the event itself - positions and timestamps coincide
        first_move = moves[0]
        entry = first_move["coalesced"][0]
        self.assertAlmostEqual(entry["x"], first_move["x"], delta=0.01)
        self.assertAlmostEqual(entry["ts"], first_move["ts"], delta=0.5)

        # first move and stationary move both record - no crash, no loss
        self.assertGreaterEqual(len(moves), 12, "all scenario moves must be delivered")

    def test_contract_via_chromedriver_actions(self):
        """Same contract through the production input path (chromedriver)."""
        import sys

        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
        os.environ.setdefault("STEALTH_PROFILE_SEED", "12345")
        from flaresolverr import utils

        with _ProbeServer() as probe:
            driver = utils.get_webdriver()
            try:
                driver.get(f"http://127.0.0.1:{probe.port}/probe.html")
                time.sleep(1.5)
                from selenium.webdriver.common.action_chains import ActionChains

                # first move + stationary
                ActionChains(driver).move_by_offset(100, 100).perform()
                ActionChains(driver).move_by_offset(0, 0).perform()
                # drag inside zone-a
                zone_a = driver.find_element("id", "zone-a")
                ac = ActionChains(driver)
                ac.move_to_element_with_offset(zone_a, 100, 70).click_and_hold()
                for i in range(1, 6):
                    ac.move_by_offset(20, 10)
                ac.release().perform()
                # boundary crossing into zone-b
                zone_b = driver.find_element("id", "zone-b")
                ActionChains(driver).move_to_element_with_offset(zone_b, 100, 100).perform()
                time.sleep(0.5)
                api_shape = json.loads(driver.execute_script("return JSON.stringify(window.apiShape)"))
                log = json.loads(driver.execute_script("return JSON.stringify(window.log)"))
            finally:
                driver.quit()

        print(f"\n  chromedriver api shape: {api_shape}")
        # NOTE: chromedriver move_by_offset coordinates are viewport-relative
        # and accumulation-dependent - the outcome judge uses the raw-cdp
        # coordinate assertions, so here we check outcome invariants that are
        # coordinate-free plus batch shape.
        for e in log:
            self.assertTrue(e["isTrusted"])
        downs = [e for e in log if e["type"] == "pointerdown"]
        ups = [e for e in log if e["type"] == "pointerup"]
        self.assertEqual(len(downs), 1)
        self.assertEqual(len(ups), 1)
        ids = {e["pointerId"] for e in log}
        self.assertEqual(len(ids), 1)
        down_idx = log.index(downs[0])
        up_idx = log.index(ups[0])
        drag_moves = [e for e in log[down_idx + 1 : up_idx] if e["type"] == "pointermove"]
        self.assertTrue(drag_moves, "chromedriver drag produced no moves")
        for e in drag_moves:
            self.assertEqual(e["buttons"], 1, "chromedriver drag move lost button state")
        moves = [e for e in log if e["type"] == "pointermove"]
        counts = [e["coalescedCount"] for e in moves if e["coalescedCount"] is not None]
        print(f"  chromedriver coalesced counts: {counts}")
        self.assertTrue(all(c == 1 for c in counts), "chromedriver path: same one-entry stock shape")
        # chromedriver drag: movement deltas must be nonzero along the gesture
        deltas = [(e["movementX"], e["movementY"]) for e in drag_moves]
        self.assertTrue(any(abs(dx) > 0 or abs(dy) > 0 for dx, dy in deltas), "drag moves must carry movement deltas")


class TestInputCoalescingFabrication(unittest.TestCase):
    """Layer-3 fabrication validation (issue #195): with the opt-in arm
    enabled, every pointermove must carry a hardware-shaped batch. Judged on
    the reference spec's measurable invariants plus oracle-exact positions
    where the screen/widget offset permits prediction."""

    @classmethod
    def setUpClass(cls):
        from flaresolverr import utils

        if not utils._custom_chromium_has_patch("input-coalescing"):
            raise unittest.SkipTest("binary does not advertise input-coalescing")

    SEED = "12345"

    def _launch(self):
        return _RawCdpBrowser(
            extra_args=[
                "--stealth-input-coalescing",
                f"--stealth-profile-seed={self.SEED}",
            ]
        )

    def _capture(self, browser, moves):
        with _ProbeServer() as server:
            browser.navigate(f"http://127.0.0.1:{server.port}/probe.html")
            browser.cmd("Runtime.evaluate", {"expression": "window.log = []"})
            for x, y in moves:
                browser.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
                time.sleep(0.05)
            time.sleep(0.3)
            return browser.eval_json("JSON.stringify(window.log)")

    def test_fabricated_batch_shape(self):
        browser = self._launch()
        try:
            log = self._capture(browser, [(100, 100), (110, 100), (120, 100), (130, 100)])
        finally:
            browser.close()
        moves = [e for e in log if e["type"] == "pointermove"]
        self.assertGreaterEqual(len(moves), 3, "moves missing")
        for e in moves[1:]:  # skip the first positioning move
            count = e["coalescedCount"]
            self.assertIsNotNone(count)
            self.assertIn(
                count,
                (3, 4, 5),
                f"batch count {count} outside the reference 3..5 shape",
            )
            entries = e["coalesced"]
            # last entry coincides with the dispatched event - the real one
            last = entries[-1]
            self.assertAlmostEqual(last["x"], e["x"], places=4)
            self.assertAlmostEqual(last["y"], e["y"], places=4)
            self.assertAlmostEqual(last["ts"], e["ts"], places=3)
            # timestamps strictly ascending, interior entries inside the
            # prior 16ms frame (100us timestamp clamping tolerated)
            for k in range(len(entries) - 1):
                self.assertLessEqual(
                    entries[k]["ts"],
                    entries[k + 1]["ts"] + 1e-9,
                    "coalesced timestamps must ascend",
                )
            for interior in entries[:-1]:
                back_ms = e["ts"] - interior["ts"]
                self.assertGreater(back_ms, 0.05, "interior entry not in the past")
                self.assertLess(back_ms, 16.5, "interior entry beyond the prior frame")
            self.assertTrue(e["isTrusted"])

    def test_positions_lerp_bounded(self):
        browser = self._launch()
        try:
            log = self._capture(browser, [(100, 200), (160, 200), (220, 200)])
        finally:
            browser.close()
        moves = [e for e in log if e["type"] == "pointermove"]
        # pure horizontal 60px moves: entries must sit on the lerp line
        # within jitter bounds (+-0.15px plus fp slack)
        for e in moves[1:]:
            for interior in e["coalesced"][:-1]:
                self.assertAlmostEqual(interior["y"], 200.0, delta=0.16)
                self.assertLess(abs(interior["x"] - e["x"]), 60.0)

    def test_stationary_pointer_batch(self):
        browser = self._launch()
        try:
            log = self._capture(browser, [(300, 300), (300, 300)])
        finally:
            browser.close()
        moves = [e for e in log if e["type"] == "pointermove"]
        e = moves[-1]
        if e["coalescedCount"] and e["coalescedCount"] > 1:
            for interior in e["coalesced"][:-1]:
                # degenerate movement vector: jitter-only spread
                self.assertAlmostEqual(interior["x"], 300.0, delta=0.16)
                self.assertAlmostEqual(interior["y"], 300.0, delta=0.16)

    def test_same_seed_replay_deterministic(self):
        logs = []
        for _ in range(2):
            browser = self._launch()
            try:
                logs.append(self._capture(browser, [(100, 100), (150, 140), (200, 180)]))
            finally:
                browser.close()

        def shape(log):
            return [(e["coalescedCount"], [(c["x"], c["y"]) for c in (e["coalesced"] or [])]) for e in log if e["type"] == "pointermove"]

        self.assertEqual(shape(logs[0]), shape(logs[1]), "same-seed replay must be byte-identical")

    def test_cross_seed_varies(self):
        shapes = []
        for seed in ("12345", "54321"):
            browser = _RawCdpBrowser(extra_args=["--stealth-input-coalescing", f"--stealth-profile-seed={seed}"])
            try:
                log = self._capture(browser, [(100, 100), (150, 140), (200, 180), (250, 220), (300, 260)])
            finally:
                browser.close()
            shapes.append(
                [(e["coalescedCount"], [(round(c["x"], 4), round(c["y"], 4)) for c in (e["coalesced"] or [])]) for e in log if e["type"] == "pointermove"]
            )
        self.assertNotEqual(shapes[0], shapes[1], "distinct seeds must not collapse to identical batches")

    def test_off_by_default_stock_shape(self):
        # without the opt-in the stock singleton shape must persist
        browser = _RawCdpBrowser(extra_args=[f"--stealth-profile-seed={self.SEED}"])
        try:
            log = self._capture(browser, [(100, 100), (110, 100)])
        finally:
            browser.close()
        moves = [e for e in log if e["type"] == "pointermove"]
        counts = [e["coalescedCount"] for e in moves if e["coalescedCount"] is not None]
        self.assertTrue(counts, "no moves captured")
        self.assertTrue(all(c == 1 for c in counts), f"stock shape broken: {counts}")


if __name__ == "__main__":
    unittest.main()
