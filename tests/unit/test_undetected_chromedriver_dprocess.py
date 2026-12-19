from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from flaresolverr import undetected_chromedriver as uc_module
from flaresolverr.undetected_chromedriver import dprocess


def test_start_detached_inner_passes_environment_to_popen(monkeypatch):
    captured = {}

    class FakePopen:
        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            self.pid = 4321

    writer = MagicMock()
    monkeypatch.setattr(dprocess, "Popen", FakePopen)

    with pytest.raises(SystemExit):
        dprocess._start_detached("chrome", "--headless", writer=writer, env={"LD_LIBRARY_PATH": "/clean"})

    assert captured["kwargs"]["env"] == {"LD_LIBRARY_PATH": "/clean"}
    writer.send.assert_called_once_with(4321)


def test_uc_start_browser_process_forwards_environment(monkeypatch):
    captured = {}

    def fake_start_detached(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return 1234

    monkeypatch.setattr(uc_module, "start_detached", fake_start_detached)
    chrome = object.__new__(uc_module.Chrome)
    options = SimpleNamespace(binary_location="/fake/chrome", arguments=["--headless=new"])

    pid = chrome._start_browser_process(options, False, False, browser_env={"LD_LIBRARY_PATH": "/clean"})

    assert pid == 1234
    assert captured["args"] == ("/fake/chrome", "--headless=new")
    assert captured["kwargs"]["env"] == {"LD_LIBRARY_PATH": "/clean"}


def test_uc_start_browser_process_direct_popen_owns_a_session(monkeypatch):
    # The direct-Popen path (use_subprocess/windows_headless) must give the
    # browser its own POSIX session so group cleanup can never hit the
    # server's process group.
    from flaresolverr.undetected_chromedriver import patcher as patcher_mod

    captured = {}

    class FakePopen:
        def __init__(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            self.pid = 9876

    monkeypatch.setattr(uc_module.subprocess, "Popen", FakePopen)
    chrome = object.__new__(uc_module.Chrome)
    options = SimpleNamespace(binary_location="/fake/chrome", arguments=["--headless=new"])

    pid = chrome._start_browser_process(options, True, False, browser_env={"A": "1"})

    assert pid == 9876
    assert captured["kwargs"]["start_new_session"] == patcher_mod.IS_POSIX
    assert captured["kwargs"]["env"] == {"A": "1"}
    assert captured["args"][0] == ["/fake/chrome", "--headless=new"]
