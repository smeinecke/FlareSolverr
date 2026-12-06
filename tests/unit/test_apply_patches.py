"""Focused tests for chromium-patches/patches/apply.py Patch 15 (input timing).

These exercise the patch-application logic against a minimal fixture tree:
anchor application, idempotence on re-run, missing-anchor failure, and the
presence of the opt-in switch guard in the generated C++.
"""

import os
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "chromium-patches" / "patches"))
import apply as apply_module  # noqa: E402

INPUT_HANDLER_REL = "content/browser/devtools/protocol/input_handler.cc"

# v151+ shape of the GetEventTimeTicks no-timestamp branch (verified in the
# local checkout). The surrounding function context is included so the
# fixture is a realistic slice of the real file.
V151_SNIPPET = textwrap.dedent(
    """\
    #include "base/check.h"
    #include "base/memory/raw_ptr.h"
    #include "base/task/single_thread_task_runner.h"

    base::TimeTicks GetEventTimeTicks(const std::optional<double>& timestamp) {
      // Convert timestamp, in seconds since unix epoch, to an event timestamp
      // which is time ticks since platform start time. Anchor both clocks to the
      // current instant to map the wall-clock time onto the TimeTicks timeline.
      if (!timestamp.has_value()) {
        return base::TimeTicks::Now();
      }
      const base::Time event_time =
          base::Time::UnixEpoch() + base::Seconds(timestamp.value());
      return base::TimeTicks::Now() - (base::Time::Now() - event_time);
    }
    """
)


@pytest.fixture()
def fake_tree(tmp_path, monkeypatch):
    target = tmp_path / INPUT_HANDLER_REL
    target.parent.mkdir(parents=True)
    target.write_text(V151_SNIPPET)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run():
    applier = apply_module.PatchApplier()
    applier._patch_input_timing()
    return applier


def test_anchor_applies_cleanly(fake_tree):
    applier = _run()
    assert applier.errors == 0
    out = (fake_tree / INPUT_HANDLER_REL).read_text()
    assert "stealth-input-timing" in out
    assert "x * 1664525u + 1013904223u" in out
    assert "x % 3000u" in out
    assert 'if (!stealth_input_timing) {' in out
    assert '#include "base/command_line.h"' in out
    assert '#include "base/time/time_override.h"' in out


def test_explicit_timestamp_semantics_preserved(fake_tree):
    _run()
    out = (fake_tree / INPUT_HANDLER_REL).read_text()
    # the explicit-timestamp mapping below the patched branch must be untouched
    assert "base::TimeTicks::Now() - (base::Time::Now() - event_time)" in out


def test_no_switch_behavior_is_passthrough(fake_tree):
    _run()
    out = (fake_tree / INPUT_HANDLER_REL).read_text()
    # switch-off behavior returns the unperturbed live-tick conversion before
    # the perturbation branch.
    guard_pos = out.find("if (!stealth_input_timing)")
    perturb_pos = out.find("x * 1664525u + 1013904223u")
    assert 0 < guard_pos < perturb_pos


def test_idempotent_on_rerun(fake_tree):
    first = _run()
    assert first.errors == 0
    second = _run()
    assert second.errors == 0
    out = (fake_tree / INPUT_HANDLER_REL).read_text()
    # exactly one copy of the reshaping code
    assert out.count("stealth-input-timing") - out.count('"stealth-input-timing"') == 0
    assert out.count("x = x * 1664525u + 1013904223u") == 1


def test_missing_anchor_reports_error(fake_tree):
    target = fake_tree / INPUT_HANDLER_REL
    target.write_text(V151_SNIPPET.replace(
        "  if (!timestamp.has_value()) {\n    return base::TimeTicks::Now();\n  }",
        "  // branch removed by upstream refactor\n",
    ))
    applier = _run()
    assert applier.errors == 1


def test_missing_file_reports_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    applier = _run()
    assert applier.errors >= 1


def test_patch_id_registered():
    assert "input-timing" in apply_module._patch_ids()
