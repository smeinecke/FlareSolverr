"""Integration validation for WebRTC UDP leak protection (issue #198).

Measured baseline (issue #198 evidence comment): chromium ICE traffic bypasses
HTTP and SOCKS5 proxies entirely - STUN binding requests egress direct even
when all other traffic transits the proxy - so a proxied browser exposes the
real host egress in srflx candidates. Protection disables non-proxied UDP via
the proxy-manager extension whenever a proxy is active.

Same-fixture ablation design (dedicated compose network, fixed addresses):
  docker compose -f docker-compose.webrtc-test.yml up -d

- browser direct traffic originates from the host bridge (172.30.0.1)
- proxy-transit traffic originates from the proxy container (172.30.0.21)
- the STUN server (172.30.0.10) logs every binding request - the on-wire truth
- the probe server (172.30.0.30) logs HTTP sources - the proxy positive control

Assertions derive from the measured baseline:
- protected proxied: zero candidates AND zero STUN traffic on the wire,
  while the HTTP navigation provably transits the proxy
- ablated proxied (STEALTH_WEBRTC_UDP_PROTECTION=0): the leak returns -
  srflx candidate present, STUN binding arrives from the direct route
- direct sessions are unaffected: candidates gather normally
"""

import json
import os
import shutil
import subprocess
import time
import unittest

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMPOSE_FILE = os.path.join(REPO_ROOT, "docker-compose.webrtc-test.yml")
PROBE_URL = "http://172.30.0.30:8080/probe"
PROXY_URL = "http://172.30.0.21:8888"


def _compose(*args):
    return subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, *args],
        capture_output=True, text=True, cwd=REPO_ROOT, timeout=30,
    )


def _fixtures_available():
    if not os.path.exists(COMPOSE_FILE):
        return False
    try:
        res = _compose("ps", "--status", "running", "-q", "webrtc-stun")
        return bool(res.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _stun_bindings():
    res = _compose("logs", "webrtc-stun", "--no-log-prefix")
    return [line for line in res.stdout.splitlines() if "BINDING-REQ" in line]


def _probe_navs():
    res = _compose("logs", "webrtc-probe-http", "--no-log-prefix")
    return [line for line in res.stdout.splitlines() if "/probe" in line]


def _gather_with_driver(proxy):
    """Drive the REAL production path: utils.get_webdriver with the fixture
    proxy, navigate the probe page, run ICE gathering, return candidates plus
    whether the probe page loaded at all."""
    from flaresolverr import utils

    driver = utils.get_webdriver(proxy=proxy, stealth_mode="off", for_session=True)
    try:
        driver.get(PROBE_URL)
        time.sleep(2)
        loaded = bool(driver.execute_script("return typeof window.__probe === 'object'"))
        if not loaded:
            return {"loaded": False, "candidates": None}
        driver.execute_script("window.__startGathering()")
        deadline = time.time() + 12
        while time.time() < deadline:
            state = driver.execute_script(
                "return {gs: window.__probe.gatheringState, eoc: window.__probe.endOfCandidates}"
            )
            if state.get("gs") == "complete" or state.get("eoc"):
                break
            time.sleep(0.3)
        candidates = driver.execute_script("return window.__probe.candidates")
        return {"loaded": True, "candidates": candidates}
    finally:
        driver.quit()


class TestWebRtcUdpProtection(unittest.TestCase):
    def setUp(self):
        if not _fixtures_available():
            self.skipTest("webrtc fixtures not running (docker compose -f docker-compose.webrtc-test.yml up -d)")
        self._saved_protection_env = os.environ.get("STEALTH_WEBRTC_UDP_PROTECTION")

    def tearDown(self):
        if self._saved_protection_env is None:
            os.environ.pop("STEALTH_WEBRTC_UDP_PROTECTION", None)
        else:
            os.environ["STEALTH_WEBRTC_UDP_PROTECTION"] = self._saved_protection_env

    def test_protected_proxied_session_leaks_nothing(self):
        os.environ.pop("STEALTH_WEBRTC_UDP_PROTECTION", None)
        bindings_before = len(_stun_bindings())
        result = _gather_with_driver({"url": PROXY_URL})
        time.sleep(1)
        new_bindings = _stun_bindings()[bindings_before:]
        navs = _probe_navs()

        print(f"\n  candidates: {result['candidates']}")
        print(f"  new stun bindings during arm: {len(new_bindings)}")
        print(f"  last probe nav: {navs[-1].strip() if navs else 'none'}")

        self.assertTrue(result["loaded"], "probe page must load through the proxy (positive control)")
        self.assertIsNotNone(result["candidates"])
        # the HTTP navigation must transit the proxy container - positive
        # control that the proxy was actually in the traffic path
        self.assertTrue(any("src=172.30.0.21" in n for n in navs), "probe navigation must originate from the proxy container")
        # zero candidates: non-proxied UDP is disabled, nothing to gather
        self.assertEqual(len(result["candidates"]), 0, "protected proxied session must expose zero candidates")
        # wire silence: no STUN binding requests may leave the host at all
        self.assertEqual(len(new_bindings), 0, f"no STUN traffic may egress when protected, saw: {new_bindings}")

    def test_optout_restores_the_leak(self):
        """Ablation control: same fixture, same binary, protection disabled -
        the bypass must return, proving causality of the protection."""
        os.environ["STEALTH_WEBRTC_UDP_PROTECTION"] = "0"
        bindings_before = len(_stun_bindings())
        result = _gather_with_driver({"url": PROXY_URL})
        time.sleep(1)
        new_bindings = _stun_bindings()[bindings_before:]

        print(f"\n  candidates: {[c['type'] for c in (result['candidates'] or [])]}")
        print(f"  new stun bindings during arm: {len(new_bindings)}")

        self.assertTrue(result["loaded"])
        self.assertIsNotNone(result["candidates"])
        types = [c["type"] for c in result["candidates"]]
        self.assertIn("srflx", types, "unprotected proxied session must expose a server-reflexive candidate")
        # the srflx address is the direct route, not the proxy - the leak itself
        srflx = next(c for c in result["candidates"] if c["type"] == "srflx")
        self.assertNotEqual(srflx["address"], "172.30.0.21", "srflx must not be the proxy - the leak is the direct route")
        self.assertGreater(len(new_bindings), 0, "STUN traffic must egress direct when unprotected")

    def test_direct_session_unaffected(self):
        """Protection is proxy-scoped: a direct session keeps normal WebRTC
        gathering (real-browser-authentic behavior)."""
        os.environ.pop("STEALTH_WEBRTC_UDP_PROTECTION", None)
        result = _gather_with_driver(None)
        print(f"\n  direct candidates: {[c['type'] for c in (result['candidates'] or [])]}")
        self.assertTrue(result["loaded"])
        self.assertIsNotNone(result["candidates"])
        self.assertGreater(len(result["candidates"]), 0, "direct sessions must gather candidates normally")


if __name__ == "__main__":
    unittest.main()
