"""Strict canonical session lifecycle tests."""

from unittest.mock import MagicMock

import pytest

from flaresolverr import flaresolverr_service as svc
from flaresolverr import session_routing, sessions
from flaresolverr.dtos import V1RequestBase

CID = "local.v1." + "0" * 32
FOREIGN = "fs2.v1." + "0" * 32


@pytest.fixture(autouse=True)
def strict_storage(monkeypatch):
    session_routing.get_instance_id.cache_clear()
    fresh = sessions.SessionsStorage()
    monkeypatch.setattr(svc, "SESSIONS_STORAGE", fresh)
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda *a, **k: MagicMock())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "_cleanup_orphaned_temp_dirs", lambda: None)
    return fresh


def _call(payload):
    return svc.controller_v1_endpoint(V1RequestBase(payload))


def test_create_without_id_generates_canonical_and_metadata():
    res = _call({"cmd": "sessions.create"})
    assert res.status == "ok"
    assert res.sessionCreated is True
    assert session_routing.is_canonical_session_id(res.session)
    assert res.session.startswith("local.v1.")


def test_explicit_canonical_create_is_idempotent():
    first = _call({"cmd": "sessions.create", "session": CID})
    second = _call({"cmd": "sessions.create", "session": CID})
    assert first.sessionCreated is True
    assert second.sessionCreated is False
    assert second.session == CID


def test_legacy_id_rejected_as_400():
    res = _call({"cmd": "sessions.create", "session": "legacy-custom"})
    assert res.__error_400__ is True
    assert "canonical" in res.message


def test_foreign_owner_rejected_as_400():
    res = _call({"cmd": "request.get", "url": "https://example.com", "session": FOREIGN})
    assert res.__error_400__ is True
    assert "owner" in res.message


def test_missing_session_is_404_and_does_not_create(strict_storage):
    res = _call({"cmd": "request.get", "url": "https://example.com", "session": CID})
    assert res.__error_404__ is True
    assert "doesn't exist" in res.message
    assert strict_storage.session_ids() == []


def test_destroy_missing_session_is_404():
    res = _call({"cmd": "sessions.destroy", "session": CID})
    assert res.__error_404__ is True


def test_missing_required_session_argument_is_400():
    res = _call({"cmd": "sessions.get"})
    assert res.__error_400__ is True
    assert "mandatory" in res.message


def test_storage_strict_lookup_does_not_create(strict_storage):
    with pytest.raises(sessions.SessionNotFoundError):
        strict_storage.get("unit-test-id", create_if_missing=False)
    assert strict_storage.session_ids() == []
