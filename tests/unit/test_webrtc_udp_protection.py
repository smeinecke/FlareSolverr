"""Unit tests for WebRTC UDP leak protection (issue #198).

Chromium ICE traffic bypasses HTTP/SOCKS5 proxies entirely (measured baseline):
without protection a proxied browser exposes the real host egress in srflx
candidates. Protection disables non-proxied UDP via the proxy-manager
extension's chrome.privacy integration whenever a proxy is active.
"""
import json
import os
from unittest.mock import MagicMock

import pytest

from flaresolverr import utils


# --------------------------------------------------------------------- config
@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("", True),  # empty means default-on
        ("0", False),
        ("false", False),
        ("no", False),
    ],
)
def test_config_webrtc_udp_protection_parsing(monkeypatch, env, expected):
    monkeypatch.setenv("STEALTH_WEBRTC_UDP_PROTECTION", env)
    assert utils.get_config_webrtc_udp_protection() is expected


def test_config_webrtc_udp_protection_default_on(monkeypatch):
    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    assert utils.get_config_webrtc_udp_protection() is True


# ----------------------------------------------------------------- extension
def test_extension_manifest_declares_privacy_permission():
    ext_dir = utils._get_proxy_extension_dir()
    manifest = json.load(open(os.path.join(ext_dir, "manifest.json")))
    assert "privacy" in manifest["permissions"]


def test_extension_background_applies_policy_on_fixed_servers():
    ext_dir = utils._get_proxy_extension_dir()
    bg = open(os.path.join(ext_dir, "background.js"), encoding="utf-8").read()
    assert "disable_non_proxied_udp" in bg
    assert 'proxyConfig.mode === "fixed_servers"' in bg
    # protection must be chained into applyProxyConfig so every proxy state
    # transition (message-driven and startup restore) carries it
    assert "applyWebRtcProtection(proxyConfig" in bg


def test_extension_background_defaults_to_protection_enabled():
    ext_dir = utils._get_proxy_extension_dir()
    bg = open(os.path.join(ext_dir, "background.js"), encoding="utf-8").read()
    assert "var FLARESOLVERR_WEBRTC_PROTECTION = true;" in bg


def test_extension_copy_keeps_protection_by_default(monkeypatch):
    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    temp_dir, ext_id = utils._build_stealth_extension_dir()
    try:
        bg = open(os.path.join(temp_dir, "background.js"), encoding="utf-8").read()
        assert "var FLARESOLVERR_WEBRTC_PROTECTION = true;" in bg
    finally:
        import shutil

        shutil.rmtree(temp_dir, ignore_errors=True)


def test_extension_copy_rewrites_flag_on_optout(monkeypatch):
    monkeypatch.setenv("STEALTH_WEBRTC_UDP_PROTECTION", "0")
    temp_dir, ext_id = utils._build_stealth_extension_dir()
    try:
        bg = open(os.path.join(temp_dir, "background.js"), encoding="utf-8").read()
        assert "var FLARESOLVERR_WEBRTC_PROTECTION = false;" in bg
        assert "var FLARESOLVERR_WEBRTC_PROTECTION = true;" not in bg
    finally:
        import shutil

        shutil.rmtree(temp_dir, ignore_errors=True)


# -------------------------------------------------------------- backend gate
def _delegation_backend_names():
    return ["seleniumbase", "playwright", "camoufox"]


@pytest.mark.parametrize("backend", _delegation_backend_names())
def test_proxied_driver_on_unsupported_backend_fails_closed(monkeypatch, backend):
    """A valid proxy on a backend without the extension must raise, not leak."""
    monkeypatch.setenv("DRIVER_BACKEND", backend)
    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    with pytest.raises(RuntimeError, match="WebRTC UDP leak protection"):
        utils.get_webdriver(proxy={"url": "http://proxy:8080"}, stealth_mode="off")


@pytest.mark.parametrize("backend", _delegation_backend_names())
def test_unsupported_backend_optout_delegates(monkeypatch, backend):
    """Explicit opt-out is the documented escape hatch: delegation proceeds."""
    monkeypatch.setenv("DRIVER_BACKEND", backend)
    monkeypatch.setenv("STEALTH_WEBRTC_UDP_PROTECTION", "0")
    sentinel = object()
    mock_backend = MagicMock()
    mock_backend.create_driver.return_value = sentinel
    monkeypatch.setattr("flaresolverr.backends.get_backend", lambda name: mock_backend)

    driver = utils.get_webdriver(proxy={"url": "http://proxy:8080"}, stealth_mode="off")
    assert driver is sentinel


@pytest.mark.parametrize("backend", _delegation_backend_names())
def test_unsupported_backend_without_proxy_not_gated(monkeypatch, backend):
    """Direct drivers have nothing to leak - no error even with protection on."""
    monkeypatch.setenv("DRIVER_BACKEND", backend)
    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    sentinel = object()
    mock_backend = MagicMock()
    mock_backend.create_driver.return_value = sentinel
    monkeypatch.setattr("flaresolverr.backends.get_backend", lambda name: mock_backend)

    driver = utils.get_webdriver(proxy=None, stealth_mode="off")
    assert driver is sentinel


@pytest.mark.parametrize("backend", _delegation_backend_names())
def test_unsupported_backend_empty_proxy_not_gated(monkeypatch, backend):
    """An explicit empty proxy means direct mode - no leak vector, no error."""
    monkeypatch.setenv("DRIVER_BACKEND", backend)
    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    sentinel = object()
    mock_backend = MagicMock()
    mock_backend.create_driver.return_value = sentinel
    monkeypatch.setattr("flaresolverr.backends.get_backend", lambda name: mock_backend)

    driver = utils.get_webdriver(proxy={"url": ""}, stealth_mode="off")
    assert driver is sentinel


# ------------------------------------------------------- mutation-time gates
def _apply_proxy_on_mock(context_cls, proxy):
    """Invoke the unbound apply_proxy with a MagicMock self.

    The protection gate raises before any backend state is touched, so a
    plain mock is sufficient for the raising cases; for the pass-through
    cases the mock absorbs the context-recreation chain.
    """
    instance = MagicMock()
    context_cls.apply_proxy(instance, proxy)
    return instance


def test_playwright_apply_proxy_raises_with_valid_proxy(monkeypatch):
    from flaresolverr.backends.playwright import PlaywrightBrowserContext

    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    with pytest.raises(RuntimeError, match="WebRTC UDP leak protection"):
        _apply_proxy_on_mock(PlaywrightBrowserContext, {"url": "http://proxy:8080"})


def test_playwright_apply_proxy_optout_passes(monkeypatch):
    from flaresolverr.backends.playwright import PlaywrightBrowserContext

    monkeypatch.setenv("STEALTH_WEBRTC_UDP_PROTECTION", "0")
    instance = _apply_proxy_on_mock(PlaywrightBrowserContext, {"url": "http://proxy:8080"})
    # pass-through: the update was dispatched to the backend executor
    assert instance._executor.submit.called


def test_playwright_apply_proxy_clear_not_gated(monkeypatch):
    """Clearing a proxy moves toward direct - no leak vector, must not raise."""
    from flaresolverr.backends.playwright import PlaywrightBrowserContext

    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    _apply_proxy_on_mock(PlaywrightBrowserContext, {"url": ""})


def test_camoufox_apply_proxy_raises_with_valid_proxy(monkeypatch):
    from flaresolverr.backends.camoufox import CamoufoxBrowserContext

    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    with pytest.raises(RuntimeError, match="WebRTC UDP leak protection"):
        _apply_proxy_on_mock(CamoufoxBrowserContext, {"url": "http://proxy:8080"})


def test_camoufox_apply_proxy_optout_passes(monkeypatch):
    from flaresolverr.backends.camoufox import CamoufoxBrowserContext

    monkeypatch.setenv("STEALTH_WEBRTC_UDP_PROTECTION", "0")
    _apply_proxy_on_mock(CamoufoxBrowserContext, {"url": "socks5://proxy:1080"})


def test_camoufox_apply_proxy_none_not_gated(monkeypatch):
    from flaresolverr.backends.camoufox import CamoufoxBrowserContext

    monkeypatch.delenv("STEALTH_WEBRTC_UDP_PROTECTION", raising=False)
    _apply_proxy_on_mock(CamoufoxBrowserContext, None)
