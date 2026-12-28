"""Embedded Cloudflare Turnstile widget solving via trusted CDP mouse clicks.

Ported from FlareSolverr/FlareSolverr#1801. The widget lives inside a closed
shadow root, so it is located through DOM.getDocument with pierce=True and
clicked with real Input.dispatchMouseEvent events - untrusted JS clicks are
rejected by Turnstile. Only Chromium-family backends implement CDP; other
backends raise NotImplementedError which the callers treat as "not found".

Exact checkbox targeting (locate_turnstile) is ported from the locator part of
FlareSolverr/FlareSolverr#1735: the widget iframe is an out-of-process frame,
so its DOM is not reachable from the page session - the frame target is found
via the browser's /json/list endpoint and scanned over a separate websocket
session. When the probe is unavailable the fixed-offset geometry click is kept
as a fallback.
"""

import json
import logging
import random
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import requests
from websockets.sync.client import connect

from flaresolverr.backends.browser_context import BrowserContext
from flaresolverr.mouse_input import generate_mouse_click, play_mouse_click_with_cdp

logger = logging.getLogger(__name__)

TURNSTILE_IFRAME_SRC = "challenges.cloudflare.com"
# interactive widgets are served from the challenge-platform path; other
# challenges.cloudflare.com iframes (e.g. feedback/report frames) are ignored
TURNSTILE_FRAME_PATH = "/cdn-cgi/challenge-platform/"

# Human-simulation jitter uses the OS CSPRNG - the stdlib Mersenne Twister is
# flagged by bandit (B311) and SystemRandom is the documented alternative.
_rng = random.SystemRandom()


@dataclass(frozen=True)
class _TurnstileCheckboxLocation:
    x: float
    y: float
    rect: tuple[float, float, float, float]


def _node_attrs(node: dict) -> dict:
    attrs = node.get("attributes") or []
    return dict(zip(attrs[::2], attrs[1::2]))


def _iter_dom_nodes(node: dict):
    yield node
    for key in ("children", "shadowRoots"):
        for child in node.get(key) or ():
            yield from _iter_dom_nodes(child)
    content_doc = node.get("contentDocument")
    if content_doc:
        yield from _iter_dom_nodes(content_doc)


def _find_turnstile_iframes(node: dict, found: list) -> None:
    # DOM.getDocument with pierce=True includes closed shadow roots, where Turnstile hides its iframe
    for child in _iter_dom_nodes(node):
        if child.get("nodeName") == "IFRAME" and TURNSTILE_IFRAME_SRC in _node_attrs(child).get("src", ""):
            found.append(child["backendNodeId"])


def _document_root(driver: BrowserContext) -> dict:
    return (driver.execute_cdp_cmd("DOM.getDocument", {"depth": -1, "pierce": True}) or {}).get("root") or {}


def _turnstile_iframes(driver: BrowserContext, root: dict | None = None) -> list:
    if root is None:
        root = _document_root(driver)
    iframes = []
    _find_turnstile_iframes(root, iframes)
    return iframes


def _iframe_rect(driver: BrowserContext, backend_node_id: int) -> tuple | None:
    """Returns (x0, y0, x1, y1) in viewport CSS pixels, or None if the iframe is not visible."""
    try:
        quads = driver.execute_cdp_cmd("DOM.getContentQuads", {"backendNodeId": backend_node_id})["quads"]
    except Exception:  # noqa: BLE001
        return None
    if not quads:
        return None
    xs, ys = quads[0][0::2], quads[0][1::2]
    rect = (min(xs), min(ys), max(xs), max(ys))
    if rect[2] - rect[0] < 100 or rect[3] - rect[1] < 40:
        # not rendered yet, or an invisible (non-interactive) widget
        return None
    return rect


def _visible_turnstile_rect(driver: BrowserContext, root: dict | None = None) -> tuple:
    for backend_node_id in _turnstile_iframes(driver, root):
        try:
            driver.execute_cdp_cmd("DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend_node_id})
        except Exception as e:  # noqa: BLE001
            logger.debug("scrollIntoViewIfNeeded failed: %s", e)
        rect = _iframe_rect(driver, backend_node_id)
        if rect:
            return backend_node_id, rect
    return None, None


def _checkbox_position(rect: tuple) -> tuple:
    x0, y0, x1, y1 = rect
    if x1 - x0 < 200:
        # compact widget (150x140): checkbox in the upper part
        x, y = x0 + 30, y0 + 35
    else:
        # normal widget (300x65): checkbox on the left, vertically centered
        x, y = x0 + 30, (y0 + y1) / 2
    return x + _rng.uniform(-3, 3), y + _rng.uniform(-3, 3)


def _viewport_point(value, bounds: tuple) -> tuple[float, float] | None:
    try:
        x, y = value
        point = float(x), float(y)
    except (TypeError, ValueError):
        return None
    if not (bounds[0] <= point[0] < bounds[2] and bounds[1] <= point[1] < bounds[3]):
        return None
    return point


def _viewport_bounds(driver: BrowserContext, fallback_rect: tuple) -> tuple:
    try:
        metrics = driver.execute_cdp_cmd("Page.getLayoutMetrics", {})
        if isinstance(metrics, dict):
            viewport = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
            width, height = viewport.get("clientWidth"), viewport.get("clientHeight")
            if isinstance(width, (int, float)) and isinstance(height, (int, float)) and width > 0 and height > 0:
                return 0.0, 0.0, float(width), float(height)
    except Exception as e:  # noqa: BLE001
        logger.debug("viewport metrics probe failed: %s", e)
    try:
        size = driver.execute_script("return [window.innerWidth, window.innerHeight];")
        if isinstance(size, (list, tuple)) and len(size) >= 2 and all(isinstance(v, (int, float)) and v > 0 for v in size[:2]):
            return 0.0, 0.0, float(size[0]), float(size[1])
    except Exception as e:  # noqa: BLE001
        logger.debug("viewport script probe failed: %s", e)
    return 0.0, 0.0, max(float(fallback_rect[2]), 1.0), max(float(fallback_rect[3]), 1.0)


def _iframe_entry_start(iframe_rect: tuple, bounds: tuple) -> tuple:
    """Pick a start point just outside the iframe side with the most room."""
    x0, y0, x1, y1 = iframe_rect
    rooms = (
        (x0 - bounds[0], "left"),
        (bounds[2] - x1, "right"),
        (y0 - bounds[1], "top"),
        (bounds[3] - y1, "bottom"),
    )
    room, side = max(rooms, key=lambda item: item[0])
    if room <= 1:
        return bounds[0] + 1.0, bounds[1] + 1.0
    offset = max(1.0, min(room * 0.9, _rng.uniform(24.0, 120.0)))
    width, height = x1 - x0, y1 - y0
    if side == "left":
        return x0 - offset, _rng.uniform(y0 + height * 0.15, y1 - height * 0.15)
    if side == "right":
        return x1 + offset, _rng.uniform(y0 + height * 0.15, y1 - height * 0.15)
    if side == "top":
        return _rng.uniform(x0 + width * 0.15, x1 - width * 0.15), y0 - offset
    return _rng.uniform(x0 + width * 0.15, x1 - width * 0.15), y1 + offset


def _human_click(driver: BrowserContext, x: float, y: float, iframe_rect: tuple, target_rect: tuple | None = None) -> None:
    bounds = _viewport_bounds(driver, iframe_rect)
    start = _viewport_point(getattr(driver, "_flaresolverr_mouse_pos", None), bounds)
    if start is None:
        start = _iframe_entry_start(iframe_rect, bounds)
    if target_rect is None:
        target_rect = _target_rect(x, y)
    plan = generate_mouse_click(start, target_rect, (x, y), bounds, rng=_rng)
    try:
        release = play_mouse_click_with_cdp(driver, plan)
    except Exception:
        driver._flaresolverr_mouse_pos = None  # pyright: ignore[reportAttributeAccessIssue]
        raise
    driver._flaresolverr_mouse_pos = release  # pyright: ignore[reportAttributeAccessIssue]


def _challenge_iframe_rect(driver: BrowserContext, root: dict, target: tuple | None = None) -> tuple | None:
    """Return the visible challenge iframe rect from an already-scanned DOM root."""
    first = None
    for node in _iter_dom_nodes(root):
        if not _is_challenge_iframe(node) or not node.get("backendNodeId"):
            continue
        rect = _iframe_rect(driver, node["backendNodeId"])
        if not rect:
            continue
        if first is None:
            first = rect
        if target and rect[0] <= target[0] <= rect[2] and rect[1] <= target[1] <= rect[3]:
            return rect
    return first


def _target_rect(x: float, y: float) -> tuple:
    return x - 15.0, y - 15.0, x + 15.0, y + 15.0


def _debugger_address(driver: BrowserContext) -> str | None:
    try:
        caps = driver.capabilities or {}
    except Exception:  # noqa: BLE001
        return None
    return (caps.get("goog:chromeOptions") or {}).get("debuggerAddress")


def _frame_cdp(ws, call_id: int, method: str, params: dict | None = None) -> dict:
    ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
    while True:
        reply = json.loads(ws.recv(timeout=2))
        if reply.get("id") == call_id:
            if "error" in reply:
                raise RuntimeError(f"{method}: {reply['error']}")
            return reply.get("result") or {}


def _is_challenge_iframe(node: dict) -> bool:
    if node.get("nodeName") != "IFRAME":
        return False
    parsed = urlparse(_node_attrs(node).get("src", ""))
    return parsed.hostname == TURNSTILE_IFRAME_SRC and TURNSTILE_FRAME_PATH in parsed.path


def _frame_checkbox_position(driver: BrowserContext, ws, frame_node: dict) -> _TurnstileCheckboxLocation | bool:
    """Scans one frame target for a clickable checkbox.

    Returns viewport coordinates and rect for a clickable checkbox, or False when
    the frame DOM was loaded but no clickable checkbox exists right now."""
    frame_doc = _frame_cdp(ws, 1, "DOM.getDocument", {"depth": -1, "pierce": True}).get("root") or {}
    call_id = 2
    for node in _iter_dom_nodes(frame_doc):
        if node.get("nodeName", "").upper() != "INPUT" or _node_attrs(node).get("type", "").lower() != "checkbox":
            continue
        key = "backendNodeId" if node.get("backendNodeId") else "nodeId"
        try:
            checked, disabled, call_id = _checkbox_state(ws, node[key], key, call_id)
            if checked or disabled:
                continue
            box = _frame_cdp(ws, call_id, "DOM.getBoxModel", {key: node[key]})
            call_id += 1
        except Exception as e:  # noqa: BLE001
            # one uninspectable checkbox (detached, display:none) must not
            # abort the scan of the remaining inputs in this frame
            logger.debug("Turnstile checkbox inspection failed: %s", e)
            continue
        content = (box.get("model") or {}).get("content")
        if not content:
            continue
        iframe_box = driver.execute_cdp_cmd("DOM.getBoxModel", {"backendNodeId": frame_node["backendNodeId"]})
        border = (iframe_box.get("model") or {}).get("border")
        if not border:
            continue
        xs, ys = content[0::2], content[1::2]
        origin_x = min(border[0::2])
        origin_y = min(border[1::2])
        rect = (origin_x + min(xs), origin_y + min(ys), origin_x + max(xs), origin_y + max(ys))
        x = (rect[0] + rect[2]) / 2.0
        y = (rect[1] + rect[3]) / 2.0
        return _TurnstileCheckboxLocation(x, y, rect)
    return False


def _checkbox_state(ws, node_ref: int, key: str, call_id: int) -> tuple:
    """Resolves one checkbox node and reads its checked/disabled state.

    Returns (checked, disabled, next_call_id)."""
    resolved = _frame_cdp(ws, call_id, "DOM.resolveNode", {key: node_ref})
    object_id = (resolved.get("object") or {}).get("objectId")
    if not object_id:
        raise RuntimeError("DOM.resolveNode returned no object")
    state = _frame_cdp(
        ws,
        call_id + 1,
        "Runtime.callFunctionOn",
        {
            "objectId": object_id,
            "functionDeclaration": "function(){return {checked:!!this.checked,disabled:!!this.disabled}}",
            "returnByValue": True,
        },
    )
    value = (state.get("result") or {}).get("value") or {}
    return bool(value.get("checked")), bool(value.get("disabled")), call_id + 2


def _locate_turnstile_details(driver: BrowserContext, root: dict | None = None) -> _TurnstileCheckboxLocation | bool | None:
    """Locates the Turnstile checkbox and returns its viewport rect when clickable."""
    if root is None:
        root = _document_root(driver)
    debugger_address = _debugger_address(driver)
    if not debugger_address:
        return None
    try:
        targets = requests.get(f"http://{debugger_address}/json/list", timeout=2).json()
    except Exception as e:  # noqa: BLE001
        logger.debug("Turnstile frame-target listing failed: %s", e)
        return None
    if not isinstance(targets, list):
        return None
    targets_by_id = {t.get("id"): t for t in targets if isinstance(t, dict)}
    saw_widget = False
    scanned = False
    for node in _iter_dom_nodes(root):
        if not _is_challenge_iframe(node):
            continue
        saw_widget = True
        frame_id = node.get("frameId") or (node.get("contentDocument") or {}).get("frameId")
        target = targets_by_id.get(frame_id) if frame_id else None
        ws_url = (target or {}).get("webSocketDebuggerUrl")
        if not ws_url:
            continue
        try:
            with connect(ws_url, open_timeout=1, close_timeout=1) as ws:
                result = _frame_checkbox_position(driver, ws, node)
        except Exception as e:  # noqa: BLE001
            logger.debug("Turnstile frame probe failed: %s", e)
            continue
        scanned = True
        if result is not False:
            return result
    # authoritative answer only when at least one frame DOM was scanned;
    # otherwise the probe is inconclusive and the geometry fallback applies
    return False if saw_widget and scanned else None


def locate_turnstile(driver: BrowserContext, root: dict | None = None) -> tuple | bool | None:
    """Locates the Turnstile checkbox by attaching to the widget's frame target.

    Returns (x, y) viewport coordinates of a clickable checkbox, False when a
    challenge widget is present but authoritative scans found no clickable
    checkbox (verifying, solved or disabled), or None when the exact probe could
    not run (no debuggerAddress, no frame target, transport errors) and the
    caller should fall back to geometry-based targeting."""
    result = _locate_turnstile_details(driver, root)
    if isinstance(result, _TurnstileCheckboxLocation):
        return result.x, result.y
    return result


def get_turnstile_response(driver: BrowserContext) -> str | None:
    """Returns the current Turnstile token (from the JS API or any response input), or None."""
    try:
        return driver.execute_script("""
            try {
                if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
                    const r = window.turnstile.getResponse();
                    if (r) return r;
                }
            } catch (e) {}
            for (const el of document.querySelectorAll("input[name='cf-turnstile-response']")) {
                if (el.value) return el.value;
            }
            return null;
        """)
    except Exception:  # noqa: BLE001
        return None


def reset_turnstile(driver: BrowserContext) -> bool:
    """Asks the Turnstile JS API for a fresh challenge (needed when the widget ended in an error state)."""
    try:
        return bool(
            driver.execute_script("""
            if (window.turnstile && typeof window.turnstile.reset === 'function') {
                window.turnstile.reset();
                return true;
            }
            return false;
        """)
        )
    except Exception:  # noqa: BLE001
        return False


def wait_for_turnstile(driver: BrowserContext, timeout: float) -> bool:
    """Waits until a Turnstile iframe is present in the page (shadow roots included)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if _turnstile_iframes(driver):
                return True
        except Exception as e:  # noqa: BLE001
            logger.debug("Turnstile iframe probe failed: %s", e)
        time.sleep(0.5)
    return False


def click_turnstile(driver: BrowserContext, ready_timeout: float = 10) -> bool:
    """
    Clicks the Cloudflare Turnstile checkbox with real (trusted) mouse events sent through CDP.

    The exact frame probe (locate_turnstile) is tried first: it clicks the real
    checkbox coordinates and suppresses blind clicks while the widget is
    verifying or already solved. When the probe cannot run, the widget's fixed
    checkbox offset is used once the iframe position is stable.

    Returns True when a checkbox was clicked, or when a widget was observed in
    a non-interactive state (the caller's keyboard fallback would risk
    unchecking a solved widget). Returns False only when no widget is reachable.
    """
    deadline = time.time() + ready_timeout
    previous_rect = None
    widget_seen = False
    try:
        while time.time() < deadline:
            # one heavy pierced document scan per iteration, shared by the
            # exact probe and the geometry fallback - a second scan forces
            # layout on the live challenge page and stalls auto-verification
            root = _document_root(driver)
            loc = _locate_turnstile_details(driver, root)
            if isinstance(loc, _TurnstileCheckboxLocation):
                x, y = loc.x, loc.y
                target_rect = loc.rect
                iframe_rect = _challenge_iframe_rect(driver, root, (x, y)) or target_rect
                _human_click(driver, x, y, iframe_rect, target_rect)
                logger.debug(f"Turnstile checkbox clicked (exact) at ({x:.0f}, {y:.0f})")
                return True
            if loc is False:
                widget_seen = True
            else:
                backend_node_id, rect = _visible_turnstile_rect(driver, root)
                if rect and previous_rect and max(abs(a - b) for a, b in zip(rect, previous_rect)) < 1:
                    # the widget shows a spinner while it loads, give it time to show the checkbox
                    time.sleep(_rng.uniform(1.0, 2.0))
                    rect = _iframe_rect(driver, backend_node_id) or rect
                    x, y = _checkbox_position(rect)
                    _human_click(driver, x, y, rect, _target_rect(x, y))
                    logger.debug(f"Turnstile checkbox clicked at ({x:.0f}, {y:.0f})")
                    return True
                previous_rect = rect
            time.sleep(0.4)
        if widget_seen:
            logger.debug("Turnstile widget observed without a clickable checkbox")
            return True
        logger.debug("Turnstile widget not visible or not stable")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Turnstile click failed: {e}")
    return False
