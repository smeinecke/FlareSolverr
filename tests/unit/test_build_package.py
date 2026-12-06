"""Unit tests for release package browser snapshot resolution."""

import urllib.parse

import pytest

from flaresolverr import build_package as bp


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def test_resolve_stock_chromium_revision_dynamic(monkeypatch):
    monkeypatch.delenv("PACKAGE_CHROMIUM_REVISION", raising=False)
    monkeypatch.delenv("PACKAGE_STOCK_CHROMIUM_PINNED", raising=False)
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if urllib.parse.urlparse(url).hostname == "chromiumdash.appspot.com":
            return FakeResponse(
                [
                    {
                        "version": "159.0.8154.59",
                        "chromium_main_branch_position": 1739869,
                    }
                ]
            )
        return FakeResponse(
            {
                "items": [
                    {"name": "Win_x64/1739868/chrome-win.zip"},
                    {"name": "Win_x64/1739871/REVISIONS"},
                    {"name": "Win_x64/1739871/chrome-win.zip"},
                ]
            }
        )

    monkeypatch.setattr(bp.requests, "get", fake_get)

    assert bp.resolve_stock_chromium_revision("Win_x64", "chrome-win") == "1739871"
    assert calls[1][1]["params"]["startOffset"] == "Win_x64/1739869/"


def test_resolve_stock_chromium_revision_override(monkeypatch):
    monkeypatch.setenv("PACKAGE_CHROMIUM_REVISION", "1739871")
    monkeypatch.setattr(
        bp.requests,
        "get",
        lambda *args, **kwargs: pytest.fail("network must not be used for an explicit revision"),
    )

    assert bp.resolve_stock_chromium_revision("Win_x64", "chrome-win") == "1739871"


def test_resolve_stock_chromium_revision_pinned_fallback(monkeypatch):
    monkeypatch.delenv("PACKAGE_CHROMIUM_REVISION", raising=False)
    monkeypatch.setenv("PACKAGE_STOCK_CHROMIUM_PINNED", "1")
    monkeypatch.setattr(
        bp.requests,
        "get",
        lambda *args, **kwargs: pytest.fail("network must not be used for the pinned fallback"),
    )

    assert bp.resolve_stock_chromium_revision("Win_x64", "chrome-win") == "1681099"


def test_resolve_stock_chromium_revision_rejects_non_numeric_override(monkeypatch):
    monkeypatch.setenv("PACKAGE_CHROMIUM_REVISION", "latest")

    with pytest.raises(ValueError, match="must be numeric"):
        bp.resolve_stock_chromium_revision("Win_x64", "chrome-win")
