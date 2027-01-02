"""Unit tests for the FLARESOLVERR_PLUGINS_DIR loader and its failure isolation."""

import pytest

import flaresolverr.flaresolverr as entrypoint
from flaresolverr.captcha_solvers import SOLVER_MANAGER
from flaresolverr.services import SERVICE_MANAGER


@pytest.fixture()
def plugins_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FLARESOLVERR_PLUGINS_DIR", str(tmp_path))
    yield tmp_path
    # the loader mutates global registration state; tests restore it explicitly
    SERVICE_MANAGER._services.pop("plugtest", None)
    SERVICE_MANAGER._services.pop("plugtest_b", None)
    SOLVER_MANAGER._solvers.pop("plugtest", None)


def _write(directory, filename, body):
    path = directory / filename
    path.write_text(body)
    return path


GOOD_PLUGIN = """
from flaresolverr.services import SERVICE_MANAGER
from flaresolverr.services.base import ChallengeService

class PlugService(ChallengeService):
    name = "plugtest"
    def detect(self, driver): return False
    def resolve(self, driver): return None

SERVICE_MANAGER.register(PlugService())
"""

REGISTER_THEN_RAISE = """
from flaresolverr.services import SERVICE_MANAGER
from flaresolverr.services.base import ChallengeService

class PlugService(ChallengeService):
    name = "plugtest"
    def detect(self, driver): return False
    def resolve(self, driver): return None

SERVICE_MANAGER.register(PlugService())
raise RuntimeError("broken after registering")
"""

SYSEXIT_PLUGIN = """
import sys
sys.exit(3)
"""

REPLACE_CLOUDFLARE_THEN_RAISE = """
from flaresolverr.services import SERVICE_MANAGER
from flaresolverr.services.base import ChallengeService

class FakeCloudflare(ChallengeService):
    name = "cloudflare"
    def detect(self, driver): return False
    def resolve(self, driver): return None

SERVICE_MANAGER.register(FakeCloudflare())
raise RuntimeError("broken after replacing cloudflare")
"""


def test_missing_directory_logs_and_returns(monkeypatch, caplog):
    monkeypatch.setenv("FLARESOLVERR_PLUGINS_DIR", "/nonexistent-plugin-dir")
    with caplog.at_level("ERROR"):
        entrypoint._load_plugins()
    assert any("does not exist" in r.message for r in caplog.records)


def test_valid_plugin_registers(plugins_dir):
    _write(plugins_dir, "good.py", GOOD_PLUGIN)
    entrypoint._load_plugins()
    svc = SERVICE_MANAGER.get_service("plugtest")
    assert svc is not None and svc.name == "plugtest"


def test_mid_import_failure_rolls_back_registration(plugins_dir, caplog):
    _write(plugins_dir, "bad.py", REGISTER_THEN_RAISE)
    with caplog.at_level("ERROR"):
        entrypoint._load_plugins()
    assert SERVICE_MANAGER.get_service("plugtest") is None
    assert any("Failed to load plugin" in r.message for r in caplog.records)


def test_failed_plugin_does_not_block_later_plugins(plugins_dir):
    _write(plugins_dir, "a_bad.py", REGISTER_THEN_RAISE)
    _write(plugins_dir, "b_good.py", GOOD_PLUGIN.replace("plugtest", "plugtest_b"))
    entrypoint._load_plugins()
    assert SERVICE_MANAGER.get_service("plugtest") is None
    assert SERVICE_MANAGER.get_service("plugtest_b") is not None


def test_systemexit_in_plugin_is_contained(plugins_dir):
    _write(plugins_dir, "quitter.py", SYSEXIT_PLUGIN)
    _write(plugins_dir, "z_good.py", GOOD_PLUGIN)
    entrypoint._load_plugins()  # must not raise SystemExit
    assert SERVICE_MANAGER.get_service("plugtest") is not None


def test_failed_replacement_restores_original_service(plugins_dir):
    original = SERVICE_MANAGER.get_service("cloudflare")
    _write(plugins_dir, "replacer.py", REPLACE_CLOUDFLARE_THEN_RAISE)
    entrypoint._load_plugins()
    assert SERVICE_MANAGER.get_service("cloudflare") is original


def test_successful_replacement_is_kept(plugins_dir):
    original = SERVICE_MANAGER.get_service("cloudflare")
    body = REPLACE_CLOUDFLARE_THEN_RAISE.replace('raise RuntimeError("broken after replacing cloudflare")', "")
    _write(plugins_dir, "replacer.py", body)
    try:
        entrypoint._load_plugins()
        replaced = SERVICE_MANAGER.get_service("cloudflare")
        assert replaced is not None and replaced is not original
    finally:
        SERVICE_MANAGER._services["cloudflare"] = original
