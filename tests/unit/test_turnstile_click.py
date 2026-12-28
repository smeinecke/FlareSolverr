"""Unit tests for the embedded-Turnstile CDP click solver."""

import json
from unittest.mock import MagicMock

from flaresolverr import turnstile_click as tc
from flaresolverr.mouse_input import MouseClickPlan, MouseSample


def _iframe_node(backend_id: int, src: str) -> dict:
    return {"nodeName": "IFRAME", "backendNodeId": backend_id, "attributes": ["src", src], "children": []}


def test_find_turnstile_iframes_finds_widget_in_shadow_root():
    doc = {
        "nodeName": "#document",
        "children": [
            {
                "nodeName": "DIV",
                "children": [],
                "shadowRoots": [
                    {
                        "nodeName": "#shadow-root",
                        "children": [
                            _iframe_node(7, "https://challenges.cloudflare.com/turnstile/x"),
                        ],
                    },
                ],
            },
            _iframe_node(9, "https://example.com/embed"),
        ],
    }
    found = []
    tc._find_turnstile_iframes(doc, found)
    assert found == [7]


def test_find_turnstile_iframes_descends_into_content_document():
    doc = {
        "nodeName": "#document",
        "children": [
            {
                "nodeName": "IFRAME",
                "backendNodeId": 3,
                "attributes": ["src", "https://x"],
                "children": [],
                "contentDocument": {
                    "nodeName": "#document",
                    "children": [
                        _iframe_node(11, "https://challenges.cloudflare.com/cdn-cgi/x"),
                    ],
                },
            },
        ],
    }
    found = []
    tc._find_turnstile_iframes(doc, found)
    assert found == [11]


def test_checkbox_position_normal_widget():
    x, y = tc._checkbox_position((10, 20, 310, 85))
    assert 40 - 3 <= x <= 40 + 3  # x0+30 +- jitter
    assert 52.5 - 3 <= y <= 52.5 + 3


def test_checkbox_position_compact_widget():
    x, y = tc._checkbox_position((10, 20, 160, 160))
    assert 40 - 3 <= x <= 40 + 3
    assert 55 - 3 <= y <= 55 + 3


def test_iframe_rect_rejects_tiny_or_missing(monkeypatch):
    driver = MagicMock()
    driver.execute_cdp_cmd.return_value = {"quads": [[0, 0, 50, 0, 50, 20, 0, 20]]}
    assert tc._iframe_rect(driver, 1) is None
    driver.execute_cdp_cmd.return_value = {"quads": []}
    assert tc._iframe_rect(driver, 1) is None
    driver.execute_cdp_cmd.side_effect = Exception("no cdp")
    assert tc._iframe_rect(driver, 1) is None


def test_get_turnstile_response_returns_token_from_js():
    driver = MagicMock()
    driver.execute_script.return_value = "tok123"
    assert tc.get_turnstile_response(driver) == "tok123"
    driver.execute_script.side_effect = Exception("dead")
    assert tc.get_turnstile_response(driver) is None


def test_reset_turnstile_true_when_api_present():
    driver = MagicMock()
    driver.execute_script.return_value = True
    assert tc.reset_turnstile(driver) is True
    driver.execute_script.side_effect = Exception("dead")
    assert tc.reset_turnstile(driver) is False


def test_wait_for_turnstile_times_out_without_widget(monkeypatch):
    monkeypatch.setattr(tc, "_turnstile_iframes", lambda d: [])
    monkeypatch.setattr(tc.time, "sleep", lambda s: None)
    driver = MagicMock()
    assert tc.wait_for_turnstile(driver, timeout=0.01) is False


def test_wait_for_turnstile_finds_widget(monkeypatch):
    monkeypatch.setattr(tc, "_turnstile_iframes", lambda d: [5])
    driver = MagicMock()
    assert tc.wait_for_turnstile(driver, timeout=1) is True


def test_click_turnstile_returns_false_without_cdp():
    driver = MagicMock()
    driver.execute_cdp_cmd.side_effect = NotImplementedError("no cdp")
    assert tc.click_turnstile(driver, ready_timeout=0.1) is False


def test_click_turnstile_clicks_stable_widget(monkeypatch):
    driver = MagicMock()
    rect = (10, 20, 310, 85)
    played = []
    monkeypatch.setattr(tc, "_visible_turnstile_rect", lambda d, root=None: (7, rect))
    monkeypatch.setattr(tc, "_iframe_rect", lambda d, i: rect)
    monkeypatch.setattr(tc, "generate_mouse_click", lambda start, target_rect, target, bounds, rng=None: MagicMock(release_position=(41, 53)))
    monkeypatch.setattr(tc, "play_mouse_click_with_cdp", lambda d, plan: played.append(plan) or plan.release_position)
    monkeypatch.setattr(tc.time, "sleep", lambda s: None)
    ticks = iter(range(100))
    monkeypatch.setattr(tc.time, "time", lambda: next(ticks))
    assert tc.click_turnstile(driver, ready_timeout=10) is True
    assert len(played) == 1
    assert driver._flaresolverr_mouse_pos == (41, 53)


def _click_driver(stash=None):
    driver = MagicMock()
    driver._flaresolverr_mouse_pos = stash

    def cdp(method, params):
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"clientWidth": 800, "clientHeight": 600}}
        raise AssertionError(f"unexpected CDP call: {method}")

    driver.execute_cdp_cmd.side_effect = cdp
    return driver


def _capture_plan(monkeypatch):
    calls = []

    def fake_plan(start, target_rect, target, bounds, rng=None):
        calls.append((start, target_rect, target, bounds))
        return MouseClickPlan(
            samples=(MouseSample(round(start[0]), round(start[1]), 0.0), MouseSample(round(target[0]), round(target[1]), 0.02)),
            settle_delay=0.01,
            hold_before_adjust=0.01,
            hold_after_adjust=0.01,
            release_position=(round(target[0]), round(target[1])),
        )

    monkeypatch.setattr(tc, "generate_mouse_click", fake_plan)
    return calls


def test_human_click_starts_outside_iframe(monkeypatch):
    calls = _capture_plan(monkeypatch)
    played = []
    monkeypatch.setattr(tc, "play_mouse_click_with_cdp", lambda d, plan: played.append(plan) or plan.release_position)
    driver = _click_driver()
    rect = (100.0, 50.0, 400.0, 115.0)

    tc._human_click(driver, 125.0, 80.0, rect)

    start, target_rect, target, bounds = calls[0]
    assert target_rect == tc._target_rect(125.0, 80.0)
    assert bounds == (0.0, 0.0, 800.0, 600.0)
    assert not (rect[0] <= start[0] <= rect[2] and rect[1] <= start[1] <= rect[3])
    assert driver._flaresolverr_mouse_pos == (125, 80)
    assert len(played) == 1


def test_human_click_resumes_from_pointer_stash(monkeypatch):
    calls = _capture_plan(monkeypatch)
    monkeypatch.setattr(tc, "play_mouse_click_with_cdp", lambda d, plan: plan.release_position)
    driver = _click_driver(stash=(500.0, 300.0))
    rect = (100.0, 50.0, 400.0, 115.0)

    tc._human_click(driver, 125.0, 80.0, rect)

    assert calls[0][0] == (500.0, 300.0)


def test_human_click_clears_stash_on_playback_failure(monkeypatch):
    _capture_plan(monkeypatch)

    def fail(driver, plan):
        raise RuntimeError("cdp failed")

    monkeypatch.setattr(tc, "play_mouse_click_with_cdp", fail)
    driver = _click_driver(stash=(500.0, 300.0))

    try:
        tc._human_click(driver, 125.0, 80.0, (100.0, 50.0, 400.0, 115.0))
    except RuntimeError:
        pass
    else:
        raise AssertionError("playback failure did not propagate")

    assert driver._flaresolverr_mouse_pos is None


def test_challenge_iframe_rect_uses_scanned_root_and_target(monkeypatch):
    first = _challenge_iframe(5, "F1")
    second = _challenge_iframe(6, "F2")
    root = {"nodeName": "#document", "children": [first, second]}
    driver = MagicMock()
    monkeypatch.setattr(tc, "_iframe_rect", lambda d, backend: {5: (10, 20, 310, 85), 6: (350, 100, 650, 165)}[backend])

    assert tc._challenge_iframe_rect(driver, root, (400, 120)) == (350, 100, 650, 165)
    assert tc._challenge_iframe_rect(driver, root) == (10, 20, 310, 85)


def _challenge_iframe(backend_id: int, frame_id: str = "F1") -> dict:
    return {
        "nodeName": "IFRAME",
        "backendNodeId": backend_id,
        "frameId": frame_id,
        "attributes": ["src", "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/f/abc"],
        "children": [],
    }


def _checkbox_node(backend_id: int) -> dict:
    return {"nodeName": "INPUT", "nodeId": 90 + backend_id, "backendNodeId": backend_id, "attributes": ["type", "checkbox"], "children": []}


def _frame_dom(children: list) -> dict:
    return {"nodeName": "#document", "children": [{"nodeName": "HTML", "children": [{"nodeName": "BODY", "children": children}]}]}


def _probe_driver(page_dom: dict, iframe_border=None):
    driver = MagicMock()
    driver.capabilities = {"goog:chromeOptions": {"debuggerAddress": "127.0.0.1:1234"}}

    def cdp(method, params):
        if method == "DOM.getDocument":
            return {"root": page_dom}
        if method == "DOM.getBoxModel":
            return {"model": {"border": iframe_border}}
        raise AssertionError(f"unexpected page-session CDP call: {method}")

    driver.execute_cdp_cmd.side_effect = cdp
    return driver


class _FakeWS:
    """Minimal websocket double: replies to each sent CDP command in order."""

    def __init__(self, handlers):
        self._handlers = handlers
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def recv(self, timeout=2):
        msg = self.sent[-1]
        result = self._handlers[msg["method"]](msg.get("params") or {})
        return json.dumps({"id": msg["id"], "result": result})


def _patch_probe(monkeypatch, targets, ws):
    monkeypatch.setattr(
        tc.requests,
        "get",
        lambda url, timeout: MagicMock(json=lambda: targets),
    )
    monkeypatch.setattr(tc, "connect", lambda *a, **k: ws)


def test_locate_turnstile_none_without_debugger_address():
    driver = MagicMock()
    driver.capabilities = {}
    driver.execute_cdp_cmd.return_value = {"root": {"nodeName": "#document", "children": [_challenge_iframe(5)]}}
    assert tc.locate_turnstile(driver) is None


def test_locate_turnstile_none_without_iframe(monkeypatch):
    driver = _probe_driver({"nodeName": "#document", "children": []})
    monkeypatch.setattr(tc.requests, "get", lambda url, timeout: MagicMock(json=lambda: []))
    assert tc.locate_turnstile(driver) is None


def test_locate_turnstile_none_without_frame_target(monkeypatch):
    driver = _probe_driver({"nodeName": "#document", "children": [_challenge_iframe(5)]})
    monkeypatch.setattr(tc.requests, "get", lambda url, timeout: MagicMock(json=lambda: [{"id": "OTHER"}]))
    assert tc.locate_turnstile(driver) is None


def test_locate_turnstile_none_on_listing_failure(monkeypatch):
    driver = _probe_driver({"nodeName": "#document", "children": [_challenge_iframe(5)]})

    def boom(url, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(tc.requests, "get", boom)
    assert tc.locate_turnstile(driver) is None


def test_locate_turnstile_returns_checkbox_viewport_coords(monkeypatch):
    page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    driver = _probe_driver(page_dom, iframe_border=[100, 50, 400, 50, 400, 115, 100, 115])
    frame_dom = _frame_dom([_checkbox_node(60)])
    ws = _FakeWS(
        {
            "DOM.getDocument": lambda p: {"root": frame_dom},
            "DOM.resolveNode": lambda p: {"object": {"objectId": "obj1"}},
            "Runtime.callFunctionOn": lambda p: {"result": {"value": {"checked": False, "disabled": False}}},
            "DOM.getBoxModel": lambda p: {"model": {"content": [9, 20, 182, 20, 182, 44, 9, 44]}},
        }
    )
    _patch_probe(monkeypatch, [{"id": "F1", "webSocketDebuggerUrl": "ws://x"}], ws)
    details = tc._locate_turnstile_details(driver)
    assert isinstance(details, tc._TurnstileCheckboxLocation)
    assert (details.x, details.y) == (195.5, 82.0)
    assert details.rect == (109.0, 70.0, 282.0, 94.0)
    assert tc.locate_turnstile(driver) == (195.5, 82.0)


def test_locate_turnstile_false_when_checkbox_checked(monkeypatch):
    page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    driver = _probe_driver(page_dom, iframe_border=[100, 50, 400, 50, 400, 115, 100, 115])
    ws = _FakeWS(
        {
            "DOM.getDocument": lambda p: {"root": _frame_dom([_checkbox_node(60)])},
            "DOM.resolveNode": lambda p: {"object": {"objectId": "obj1"}},
            "Runtime.callFunctionOn": lambda p: {"result": {"value": {"checked": True, "disabled": False}}},
        }
    )
    _patch_probe(monkeypatch, [{"id": "F1", "webSocketDebuggerUrl": "ws://x"}], ws)
    assert tc.locate_turnstile(driver) is False


def test_locate_turnstile_false_when_checkbox_disabled(monkeypatch):
    page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    driver = _probe_driver(page_dom, iframe_border=[100, 50, 400, 50, 400, 115, 100, 115])
    ws = _FakeWS(
        {
            "DOM.getDocument": lambda p: {"root": _frame_dom([_checkbox_node(60)])},
            "DOM.resolveNode": lambda p: {"object": {"objectId": "obj1"}},
            "Runtime.callFunctionOn": lambda p: {"result": {"value": {"checked": False, "disabled": True}}},
        }
    )
    _patch_probe(monkeypatch, [{"id": "F1", "webSocketDebuggerUrl": "ws://x"}], ws)
    assert tc.locate_turnstile(driver) is False


def test_locate_turnstile_false_when_frame_has_no_checkbox(monkeypatch):
    page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    driver = _probe_driver(page_dom)
    ws = _FakeWS({"DOM.getDocument": lambda p: {"root": _frame_dom([{"nodeName": "DIV", "children": []}])}})
    _patch_probe(monkeypatch, [{"id": "F1", "webSocketDebuggerUrl": "ws://x"}], ws)
    assert tc.locate_turnstile(driver) is False


def test_locate_turnstile_none_when_ws_fails(monkeypatch):
    page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    driver = _probe_driver(page_dom)
    monkeypatch.setattr(tc.requests, "get", lambda url, timeout: MagicMock(json=lambda: [{"id": "F1", "webSocketDebuggerUrl": "ws://x"}]))

    def boom(*a, **k):
        raise OSError("ws refused")

    monkeypatch.setattr(tc, "connect", boom)
    assert tc.locate_turnstile(driver) is None


def test_locate_turnstile_ignores_non_challenge_iframes(monkeypatch):
    page_dom = {
        "nodeName": "#document",
        "children": [
            _iframe_node(9, "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/f/ok"),
            _iframe_node(10, "https://challenges.cloudflare.com/report/feedback"),
        ],
    }
    driver = _probe_driver(page_dom)
    monkeypatch.setattr(tc.requests, "get", lambda url, timeout: MagicMock(json=lambda: []))
    assert tc.locate_turnstile(driver) is None


def test_click_turnstile_uses_exact_probe_coords(monkeypatch):
    clicks = []
    root = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    checkbox_rect = (118.0, 40.0, 128.0, 50.0)
    loc = tc._TurnstileCheckboxLocation(123.0, 45.0, checkbox_rect)
    monkeypatch.setattr(tc, "_document_root", lambda d: root)
    monkeypatch.setattr(tc, "_locate_turnstile_details", lambda d, root=None: loc)
    monkeypatch.setattr(tc, "_challenge_iframe_rect", lambda d, r, target=None: (100.0, 30.0, 400.0, 95.0))
    monkeypatch.setattr(tc, "_human_click", lambda d, x, y, entry_rect, target_rect=None: clicks.append((x, y, entry_rect, target_rect)))
    driver = MagicMock()
    assert tc.click_turnstile(driver, ready_timeout=1) is True
    assert clicks == [(123.0, 45.0, (100.0, 30.0, 400.0, 95.0), checkbox_rect)]


def test_click_turnstile_suppresses_blind_click_when_not_interactive(monkeypatch):
    monkeypatch.setattr(tc, "_locate_turnstile_details", lambda d, root=None: False)
    monkeypatch.setattr(tc.time, "sleep", lambda s: None)
    driver = MagicMock()
    assert tc.click_turnstile(driver, ready_timeout=0.05) is True
    calls = [c[0][0] for c in driver.execute_cdp_cmd.call_args_list]
    assert "Input.dispatchMouseEvent" not in calls


def test_click_turnstile_geometry_fallback_when_probe_unavailable(monkeypatch):
    monkeypatch.setattr(tc, "_locate_turnstile_details", lambda d, root=None: None)
    driver = MagicMock()
    rect = (10, 20, 310, 85)
    plans = []
    monkeypatch.setattr(tc, "_visible_turnstile_rect", lambda d, root=None: (7, rect))
    monkeypatch.setattr(tc, "_iframe_rect", lambda d, i: rect)

    def fake_plan(start, target_rect, target, bounds, rng=None):
        plan = MagicMock(release_position=(41, 53))
        plan.start = start
        plan.target_rect = target_rect
        plan.target = target
        plans.append(plan)
        return plan

    monkeypatch.setattr(tc, "generate_mouse_click", fake_plan)
    monkeypatch.setattr(tc, "play_mouse_click_with_cdp", lambda d, plan: plan.release_position)
    monkeypatch.setattr(tc.time, "sleep", lambda s: None)
    ticks = iter(range(100))
    monkeypatch.setattr(tc.time, "time", lambda: next(ticks))
    assert tc.click_turnstile(driver, ready_timeout=10) is True
    assert len(plans) == 1
    assert plans[0].target_rect == tc._target_rect(*plans[0].target)
    assert plans[0].target_rect != rect
    assert driver._flaresolverr_mouse_pos == (41, 53)


def test_checkbox_scan_continues_after_broken_input(monkeypatch):
    """A display:none/detached first checkbox must not hide a later clickable one."""
    page_dom = {"nodeName": "#document", "children": [_challenge_iframe(5, "F1")]}
    driver = _probe_driver(page_dom, iframe_border=[100, 50, 400, 50, 400, 115, 100, 115])
    frame_dom = _frame_dom([_checkbox_node(60), _checkbox_node(61)])

    def resolve(params):
        if params.get("backendNodeId") == 60:
            raise RuntimeError("Could not compute box model")
        return {"object": {"objectId": "obj61"}}

    ws = _FakeWS(
        {
            "DOM.getDocument": lambda p: {"root": frame_dom},
            "DOM.resolveNode": resolve,
            "Runtime.callFunctionOn": lambda p: {"result": {"value": {"checked": False, "disabled": False}}},
            "DOM.getBoxModel": lambda p: {"model": {"content": [9, 20, 182, 20, 182, 44, 9, 44]}},
        }
    )
    _patch_probe(monkeypatch, [{"id": "F1", "webSocketDebuggerUrl": "ws://x"}], ws)
    assert tc.locate_turnstile(driver) == (195.5, 82.0)


def test_click_turnstile_scans_document_once_per_iteration(monkeypatch):
    """The exact probe and the geometry fallback share one pierced document scan."""
    shared_root = {"nodeName": "#document", "children": []}
    scans = []

    def cdp(method, params):
        if method == "DOM.getDocument":
            scans.append(1)
            return {"root": shared_root}
        raise NotImplementedError(method)

    driver = MagicMock()
    driver.capabilities = {}  # no debuggerAddress: probe exits before any network use
    driver.execute_cdp_cmd.side_effect = cdp
    seen = []
    monkeypatch.setattr(tc, "_visible_turnstile_rect", lambda d, root=None: seen.append(root) or (None, None))
    monkeypatch.setattr(tc.time, "sleep", lambda s: None)
    ticks = iter(range(100))
    monkeypatch.setattr(tc.time, "time", lambda: next(ticks))
    assert tc.click_turnstile(driver, ready_timeout=3) is False
    assert len(scans) >= 2  # loop iterated more than once
    # every geometry fallback received exactly the document scanned in that
    # iteration - no second pierced scan per iteration
    assert seen and all(root is shared_root for root in seen)
