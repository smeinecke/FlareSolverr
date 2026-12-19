"""RLIMIT_CORE startup hardening (issue #257)."""

import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from flaresolverr import utils


def _fake_resource(soft=-1, hard=-1):
    res = MagicMock()
    res.RLIMIT_CORE = 4  # matches Linux; value only matters for the assert
    res.getrlimit = MagicMock(return_value=(soft, hard))
    return res


class TestConfigureCoreDumpLimit:
    def test_sets_soft_limit_to_zero(self, monkeypatch):
        res = _fake_resource(soft=1024, hard=-1)
        monkeypatch.setattr(utils, "resource", res)
        monkeypatch.delenv("ENABLE_CORE_DUMPS", raising=False)

        utils.configure_core_dump_limit()

        res.setrlimit.assert_called_once_with(res.RLIMIT_CORE, (0, -1))

    def test_opt_out_keeps_inherited_limit(self, monkeypatch):
        res = _fake_resource(soft=1024)
        monkeypatch.setattr(utils, "resource", res)
        monkeypatch.setenv("ENABLE_CORE_DUMPS", "true")

        utils.configure_core_dump_limit()

        res.setrlimit.assert_not_called()

    @pytest.mark.parametrize("value", ["1", "TRUE"])
    def test_opt_out_accepts_truthy_values(self, monkeypatch, value):
        res = _fake_resource()
        monkeypatch.setattr(utils, "resource", res)
        monkeypatch.setenv("ENABLE_CORE_DUMPS", value)

        utils.configure_core_dump_limit()

        res.setrlimit.assert_not_called()

    def test_false_still_disables(self, monkeypatch):
        res = _fake_resource(soft=-1)
        monkeypatch.setattr(utils, "resource", res)
        monkeypatch.setenv("ENABLE_CORE_DUMPS", "false")

        utils.configure_core_dump_limit()

        res.setrlimit.assert_called_once_with(res.RLIMIT_CORE, (0, -1))

    def test_noop_when_already_zero(self, monkeypatch):
        res = _fake_resource(soft=0, hard=0)
        monkeypatch.setattr(utils, "resource", res)
        monkeypatch.delenv("ENABLE_CORE_DUMPS", raising=False)

        utils.configure_core_dump_limit()

        res.setrlimit.assert_not_called()

    def test_non_posix_noop(self, monkeypatch):
        monkeypatch.setattr(utils, "resource", None)
        monkeypatch.delenv("ENABLE_CORE_DUMPS", raising=False)

        utils.configure_core_dump_limit()  # must not raise

    def test_setrlimit_failure_only_warns(self, monkeypatch, caplog):
        res = _fake_resource(soft=1024)
        res.setrlimit = MagicMock(side_effect=ValueError("not permitted"))
        monkeypatch.setattr(utils, "resource", res)
        monkeypatch.delenv("ENABLE_CORE_DUMPS", raising=False)

        utils.configure_core_dump_limit()

        assert "Could not disable core dumps" in caplog.text

    @pytest.mark.skipif(os.name != "posix", reason="RLIMIT_CORE is POSIX-only")
    def test_child_process_inherits_zero_limit(self, monkeypatch):
        # Apply for real, then prove a spawned child sees the zeroed soft
        # limit - this is the property that covers the browser process.
        import resource

        original = resource.getrlimit(resource.RLIMIT_CORE)
        try:
            monkeypatch.delenv("ENABLE_CORE_DUMPS", raising=False)
            utils.configure_core_dump_limit()

            out = subprocess.check_output(
                [sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_CORE)[0])"],
                text=True,
            )
            assert out.strip() == "0"
        finally:
            resource.setrlimit(resource.RLIMIT_CORE, original)
