import os
import signal
import time
from datetime import datetime, timedelta

import pytest

from flaresolverr import sessions


class DummyDriver:
    def __init__(self) -> None:
        self.closed = 0
        self.quitted = 0
        self.current_url = "about:blank"
        self._proxy_ext_id = "abc123"

    def close(self) -> None:
        self.closed += 1

    def quit(self) -> None:
        self.quitted += 1

    def execute_script(self, script: str):
        # Simulate extension-page ACK polling
        if "chrome.runtime.sendMessage" in script:
            return None
        return {"success": True}

    def get(self, url: str) -> None:
        self.current_url = url


def test_session_lifetime_is_timedelta() -> None:
    created_at = datetime.now() - timedelta(seconds=2)
    session = sessions.Session("sid", DummyDriver(), created_at, stealth_mode="off")

    assert session.lifetime() >= timedelta(seconds=2)


def test_create_returns_new_then_existing_session(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    driver = DummyDriver()
    calls = {"count": 0}

    def fake_get_webdriver(proxy, stealth_mode=None, logging_prefs=None, for_session=False):
        calls["count"] += 1
        assert proxy == {"url": "http://proxy"}
        assert stealth_mode == "off"
        return driver

    monkeypatch.setattr(sessions.utils, "get_webdriver", fake_get_webdriver)
    monkeypatch.setattr(sessions.utils, "get_config_stealth_mode", lambda: "off")

    created, is_new = storage.create("abc", proxy={"url": "http://proxy"})
    reused, is_new_reused = storage.create("abc", proxy={"url": "http://proxy"})

    assert is_new is True
    assert is_new_reused is False
    assert created is reused
    assert calls["count"] == 1


def test_create_with_force_new_recreates_existing_session(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    first = DummyDriver()
    second = DummyDriver()
    drivers = iter([first, second])

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: next(drivers))
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

    old_session, _ = storage.create("recreate")
    new_session, is_new = storage.create("recreate", force_new=True)

    assert is_new is True
    assert new_session is not old_session
    assert first.quitted == 1
    assert second.quitted == 0


def test_destroy_returns_false_for_missing_session() -> None:
    storage = sessions.SessionsStorage()

    assert storage.destroy("missing") is False


def test_destroy_closes_driver_on_windows(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    driver = DummyDriver()

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: driver)
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "nt")

    storage.create("win")

    assert storage.destroy("win") is True
    assert driver.closed == 1
    assert driver.quitted == 1


def test_get_recreates_expired_session(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    first = DummyDriver()
    second = DummyDriver()
    drivers = iter([first, second])

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: next(drivers))
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

    initial_session, _ = storage.create("ttl")
    initial_session.created_at = datetime.now() - timedelta(minutes=20)

    refreshed, fresh = storage.get("ttl", ttl=timedelta(minutes=5))

    assert fresh is True
    assert refreshed is not initial_session
    assert first.quitted == 1


def test_get_returns_existing_when_not_expired(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    driver = DummyDriver()

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: driver)

    created, _ = storage.create("ok")
    created.created_at = datetime.now() - timedelta(seconds=10)

    session, fresh = storage.get("ok", ttl=timedelta(minutes=5))

    assert fresh is False
    assert session is created


def test_session_ids_lists_all_ids(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

    storage.create("one")
    storage.create("two")

    assert set(storage.session_ids()) == {"one", "two"}


def test_create_rejects_stealth_mismatch_for_existing_session(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "get_config_stealth_mode", lambda: "off")

    storage.create("s1", stealth_mode="off")

    try:
        storage.create("s1", stealth_mode="standard")
        assert False, "Expected ValueError for stealth mismatch"
    except ValueError as e:
        assert "already exists with stealthMode='off'" in str(e)


def test_create_rejects_user_agent_mismatch_for_existing_session(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "apply_user_agent_override", lambda _driver, _ua, _al=None: None)

    storage.create("ua-session", user_agent="UA-1")

    try:
        storage.create("ua-session", user_agent="UA-2")
        assert False, "Expected ValueError for userAgent mismatch"
    except ValueError as e:
        assert "already initialized with userAgent='UA-1'" in str(e)


def test_create_accepts_legacy_boolean_stealth_mode(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    seen = {}

    def fake_get_webdriver(_proxy, stealth_mode=None, logging_prefs=None, for_session=False):
        seen["mode"] = stealth_mode
        return DummyDriver()

    monkeypatch.setattr(sessions.utils, "get_webdriver", fake_get_webdriver)

    storage.create("legacy-true", stealth_mode=True)
    assert seen["mode"] == "standard"


def test_cleanup_removes_expired_by_max_runtime(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "get_config_session_idle_timeout", lambda: timedelta(minutes=60))
    monkeypatch.setattr(sessions.utils, "get_config_session_max_count", lambda: None)

    storage.create("expired", max_runtime=timedelta(minutes=5))
    session = storage.sessions["expired"]
    session.created_at = datetime.now() - timedelta(minutes=10)

    destroyed = storage.cleanup()
    assert "expired" in destroyed
    assert not storage.exists("expired")


def test_cleanup_removes_expired_by_idle_timeout(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "get_config_session_idle_timeout", lambda: timedelta(minutes=60))
    monkeypatch.setattr(sessions.utils, "get_config_session_max_count", lambda: None)

    storage.create("idle", idle_timeout=timedelta(seconds=1))
    session = storage.sessions["idle"]
    session.last_used_at = datetime.now() - timedelta(seconds=5)

    destroyed = storage.cleanup()
    assert "idle" in destroyed
    assert not storage.exists("idle")


def test_cleanup_noop_when_nothing_expired(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "get_config_session_idle_timeout", lambda: timedelta(minutes=60))
    monkeypatch.setattr(sessions.utils, "get_config_session_max_count", lambda: None)

    storage.create("fresh")
    destroyed = storage.cleanup()
    assert "fresh" not in destroyed
    assert storage.exists("fresh")


def test_cleanup_skips_locked_sessions(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "get_config_session_idle_timeout", lambda: timedelta(minutes=60))
    monkeypatch.setattr(sessions.utils, "get_config_session_max_count", lambda: None)

    storage.create("locked", idle_timeout=timedelta(seconds=1))
    session = storage.sessions["locked"]
    session.last_used_at = datetime.now() - timedelta(seconds=5)
    session.lock.acquire()

    destroyed = storage.cleanup()
    assert "locked" not in destroyed
    assert storage.exists("locked")
    session.lock.release()


def test_cleanup_does_not_destroy_for_max_count(monkeypatch) -> None:
    """cleanup() must only destroy expired sessions, not enforce max_count."""
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "get_config_session_idle_timeout", lambda: timedelta(minutes=60))
    monkeypatch.setattr(sessions.utils, "get_config_session_max_count", lambda: 2)

    storage.create("s1")
    storage.create("s2")
    # s3 would exceed max_count, but cleanup should not destroy anything
    storage.sessions["s1"].last_used_at = datetime.now() - timedelta(minutes=10)
    storage.sessions["s2"].last_used_at = datetime.now() - timedelta(minutes=5)

    destroyed = storage.cleanup()
    assert destroyed == []
    assert storage.exists("s1")
    assert storage.exists("s2")


def test_create_raises_when_max_count_exceeded(monkeypatch) -> None:
    """create() must raise SessionLimitExceededError when max_count is reached."""
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(sessions.utils, "get_config_session_max_count", lambda: 2)

    storage.create("s1")
    storage.create("s2")
    with pytest.raises(sessions.SessionLimitExceededError):
        storage.create("s3")


def test_process_alive_detects_existing_process() -> None:
    assert sessions._process_alive(os.getpid()) is True


def test_process_alive_detects_missing_process() -> None:
    assert sessions._process_alive(999999999) is False


def test_ensure_process_dead_waits_then_force_kills(monkeypatch) -> None:
    killed = {"sigkill": False}

    def fake_kill_process_tree(pid, sig):
        if sig == signal.SIGKILL:
            killed["sigkill"] = True

    monkeypatch.setattr(sessions, "_process_alive", lambda pid: not killed["sigkill"])
    monkeypatch.setattr(sessions, "_kill_process_tree", fake_kill_process_tree)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    sessions._ensure_process_dead(12345, grace_seconds=0.5)
    assert killed["sigkill"] is True


def test_kill_process_tree_uses_killpg_for_session_leader(monkeypatch) -> None:
    """When PGID == PID (session leader), kill the entire process group."""
    killed = {"pgid": None, "sig": None}

    def fake_getpgid(pid):
        return pid  # session leader: PGID == PID

    def fake_killpg(pgid, sig):
        killed["pgid"] = pgid
        killed["sig"] = sig

    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(os, "getpgid", fake_getpgid)
    monkeypatch.setattr(os, "killpg", fake_killpg)
    monkeypatch.setattr(os, "kill", lambda pid, sig: pytest.fail("should use killpg, not kill"))

    sessions._kill_process_tree(999, signal.SIGTERM)
    assert killed["pgid"] == 999
    assert killed["sig"] == signal.SIGTERM


def test_kill_process_tree_uses_kill_for_non_leader(monkeypatch) -> None:
    """When PGID != PID (not a session leader), kill only the single process."""
    killed = {"pid": None, "sig": None}

    def fake_getpgid(pid):
        return 1  # not a session leader

    def fake_kill(pid, sig):
        killed["pid"] = pid
        killed["sig"] = sig

    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(os, "getpgid", fake_getpgid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: pytest.fail("should use kill, not killpg"))
    monkeypatch.setattr(os, "kill", fake_kill)

    sessions._kill_process_tree(999, signal.SIGKILL)
    assert killed["pid"] == 999
    assert killed["sig"] == signal.SIGKILL


def test_kill_process_tree_falls_back_to_killpg_on_error(monkeypatch) -> None:
    """If os.getpgid fails (process gone), fall back to killpg with pid as pgid."""
    killed = {"pgid": None, "sig": None}

    def fake_getpgid(pid):
        raise ProcessLookupError("no such process")

    def fake_killpg(pgid, sig):
        killed["pgid"] = pgid
        killed["sig"] = sig

    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
    monkeypatch.setattr(os, "getpgid", fake_getpgid)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    sessions._kill_process_tree(999, signal.SIGKILL)
    assert killed["pgid"] == 999
    assert killed["sig"] == signal.SIGKILL


def test_destroy_verifies_browser_pid_dead(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    driver = DummyDriver()
    driver.browser_pid = 12345
    verified = {"called": False}

    def fake_ensure_dead(pid):
        verified["called"] = True
        assert pid == 12345

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: driver)
    monkeypatch.setattr(sessions, "_ensure_process_dead", fake_ensure_dead)
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

    storage.create("verify-pid")
    storage.destroy("verify-pid")
    assert verified["called"] is True


def test_create_stores_proxy_on_session(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

    session, _ = storage.create("s1", proxy={"url": "http://proxy:8080"})
    assert session.proxy == {"url": "http://proxy:8080"}


def test_reuse_updates_proxy_when_changed(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    applied: list[dict | None] = []

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "apply_proxy_to_session", lambda driver, proxy: applied.append(proxy))

    storage.create("s1", proxy={"url": "http://proxy1:8080"})
    storage.create("s1", proxy={"url": "http://proxy2:8080"})

    assert len(applied) == 1
    assert applied[0] == {"url": "http://proxy2:8080"}


def test_reuse_clears_proxy_with_empty(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    applied: list[dict | None] = []

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "apply_proxy_to_session", lambda driver, proxy: applied.append(proxy))

    storage.create("s1", proxy={"url": "http://proxy:8080"})
    storage.create("s1", proxy={"url": ""})

    assert len(applied) == 1
    assert applied[0] == {"url": ""}


def test_reuse_keeps_proxy_when_omitted(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    applied: list[dict | None] = []

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "apply_proxy_to_session", lambda driver, proxy: applied.append(proxy))

    storage.create("s1", proxy={"url": "http://proxy:8080"})
    storage.create("s1")  # no proxy argument

    assert len(applied) == 0


def test_reuse_skips_proxy_update_when_same(monkeypatch) -> None:
    storage = sessions.SessionsStorage()
    applied: list[dict | None] = []

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "apply_proxy_to_session", lambda driver, proxy: applied.append(proxy))

    storage.create("s1", proxy={"url": "http://proxy:8080"})
    storage.create("s1", proxy={"url": "http://proxy:8080"})

    assert len(applied) == 0


def test_reuse_updates_proxy_when_auth_changes(monkeypatch) -> None:
    """Regression: same URL but different credentials must trigger an update."""
    storage = sessions.SessionsStorage()
    applied: list[dict | None] = []

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
    monkeypatch.setattr(sessions.utils, "apply_proxy_to_session", lambda driver, proxy: applied.append(proxy))

    storage.create("s1", proxy={"url": "http://proxy:8080", "username": "user1", "password": "pass1"})
    storage.create("s1", proxy={"url": "http://proxy:8080", "username": "user2", "password": "pass2"})

    assert len(applied) == 1
    assert applied[0]["username"] == "user2"


def test_reuse_raises_on_invalid_proxy(monkeypatch) -> None:
    """Invalid proxy on a reused session must raise RuntimeError (not silently keep old proxy)."""
    storage = sessions.SessionsStorage()

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

    storage.create("s1", proxy={"url": "http://proxy:8080"})
    with pytest.raises(RuntimeError, match="schema required"):
        storage.create("s1", proxy={"url": "proxy:8080"})


def test_destroy_retries_deferred_download_capture_dir(monkeypatch, tmp_path) -> None:
    storage = sessions.SessionsStorage()
    driver = DummyDriver()
    deferred = tmp_path / "flaresolverr-download-deferred"
    deferred.mkdir()
    (deferred / "file.bin").write_bytes(b"x")
    driver._flaresolverr_download_deferred_dirs = [str(deferred)]

    monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: driver)
    monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

    storage.create("download-cleanup")
    assert storage.destroy("download-cleanup") is True
    assert not deferred.exists()
    assert driver._flaresolverr_download_deferred_dirs == []
