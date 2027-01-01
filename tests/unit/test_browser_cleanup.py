"""Browser cleanup when driver startup fails (issue #252).

The leak: uc.Chrome starts the browser process before the ChromeDriver
service/session is established. Anything failing in between used to leave the
browser (and its whole process group) running with its temp profile behind.
"""

import os
import signal
import stat
import subprocess
import sys
import time
from unittest import mock

import pytest
from selenium.common.exceptions import SessionNotCreatedException, WebDriverException
from selenium.webdriver.common.service import Service
from selenium.webdriver.remote.webdriver import WebDriver as RemoteWebDriver

from flaresolverr import undetected_chromedriver as uc
from flaresolverr import utils
from flaresolverr.undetected_chromedriver import dprocess

# Stand-in for a stalled Chrome: it writes into its profile and forks a child
# (like a renderer) that always ignores SIGTERM. The parent ignores SIGTERM too
# when FS_IGNORE_TERM=1. Both pids plus the profile path are written to a file
# atomically so the test can check that nothing is left behind.
FAKE_BROWSER = """#!{python}
import os, signal, sys, time
if os.environ.get('FS_IGNORE_TERM') == '1':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
profile = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--user-data-dir=')][0]
child = os.fork()
if child == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(1)
os.makedirs(profile, exist_ok=True)
with open(os.path.join(profile, 'Local State'), 'w') as f:
    f.write('{{}}')
tmp = {pid_file!r} + '.tmp'
with open(tmp, 'w') as f:
    f.write('%d %d %s' % (os.getpid(), child, profile))
os.rename(tmp, {pid_file!r})
while True:
    time.sleep(1)
"""


def _is_alive(pid: int) -> bool:
    # a zombie is already dead, it is just waiting for its parent
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _partial_chrome(**attrs):
    """A bare uc.Chrome instance, as it looks mid-__init__ after a failure."""
    driver = object.__new__(uc.Chrome)
    driver.debug = False
    driver.browser_pid = attrs.pop("browser_pid", None)
    driver.user_data_dir = attrs.pop("user_data_dir", "/nonexistent-profile")
    driver.keep_user_data_dir = attrs.pop("keep_user_data_dir", False)
    driver.reactor = attrs.pop("reactor", None)
    driver.patcher = attrs.pop("patcher", mock.MagicMock())
    driver.service = attrs.pop("service", mock.MagicMock())
    return driver


class FakeBrowser:
    """Manages a fake 'chrome' executable and the state file it publishes to."""

    def __init__(self, work_dir: str):
        self.work_dir = work_dir
        self.pid_file = os.path.join(work_dir, "pids")
        self.executable = os.path.join(work_dir, "chrome")
        with open(self.executable, "w") as f:
            f.write(FAKE_BROWSER.format(python=sys.executable, pid_file=self.pid_file))
        os.chmod(self.executable, stat.S_IRWXU)
        self.leaked: list[int] = []

    def wait_launched(self, timeout: float = 10) -> tuple[int, int, str]:
        deadline = time.time() + timeout
        while not os.path.exists(self.pid_file):
            if time.time() > deadline:
                raise AssertionError("the fake browser was never started")
            time.sleep(0.05)
        with open(self.pid_file) as f:
            browser_pid, child_pid, profile = f.read().split(" ", 2)
        browser_pid, child_pid, profile = int(browser_pid), int(child_pid), profile.strip()
        self.leaked = [browser_pid, child_pid]
        return browser_pid, child_pid, profile

    def kill_leftovers(self):
        for pid in self.leaked:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self.leaked = []

    def assert_nothing_left(self, profile_should_exist: bool = False):
        browser_pid, child_pid, profile = self.wait_launched()
        deadline = time.time() + 15
        while (_is_alive(browser_pid) or _is_alive(child_pid)) and time.time() < deadline:
            time.sleep(0.1)
        assert not _is_alive(browser_pid), "the browser process was left running"
        assert not _is_alive(child_pid), "a child process of the browser was left running"
        assert os.path.exists(profile) == profile_should_exist
        self.leaked = []


@pytest.fixture
def fake_browser(tmp_path):
    fake = FakeBrowser(str(tmp_path))
    yield fake
    fake.kill_leftovers()


@pytest.fixture
def stub_patcher(monkeypatch, fake_browser):
    """Never download or patch a real chromedriver."""
    patcher = mock.MagicMock(version_main=None, executable_path=fake_browser.executable)
    monkeypatch.setattr(uc, "Patcher", lambda *a, **kw: patcher)
    return patcher


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux process groups and /proc")
class TestBrowserCleanupOnStartupFailure:
    def _start_chrome(self, fake_browser, **kwargs):
        options = uc.ChromeOptions()
        uc.Chrome(
            options=options,
            browser_executable_path=fake_browser.executable,
            driver_executable_path=fake_browser.executable,
            **kwargs,
        )

    @pytest.mark.parametrize("use_subprocess", [False, True])
    @pytest.mark.parametrize("ignore_term", [False, True])
    def test_service_not_started(self, monkeypatch, fake_browser, stub_patcher, use_subprocess, ignore_term):
        # "Can not connect to the Service /app/chromedriver" raised before the
        # session exists: nothing in Selenium touches the browser.
        def start_service(*args, **kwargs):
            # let the browser come up before failing, like chromedriver does
            fake_browser.wait_launched()
            raise WebDriverException("Can not connect to the Service /app/chromedriver")

        monkeypatch.setattr(Service, "start", start_service)
        browser_env = dict(os.environ)
        if ignore_term:
            browser_env["FS_IGNORE_TERM"] = "1"
        with pytest.raises(WebDriverException, match="Can not connect"):
            self._start_chrome(fake_browser, use_subprocess=use_subprocess, browser_env=browser_env)
        fake_browser.assert_nothing_left()

    @pytest.mark.parametrize("use_subprocess", [False, True])
    def test_session_not_created(self, monkeypatch, fake_browser, stub_patcher, use_subprocess):
        # "session not created: cannot connect to chrome" raised by the driver
        # answering NEW_SESSION. The browser stays up until cleanup kills it.
        def new_session(*args, **kwargs):
            fake_browser.wait_launched()
            raise SessionNotCreatedException("session not created: cannot connect to chrome at 127.0.0.1:1")

        monkeypatch.setattr(Service, "start", lambda *a, **kw: None)
        monkeypatch.setattr(RemoteWebDriver, "start_session", new_session)
        with pytest.raises(SessionNotCreatedException):
            self._start_chrome(fake_browser, use_subprocess=use_subprocess)
        fake_browser.assert_nothing_left()

    def test_late_init_failure(self, monkeypatch, fake_browser, stub_patcher):
        # A failure in headless setup (last step of __init__) must clean up too.
        monkeypatch.setattr(Service, "start", lambda *a, **kw: None)
        monkeypatch.setattr(RemoteWebDriver, "start_session", lambda *a, **kw: None)

        def boom(_self):
            fake_browser.wait_launched()
            raise RuntimeError("headless setup exploded")

        monkeypatch.setattr(uc.Chrome, "_configure_headless", boom)
        with pytest.raises(RuntimeError, match="headless setup exploded"):
            self._start_chrome(fake_browser, headless=True)
        fake_browser.assert_nothing_left()

    def test_supplied_profile_is_preserved(self, monkeypatch, fake_browser, stub_patcher, tmp_path):
        # An explicit user_data_dir belongs to the caller: failed startup must
        # not delete it.
        profile_dir = str(tmp_path / "caller-profile")
        os.makedirs(profile_dir)
        monkeypatch.setattr(Service, "start", lambda *a, **kw: None)

        def new_session(*args, **kwargs):
            fake_browser.wait_launched()
            raise SessionNotCreatedException("session not created")

        monkeypatch.setattr(RemoteWebDriver, "start_session", new_session)
        with pytest.raises(SessionNotCreatedException):
            self._start_chrome(fake_browser, user_data_dir=profile_dir)
        fake_browser.assert_nothing_left(profile_should_exist=True)
        assert os.path.exists(os.path.join(profile_dir, "Local State"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires Linux process groups and /proc")
class TestTerminateBrowserRealProcesses:
    def test_kills_detached_session_leader_and_deregisters(self):
        proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        dprocess.REGISTERED.append(proc.pid)
        driver = _partial_chrome(browser_pid=proc.pid)
        try:
            driver._terminate_browser()
            deadline = time.time() + 5
            while _is_alive(proc.pid) and time.time() < deadline:
                time.sleep(0.05)
            assert not _is_alive(proc.pid)
            assert proc.pid not in dprocess.REGISTERED
            assert driver.browser_pid is None
        finally:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()

    def test_never_signals_our_own_group(self, monkeypatch):
        # A browser that somehow ended up in the server's process group must
        # only ever get a plain signal, never killpg.
        proc = subprocess.Popen(["sleep", "60"])
        signals = []
        real_kill, real_killpg = os.kill, os.killpg

        def record_kill(pid, sig):
            signals.append(("kill", pid, sig))
            return real_kill(pid, sig)

        def record_killpg(pgid, sig):
            signals.append(("killpg", pgid, sig))
            return real_killpg(pgid, sig)

        monkeypatch.setattr(os, "kill", record_kill)
        monkeypatch.setattr(os, "killpg", record_killpg)
        try:
            _partial_chrome(browser_pid=proc.pid)._terminate_browser(term_timeout=1, kill_timeout=1)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()
        assert signals and all(kind == "kill" for kind, _, _ in signals)

    def test_zombie_leader_counts_as_dead(self):
        # A zombie is dead for cleanup purposes: the child here exits
        # immediately and stays a zombie until we reap it.
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        try:
            time.sleep(0.3)  # let the child exit and become a zombie
            assert not uc._is_process_alive(pid)
        finally:
            os.waitpid(pid, 0)


class TestTerminateBrowserMocked:
    def test_second_quit_is_a_no_op(self, monkeypatch):
        driver = _partial_chrome(browser_pid=43210)
        signals = []
        monkeypatch.setattr(os, "getpgid", lambda pid: 43210 if pid == 43210 else os.getpgrp())
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
        monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append((pid, sig)))
        monkeypatch.setattr(uc, "_is_process_alive", lambda pid: False)
        driver.quit()
        driver.quit()
        # the first quit signalled TERM then KILL to stragglers; the second
        # found browser_pid already cleared and did nothing
        assert signals == [(43210, signal.SIGTERM), (43210, signal.SIGKILL)]

    def test_non_posix_plain_sigterm(self, monkeypatch):
        driver = _partial_chrome(browser_pid=1234)
        signals = []
        monkeypatch.setattr(uc, "IS_POSIX", False)
        monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(sig))
        driver._terminate_browser()
        assert signals == [signal.SIGTERM]
        assert driver.browser_pid is None

    def test_missing_procfs_falls_back_to_signal_zero(self, monkeypatch):
        real_isdir = os.path.isdir
        monkeypatch.setattr(os.path, "isdir", lambda p: False if p == "/proc" else real_isdir(p))
        assert uc._is_process_alive(os.getpid()) is True
        assert uc._is_process_alive(2**22) is False

    def test_permission_denied_counts_as_alive(self, monkeypatch):
        monkeypatch.setattr(uc.sys, "platform", "darwin")
        monkeypatch.setattr(os, "kill", lambda pid, sig: (_ for _ in ()).throw(PermissionError()))
        assert uc._is_process_alive(1234) is True

    def test_partial_instance_quit_is_safe(self):
        # Startup may fail before service/reactor exist.
        driver = object.__new__(uc.Chrome)
        driver.debug = False
        driver.browser_pid = None
        driver.quit()
        assert driver.patcher is None

    def test_service_wait_timeout_does_not_skip_browser_cleanup(self, monkeypatch, tmp_path):
        profile = str(tmp_path / "prof")
        os.makedirs(profile)
        service = mock.MagicMock()
        service.process.wait.side_effect = subprocess.TimeoutExpired("cmd", 5)
        driver = _partial_chrome(browser_pid=None, user_data_dir=profile)
        driver.service = service
        terminated = []
        monkeypatch.setattr(driver, "_terminate_browser", lambda: terminated.append(True))
        driver.quit()
        assert terminated == [True]
        assert not os.path.exists(profile)

    def test_terminate_removes_registered_pid(self):
        driver = _partial_chrome(browser_pid=2**22)
        dprocess.REGISTERED.append(2**22)
        try:
            # dead pid: getpgid fails, but the registration must be gone
            driver._terminate_browser()
        finally:
            if 2**22 in dprocess.REGISTERED:
                dprocess.REGISTERED.remove(2**22)
        assert 2**22 not in dprocess.REGISTERED


class TestGetWebdriverSetupFailure:
    def _stock_mocks(self, monkeypatch, driver):
        options = mock.MagicMock()
        options.arguments = []
        options.binary_location = ""
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
        monkeypatch.setattr(utils, "_build_chrome_options", lambda *a, **kw: options)
        monkeypatch.setattr(utils, "_configure_headless", lambda *_args, **_kwargs: False)
        monkeypatch.setattr(utils, "_resolve_driver_paths", lambda: ("/fake/chromedriver", 148))
        monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
        monkeypatch.setattr(utils, "_build_chrome_env", lambda: {})
        monkeypatch.setattr(utils, "_maybe_normalize_user_agent", lambda *a: None)
        monkeypatch.setattr(utils.uc, "Chrome", lambda **kw: driver)

    def test_setup_failure_quits_driver(self, monkeypatch):
        driver = mock.MagicMock()
        quit_mock = driver.quit
        self._stock_mocks(monkeypatch, driver)

        def boom(*a):
            raise OSError("proxy extension write failed")

        monkeypatch.setattr(utils, "_maybe_apply_stealth", boom)
        with pytest.raises(OSError, match="proxy extension write failed"):
            utils.get_webdriver()
        quit_mock.assert_called_once()

    def test_setup_failure_removes_extension_dir(self, monkeypatch, tmp_path):
        ext_dir = tmp_path / "ext"
        ext_dir.mkdir()
        driver = mock.MagicMock()
        self._stock_mocks(monkeypatch, driver)
        monkeypatch.setattr(utils, "_build_stealth_extension_dir", lambda: (str(ext_dir), "extid"))

        def boom(*a):
            raise RuntimeError("stealth exploded")

        monkeypatch.setattr(utils, "_maybe_apply_stealth", boom)
        with pytest.raises(RuntimeError, match="stealth exploded"):
            utils.get_webdriver(for_session=True)
        assert not ext_dir.exists()

    def test_normal_startup_does_not_quit(self, monkeypatch):
        driver = mock.MagicMock()
        quit_mock = driver.quit
        self._stock_mocks(monkeypatch, driver)
        monkeypatch.setattr(utils, "_maybe_apply_stealth", lambda *a: None)
        monkeypatch.setattr(utils, "_save_patched_driver", lambda *a: None)
        assert utils.get_webdriver() is driver
        quit_mock.assert_not_called()

    def test_custom_chromium_setup_failure_kills_browser(self, monkeypatch):
        options = mock.MagicMock()
        options.arguments = []
        options.binary_location = ""
        driver = mock.MagicMock()
        quit_mock = driver.quit
        killed_groups = []

        class FakeProcess:
            pid = 43210

            def poll(self):
                return None

        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_build_chrome_options", lambda *a, **kw: options)
        monkeypatch.setattr(utils, "_configure_headless", lambda *_args, **_kwargs: False)
        monkeypatch.setattr(utils, "_resolve_driver_paths", lambda: ("/fake/chromedriver", 148))
        monkeypatch.setattr(utils, "get_chrome_exe_path", lambda: "/fake/chrome")
        monkeypatch.setattr(utils, "_find_free_port", lambda: 9999)
        monkeypatch.setattr(utils, "_wait_for_debug_port", lambda *a: None)
        monkeypatch.setattr(utils, "_build_chrome_env", lambda: {})
        monkeypatch.setattr(utils.subprocess, "Popen", lambda *a, **kw: FakeProcess())
        monkeypatch.setattr(utils, "ChromeService", lambda **kw: mock.MagicMock())
        monkeypatch.setattr(utils.webdriver, "Chrome", lambda **kw: driver)
        monkeypatch.setattr(utils, "_maybe_normalize_user_agent", lambda *a: None)
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: killed_groups.append((pgid, sig)))
        monkeypatch.setattr(os, "getpgid", lambda pid: pid)

        def boom(*a):
            raise RuntimeError("stealth exploded")

        monkeypatch.setattr(utils, "_maybe_apply_stealth", boom)
        with pytest.raises(RuntimeError, match="stealth exploded"):
            utils.get_webdriver()
        quit_mock.assert_called_once()
        # the wrapped quit also kills the manually spawned browser group
        assert (43210, 9) in killed_groups
