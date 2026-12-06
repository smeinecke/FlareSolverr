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
    assert "if (!stealth_input_timing) {" in out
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
    target.write_text(
        V151_SNIPPET.replace(
            "  if (!timestamp.has_value()) {\n    return base::TimeTicks::Now();\n  }",
            "  // branch removed by upstream refactor\n",
        )
    )
    applier = _run()
    assert applier.errors == 1


def test_missing_file_reports_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    applier = _run()
    assert applier.errors >= 1


def test_patch_id_registered():
    assert "input-timing" in apply_module._patch_ids()


# ---------------------------------------------------------------------------
# Patch 16 (input fidelity) fixtures and tests
# ---------------------------------------------------------------------------

RPH_REL = "content/browser/renderer_host/render_process_host_impl.cc"
PEF_REL = "third_party/blink/renderer/core/events/pointer_event_factory.cc"

# Post-patch-9 forwarding list state (what patch 16 expects to extend).
RPH_SNIPPET = (
    "      // Forward custom stealth switches to renderer processes.\n"
    '      "stealth-native-ua",\n'
    '      "stealth-navigator-languages",\n'
    '      "stealth-viewport-size",\n'
    '      "stealth-no-media-devices",\n'
    "\n"
    "      switches::kWebRtcMaxCaptureFramerate,\n"
)

# Slices of input_handler.cc covering the force assignment and the key block.
INPUT_FIDELITY_SNIPPET = textwrap.dedent(
    """\
    #include "base/check.h"
    #include "base/task/single_thread_task_runner.h"
    #include "ui/events/keycodes/dom/keycode_converter.h"

    void CreateWebMouseEvent() {
      mouse_event->pointer_type = GetPointerType(pointer_type.value_or(""));
      mouse_event->force = force.value_or(0);
      mouse_event->tangential_pressure = tangential_pressure.value_or(0);
    }

    void DispatchKeyEvent() {
      if (code.has_value()) {
        event.dom_code = static_cast<int>(
            ui::KeycodeConverter::CodeStringToDomCode(code.value()));
      }

      if (key.has_value()) {
        event.dom_key =
            static_cast<int>(ui::KeycodeConverter::KeyStringToDomKey(key.value()));
      }

    }
    """
)

PEF_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/events/pointer_event_factory.h"
    #include "base/notreached.h"

    namespace blink {
    void Create() {
      UIEventWithKeyState::SetFromWebInputEventModifiers(
          pointer_event_init,
          static_cast<WebInputEvent::Modifiers>(web_pointer_event.GetModifiers()));
    }
    }
    """
)


@pytest.fixture()
def fidelity_tree(tmp_path, monkeypatch):
    for rel, content in (
        (INPUT_HANDLER_REL, INPUT_FIDELITY_SNIPPET),
        (RPH_REL, RPH_SNIPPET),
        (PEF_REL, PEF_SNIPPET),
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_fidelity():
    applier = apply_module.PatchApplier()
    applier._patch_input_fidelity()
    return applier


def test_input_fidelity_applies_cleanly(fidelity_tree):
    applier = _run_fidelity()
    assert not applier.errors


def test_input_fidelity_forwards_switch(fidelity_tree):
    _run_fidelity()
    out = (fidelity_tree / RPH_REL).read_text()
    assert '"stealth-input-fidelity",' in out
    assert out.index('"stealth-no-media-devices",') < out.index('"stealth-input-fidelity",')


def test_input_fidelity_pressure_nan(fidelity_tree):
    _run_fidelity()
    out = (fidelity_tree / INPUT_HANDLER_REL).read_text()
    assert "std::numeric_limits<float>::quiet_NaN()" in out
    # explicit client force must pass through: value_or(0) assignment preserved
    assert "mouse_event->force = force.value_or(0);" in out
    assert "!force.has_value()" in out


def test_input_fidelity_dom_code(fidelity_tree):
    _run_fidelity()
    out = (fidelity_tree / INPUT_HANDLER_REL).read_text()
    assert "ui::UsLayoutDomKeyToDomCode(" in out
    assert "!code.has_value()" in out
    assert '#include "ui/events/keycodes/keyboard_code_conversion.h"' in out


def test_input_fidelity_debugger_bit_strip(fidelity_tree):
    _run_fidelity()
    out = (fidelity_tree / PEF_REL).read_text()
    assert "effective_modifiers &= ~WebInputEvent::kFromDebugger;" in out
    assert '#include "base/command_line.h"' in out
    # strip must be switch-gated
    assert "stealth-input-fidelity" in out


def test_input_fidelity_switch_gated(fidelity_tree):
    _run_fidelity()
    out = (fidelity_tree / INPUT_HANDLER_REL).read_text()
    # every injection block checks the switch
    assert out.count('HasSwitch(\n            "stealth-input-fidelity")') == 2


def test_input_fidelity_missing_anchor_errors(fidelity_tree):
    target = fidelity_tree / PEF_REL
    target.write_text("namespace blink {}\n")
    applier = _run_fidelity()
    assert applier.errors >= 1


# ---------------------------------------------------------------------------
# Patch 17 (storage quota) fixtures and tests
# ---------------------------------------------------------------------------

SM_REL = "third_party/blink/renderer/modules/quota/storage_manager.cc"

RPH_SNIPPET_17 = (
    "      // Forward custom stealth switches to renderer processes.\n"
    '      "stealth-native-ua",\n'
    '      "stealth-no-media-devices",\n'
    '      "stealth-input-fidelity",\n'
    "\n"
    "      switches::kWebRtcMaxCaptureFramerate,\n"
)

SM_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/modules/quota/storage_manager.h"
    #include "third_party/blink/public/mojom/quota/quota_types.mojom-blink.h"

    void QueryStorageUsageAndQuotaCallback() {
      StorageEstimate* estimate = StorageEstimate::Create();
      estimate->setUsage(usage_in_bytes);
      estimate->setQuota(quota_in_bytes);
    }
    """
)


@pytest.fixture()
def quota_tree(tmp_path, monkeypatch):
    for rel, content in (
        (SM_REL, SM_SNIPPET),
        (RPH_REL, RPH_SNIPPET_17),
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_quota():
    applier = apply_module.PatchApplier()
    applier._patch_storage_quota()
    return applier


def test_storage_quota_applies_cleanly(quota_tree):
    assert _run_quota().errors == 0


def test_storage_quota_forwards_switch(quota_tree):
    _run_quota()
    out = (quota_tree / RPH_REL).read_text()
    assert '"stealth-storage-quota",' in out
    assert out.index('"stealth-input-fidelity",') < out.index('"stealth-storage-quota",')


def test_storage_quota_generated_code(quota_tree):
    _run_quota()
    out = (quota_tree / SM_REL).read_text()
    assert 'HasSwitch("stealth-storage-quota")' in out
    assert "base::StringToInt64(" in out
    assert "quota_mb << 20" in out
    assert "estimate->setQuota(effective_quota);" in out
    # original assignment replaced
    assert "estimate->setQuota(quota_in_bytes);" not in out
    assert '#include "base/command_line.h"' in out
    assert '#include "base/strings/string_number_conversions.h"' in out


def test_storage_quota_default_in_range(quota_tree):
    _run_quota()
    out = (quota_tree / SM_REL).read_text()
    assert "quota_mb = 503;" in out  # 503 MiB sits inside the reference 400-600MiB range


def test_storage_quota_missing_anchor_errors(quota_tree):
    (quota_tree / SM_REL).write_text("namespace blink {}\n")
    assert _run_quota().errors >= 1
