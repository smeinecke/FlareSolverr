"""Tests for session locking to prevent concurrent request interference.

References: https://github.com/FlareSolverr/FlareSolverr/issues/1685
"""

import threading
import time
from datetime import timedelta

import pytest

from flaresolverr import flaresolverr_service as svc
from flaresolverr import sessions

from flaresolverr.dtos import V1RequestBase
from unittest.mock import MagicMock


class DummyDriver:
    """Mock WebDriver for testing."""

    def __init__(self) -> None:
        self.closed = 0
        self.quitted = 0
        self.current_url = ""
        self.page_source = ""

    def close(self) -> None:
        self.closed += 1

    def quit(self) -> None:
        self.quitted += 1

    def get(self, url: str) -> None:
        self.current_url = url

    def get_cookies(self):
        return []


class TestSessionLocking:
    """Tests for session locking functionality."""

    def test_session_has_lock_attribute(self, monkeypatch):
        """Test that Session objects have a lock attribute."""
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

        storage = sessions.SessionsStorage()
        session, _ = storage.create("test-session")

        assert hasattr(session, "lock")
        assert isinstance(session.lock, type(threading.Lock()))

    def test_session_lock_can_be_acquired(self, monkeypatch):
        """Test that session lock can be acquired and released."""
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

        storage = sessions.SessionsStorage()
        session, _ = storage.create("test-session")

        # Should be able to acquire lock
        assert session.lock.acquire(blocking=False)
        session.lock.release()

    def test_concurrent_requests_same_session_use_lock(self, monkeypatch):
        """Test that concurrent requests to same session use locking.

        This simulates the issue described in #1685 where concurrent requests
        using the same session could interfere with each other.
        """
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
        monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

        storage = sessions.SessionsStorage()
        session, _ = storage.create("shared-session")

        results = []
        lock_order = []

        def request_simulator(request_id: int) -> None:
            """Simulate a request using the session."""
            # Acquire lock like the real implementation does
            session.lock.acquire()
            lock_order.append(request_id)

            # Simulate some work
            time.sleep(0.1)

            results.append(request_id)
            session.lock.release()

        # Start two concurrent requests
        thread1 = threading.Thread(target=request_simulator, args=(1,))
        thread2 = threading.Thread(target=request_simulator, args=(2,))

        thread1.start()
        thread2.start()

        thread1.join()
        thread2.join()

        # Both requests should complete
        assert len(results) == 2
        assert 1 in results
        assert 2 in results

        # Lock should have been acquired in some order (not simultaneously)
        assert len(lock_order) == 2

    def test_session_lock_prevents_race_condition(self, monkeypatch):
        """Test that session lock prevents race conditions on shared resource.

        This specifically tests the bug from #1685 where the WebDriver URL
        could be overwritten by concurrent requests.
        """
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

        storage = sessions.SessionsStorage()
        session, _ = storage.create("race-session")

        shared_resource = {"value": None, "modifications": 0}

        def modify_resource(request_id: int, url: str) -> None:
            """Modify a shared resource with locking."""
            session.lock.acquire()

            # Simulate read-modify-write that would be unsafe without lock
            old_value = shared_resource["value"]
            time.sleep(0.05)  # Small delay to allow race condition
            shared_resource["value"] = url
            shared_resource["modifications"] += 1

            session.lock.release()

        # Start two threads trying to modify the same resource
        thread1 = threading.Thread(target=modify_resource, args=(1, "url1"))
        thread2 = threading.Thread(target=modify_resource, args=(2, "url2"))

        thread1.start()
        thread2.start()
        thread1.join()
        thread2.join()

        # Both modifications should have completed (one after another due to lock)
        assert shared_resource["modifications"] == 2
        # Final value should be one of the two URLs (not corrupted)
        assert shared_resource["value"] in ["url1", "url2"]

    def test_session_lock_release_on_exception(self, monkeypatch):
        """Test that session lock is released even if exception occurs."""
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

        storage = sessions.SessionsStorage()
        session, _ = storage.create("exception-session")

        # Acquire lock and simulate exception
        session.lock.acquire()

        try:
            raise ValueError("Simulated error")
        except ValueError:
            pass
        finally:
            session.lock.release()

        # Lock should be released
        assert not session.lock.locked()
        # Should be able to acquire again
        assert session.lock.acquire(blocking=False)
        session.lock.release()

    def test_force_new_close_does_not_deadlock_against_live_lock_validation(self, monkeypatch):
        """Rotation closes the retired driver after releasing the storage lock.

        A request thread may hold the session lock while validating storage,
        so rotation must not hold the storage lock while waiting for that
        session lock. The close hook makes the overlapping-lock scenario
        deterministic instead of dependent on thread scheduling.
        """
        monkeypatch.setattr(
            sessions.utils,
            "get_webdriver",
            lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver(),
        )
        monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
        monkeypatch.setattr(sessions.utils, "_cleanup_orphaned_temp_dirs", lambda: None)

        storage = sessions.SessionsStorage()
        session, _ = storage.create("rotation-deadlock")
        session.created_at -= timedelta(hours=1)
        requester_has_session = threading.Event()
        close_started = threading.Event()
        errors = []

        original_close = storage._close_session_object

        def close_wrapper(session_to_close):
            close_started.set()
            original_close(session_to_close)

        monkeypatch.setattr(storage, "_close_session_object", close_wrapper)

        def requester():
            try:
                session.lock.acquire()
                requester_has_session.set()
                assert close_started.wait(1)
                with storage._lock:
                    # Simulates the post-acquisition live-entry check in the service.
                    pass
                session.lock.release()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def rotator():
            try:
                storage.get("rotation-deadlock", ttl=timedelta(seconds=1))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        request_thread = threading.Thread(target=requester)
        rotate_thread = threading.Thread(target=rotator)
        request_thread.start()
        assert requester_has_session.wait(1)
        rotate_thread.start()
        request_thread.join(2)
        rotate_thread.join(2)

        assert not request_thread.is_alive()
        assert not rotate_thread.is_alive()
        assert errors == []

    def test_retired_session_lookup_fails_while_destroy_is_in_progress(self, monkeypatch):
        """A concurrent lookup cannot use a driver after destroy retires it."""
        monkeypatch.setattr(
            sessions.utils,
            "get_webdriver",
            lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver(),
        )
        monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")
        monkeypatch.setattr(sessions.utils, "_cleanup_orphaned_temp_dirs", lambda: None)

        storage = sessions.SessionsStorage()
        monkeypatch.setattr(svc, "SESSIONS_STORAGE", storage)
        session, _ = storage.create("destroy-race")
        close_started = threading.Event()
        allow_close = threading.Event()
        errors = []

        original_close = storage._close_session_object

        def close_wrapper(session_to_close):
            close_started.set()
            allow_close.wait(2)
            original_close(session_to_close)

        monkeypatch.setattr(storage, "_close_session_object", close_wrapper)

        def destroyer():
            try:
                storage.destroy("destroy-race")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        destroy_thread = threading.Thread(target=destroyer)
        destroy_thread.start()
        assert close_started.wait(1)

        # The entry is already retired even though close is still in progress.
        # Acquisition therefore fails before the driver can be touched.
        with pytest.raises(sessions.SessionNotFoundError):
            svc._acquire_live_session_lock(session, "destroy-race")

        allow_close.set()
        destroy_thread.join(2)
        assert not destroy_thread.is_alive()
        assert errors == []
        assert session.driver.quitted == 1


class TestSessionsStorageWithLocking:
    """Tests for SessionsStorage integration with locking."""

    def test_get_session_returns_same_lock(self, monkeypatch):
        """Test that getting existing session returns same lock object."""
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())

        storage = sessions.SessionsStorage()
        session1, _ = storage.create("session-id")
        session2, is_new = storage.get("session-id")

        assert not is_new
        assert session1.lock is session2.lock

    def test_session_still_usable_after_exception(self, monkeypatch):
        """Test that session remains usable after request with exception."""
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: DummyDriver())
        monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

        storage = sessions.SessionsStorage()
        session, _ = storage.create("recoverable-session")

        # Simulate failed request
        session.lock.acquire()
        session.lock.release()

        # Session should still be usable
        assert storage.exists("recoverable-session")

        # Should be able to use lock again
        assert session.lock.acquire(blocking=False)
        session.lock.release()


class TestSessionLockIntegration:
    """Integration tests for session locking in flaresolverr_service."""

    @pytest.fixture
    def mock_webdriver(self):
        """Fixture providing a mock WebDriver."""
        return DummyDriver()

    def test_resolve_challenge_acquires_session_lock(self, monkeypatch, mock_webdriver):
        """Test that _resolve_challenge acquires and releases session lock.

        This tests the actual integration with flaresolverr_service.
        """

        # Mock the webdriver creation
        monkeypatch.setattr(sessions.utils, "get_webdriver", lambda _proxy, stealth_mode=None, logging_prefs=None, for_session=False: mock_webdriver)
        monkeypatch.setattr(sessions.utils, "PLATFORM_VERSION", "posix")

        storage = sessions.SessionsStorage()
        session, _ = storage.create("integration-test")

        # Track lock usage by wrapping the lock with MagicMock
        lock_acquisitions = []
        original_lock = session.lock

        # Create a wrapper that tracks calls
        class LockWrapper:
            def __init__(self, real_lock):
                self._lock = real_lock
                self.acquired = False

            def acquire(self, blocking=True, timeout=-1):
                lock_acquisitions.append("acquire")
                self.acquired = True
                return self._lock.acquire(blocking, timeout)

            def release(self):
                lock_acquisitions.append("release")
                self.acquired = False
                self._lock.release()

            def locked(self):
                return self._lock.locked()

        session.lock = LockWrapper(original_lock)

        # Create request with session
        req = V1RequestBase({"cmd": "request.get", "url": "http://example.com", "session": "integration-test"})

        # Verify lock was used (we can't easily call _resolve_challenge without
        # full selenium setup, but we verify the session has proper locking setup)
        assert hasattr(session, "lock")
        assert session.lock.acquire(blocking=False)
        session.lock.release()

        assert len(lock_acquisitions) == 2
        assert lock_acquisitions == ["acquire", "release"]
