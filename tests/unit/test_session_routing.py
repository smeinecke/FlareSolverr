import pytest

from flaresolverr import session_routing

VALID = "fs1.v1." + "0" * 32


def test_new_session_id_uses_configured_owner(monkeypatch):
    monkeypatch.setenv("FLARESOLVERR_INSTANCE_ID", "fs1")
    session_routing.get_instance_id.cache_clear()
    value = session_routing.new_session_id()
    assert session_routing.is_canonical_session_id(value)
    assert value.startswith("fs1.v1.")
    assert len(value) == 39


def test_new_session_id_defaults_to_local(monkeypatch):
    monkeypatch.delenv("FLARESOLVERR_INSTANCE_ID", raising=False)
    session_routing.get_instance_id.cache_clear()
    assert session_routing.new_session_id().startswith("local.v1.")


@pytest.mark.parametrize(
    "value",
    [
        VALID,
        "a.v1." + "0123456789abcdef" * 2,
        "a-b-c-9.v1." + "f" * 32,
    ],
)
def test_valid_canonical_ids(value):
    assert session_routing.parse_session_id(value)[0] == value.split(".", 1)[0]


@pytest.mark.parametrize(
    "value",
    [
        "",
        "legacy",
        "fs1.v1." + "0" * 31,
        "fs1.v1." + "0" * 33,
        "FS1.v1." + "0" * 32,
        "fs1.v2." + "0" * 32,
        "fs_1.v1." + "0" * 32,
        "fs1..v1." + "0" * 32,
        None,
        123,
    ],
)
def test_invalid_ids_rejected(value):
    with pytest.raises(session_routing.InvalidSessionIdError):
        session_routing.parse_session_id(value)  # type: ignore[arg-type]


def test_owner_mismatch_rejected():
    with pytest.raises(session_routing.SessionOwnerMismatchError, match="fs2"):
        session_routing.validate_session_id(VALID, expected_owner="fs2")


def test_owner_match_accepted():
    assert session_routing.validate_session_id(VALID, expected_owner="fs1") == "fs1"


@pytest.mark.parametrize("owner", ["", "FS1", "fs_1", "-fs1", "a" * 25, "fs..1"])
def test_invalid_instance_owner_fails_fast(monkeypatch, owner):
    monkeypatch.setenv("FLARESOLVERR_INSTANCE_ID", owner)
    session_routing.get_instance_id.cache_clear()
    with pytest.raises(ValueError, match="FLARESOLVERR_INSTANCE_ID"):
        session_routing.get_instance_id()


def test_require_session_header_flag(monkeypatch):
    monkeypatch.setenv("FLARESOLVERR_REQUIRE_SESSION_HEADER", "true")
    assert session_routing.require_session_header_enabled() is True
    monkeypatch.setenv("FLARESOLVERR_REQUIRE_SESSION_HEADER", "false")
    assert session_routing.require_session_header_enabled() is False
