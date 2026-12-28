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
PEFH_REL = "third_party/blink/renderer/core/events/pointer_event_factory.h"
CORE_BUILD_REL = "third_party/blink/renderer/core/BUILD.gn"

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

    PointerEventFactory::PointerEventFactory() {
      Clear();
    }

    void PointerEventFactory::Clear() {
      pointer_id_to_attributes_.clear();
      recently_removed_pointers_.clear();
    }

    void Create() {
      UIEventWithKeyState::SetFromWebInputEventModifiers(
          pointer_event_init,
          static_cast<WebInputEvent::Modifiers>(web_pointer_event.GetModifiers()));
      SetEventSpecificFields(pointer_event_init, type);

      HeapVector<Member<PointerEvent>> coalesced_pointer_events,
          predicted_pointer_events;
      if (type == event_type_names::kPointermove ||
          type == event_type_names::kPointerrawupdate) {
        coalesced_pointer_events = CreateEventSequence(
            web_pointer_event, pointer_event_init, coalesced_events, view);
      }
      if (type == event_type_names::kPointermove) {
        predicted_pointer_events = CreateEventSequence(
            web_pointer_event, pointer_event_init, predicted_events, view);
      }
      return PointerEvent::Create(
          type, pointer_event_init, web_pointer_event.TimeStamp(),
          coalesced_pointer_events, predicted_pointer_events, view);
    }
    }
    """
)

PEFH_SNIPPET = textwrap.dedent(
    """\
    #include <array>
    #include <optional>

    namespace blink {

    // Helper class for tracking the pointer ids
    class PointerEventFactory {
     public:
      PointerEventFactory();

     private:
      IncomingIdToPointerIdMap pointer_incoming_id_mapping_;
    };
    }
    """
)

CORE_BUILD_SNIPPET = textwrap.dedent(
    """\
      deps = [
          "//ui/base/cursor/mojom:cursor_type_blink",
          "//ui/base/dragdrop/mojom:mojom_blink",
          "//ui/gfx:gfx_skia",
      ]
    """
)


@pytest.fixture()
def fidelity_tree(tmp_path, monkeypatch):
    for rel, content in (
        (INPUT_HANDLER_REL, INPUT_FIDELITY_SNIPPET),
        (RPH_REL, RPH_SNIPPET),
        (PEF_REL, PEF_SNIPPET),
        (PEFH_REL, PEFH_SNIPPET),
        (CORE_BUILD_REL, CORE_BUILD_SNIPPET),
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


def test_storage_quota_forwards_seed_switch(quota_tree):
    _run_quota()
    out = (quota_tree / RPH_REL).read_text()
    assert '"stealth-profile-seed",' in out
    assert out.index('"stealth-storage-quota",') < out.index('"stealth-profile-seed",')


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


def test_storage_quota_seed_derived_default(quota_tree):
    _run_quota()
    out = (quota_tree / SM_REL).read_text()
    # bare switch derives from --stealth-profile-seed (issue #196) using the
    # reference-compatible city64 construction; explicit MiB keeps precedence
    assert 'HasSwitch("stealth-profile-seed")' in out
    assert "base::StringToUint64(" in out
    assert '"storagequota"' in out
    assert "419430400" in out and "209715200" in out
    # the fixed 503 MiB default survives only as the no-seed fallback
    assert "int64_t{503} << 20" in out
    # explicit-value branch still takes precedence over the seed
    assert "quota_mb << 20" in out


def test_storage_quota_missing_anchor_errors(quota_tree):
    (quota_tree / SM_REL).write_text("namespace blink {}\n")
    assert _run_quota().errors >= 1


# ---------------------------------------------------------------------------
# Patch 18 (screen-avail) fixtures and tests
# ---------------------------------------------------------------------------

SCREEN_REL = "third_party/blink/renderer/core/frame/screen.cc"

# v159 shape of the avail* accessors (verified against the upstream tag).
SCREEN_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/frame/screen.h"
    #include "base/numerics/safe_conversions.h"

    int Screen::availWidth() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/true).width();
    }

    int Screen::availHeight() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/true).height();
    }
    """
)

# Forwarding-list state after Patch 17 added its entries (production order:
# input-fidelity, storage-quota, then screen-avail).
RPH_SNIPPET_18 = (
    "      // Forward custom stealth switches to renderer processes.\n"
    '      "stealth-native-ua",\n'
    '      "stealth-no-media-devices",\n'
    '      "stealth-input-fidelity",\n'
    '      "stealth-storage-quota",\n'
    '      "stealth-profile-seed",\n'
    "\n"
    "      switches::kWebRtcMaxCaptureFramerate,\n"
)


NDM_REL = "third_party/blink/renderer/core/frame/navigator_device_memory.cc"

NDM_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/frame/navigator_device_memory.h"
    #include "third_party/blink/public/common/device_memory/approximated_device_memory.h"

    namespace blink {

    float NavigatorDeviceMemory::deviceMemory() const {
      return ApproximatedDeviceMemory::GetApproximatedDeviceMemory();
    }

    }  // namespace blink
    """
)


@pytest.fixture()
def avail_tree(tmp_path, monkeypatch):
    for rel, content in (
        (SCREEN_REL, SCREEN_SNIPPET),
        (RPH_REL, RPH_SNIPPET_18),
        (NDM_REL, NDM_SNIPPET),
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_avail():
    applier = apply_module.PatchApplier()
    applier._patch_screen_avail()
    return applier


def test_screen_avail_applies_cleanly(avail_tree):
    assert _run_avail().errors == 0


def test_screen_avail_idempotent(avail_tree):
    assert _run_avail().errors == 0
    assert _run_avail().errors == 0


def test_screen_avail_forwards_switch(avail_tree):
    _run_avail()
    out = (avail_tree / RPH_REL).read_text()
    assert '"stealth-screen-avail-size",' in out
    assert out.index('"stealth-profile-seed",') < out.index('"stealth-screen-avail-size",')


def test_screen_avail_generated_width(avail_tree):
    _run_avail()
    out = (avail_tree / SCREEN_REL).read_text()
    assert "GetSwitchValueASCII(" in out
    assert '"stealth-screen-avail-size")' in out
    assert "stealth_avail_width" in out
    assert "value.substr(0, comma)" in out
    # stock fallback preserved
    assert "return GetRect(/*available=*/true).width();" in out


def test_screen_avail_generated_height(avail_tree):
    _run_avail()
    out = (avail_tree / SCREEN_REL).read_text()
    assert "stealth_avail_height" in out
    assert "value.substr(comma + 1)" in out
    assert "return GetRect(/*available=*/true).height();" in out


def test_screen_avail_includes(avail_tree):
    _run_avail()
    out = (avail_tree / SCREEN_REL).read_text()
    assert '#include "base/command_line.h"' in out
    assert '#include "base/strings/string_number_conversions.h"' in out


def test_screen_avail_switch_gated(avail_tree):
    _run_avail()
    out = (avail_tree / SCREEN_REL).read_text()
    # without a positive parsed value the override must not engage
    assert "if (stealth_avail_width > 0)" in out
    assert "if (stealth_avail_height > 0)" in out


def test_screen_avail_missing_anchor_errors(avail_tree):
    (avail_tree / SCREEN_REL).write_text("namespace blink {}\n")
    assert _run_avail().errors >= 1


def test_device_memory_applies_cleanly(avail_tree):
    assert _run_avail().errors == 0


def test_device_memory_generated_code(avail_tree):
    _run_avail()
    out = (avail_tree / NDM_REL).read_text()
    assert '"stealth-device-memory")' in out
    assert "base::StringToDouble(value, &memory_gb)" in out
    assert "if (stealth_device_memory > 0.0)" in out
    # stock fallback preserved
    assert "return ApproximatedDeviceMemory::GetApproximatedDeviceMemory();" in out
    assert '#include "base/command_line.h"' in out
    assert '#include "base/strings/string_number_conversions.h"' in out


def test_device_memory_forwards_switch(avail_tree):
    _run_avail()
    out = (avail_tree / RPH_REL).read_text()
    assert '"stealth-device-memory",' in out
    assert out.index('"stealth-screen-avail-size",') < out.index('"stealth-device-memory",')


# ---------------------------------------------------------------------------
# Patch 19 (net timing) fixtures and tests
# ---------------------------------------------------------------------------

PRT_REL = "third_party/blink/renderer/core/timing/performance_resource_timing.cc"

RPH_SNIPPET_19 = (
    "      // Forward custom stealth switches to renderer processes.\n"
    '      "stealth-input-fidelity",\n'
    '      "stealth-storage-quota",\n'
    '      "stealth-profile-seed",\n'
    '      "stealth-screen-avail-size",\n'
    '      "stealth-device-memory",\n'
    "\n"
    "      switches::kWebRtcMaxCaptureFramerate,\n"
)

PRT_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/timing/performance_resource_timing.h"
    #include "base/containers/fixed_flat_set.h"

    namespace blink {

    DOMHighResTimeStamp PerformanceResourceTiming::fetchStart() const {
      return PerformanceEntry::startTime();
    }

    DOMHighResTimeStamp PerformanceResourceTiming::domainLookupStart() const {
      if (!info_->allow_timing_details) {
        return 0.0;
      }
      if (!info_->timing || !info_->timing->connect_timing ||
          info_->timing->connect_timing->domain_lookup_start.is_null()) {
        return fetchStart();
      }
      return 1.0;
    }

    DOMHighResTimeStamp PerformanceResourceTiming::domainLookupEnd() const {
      if (!info_->allow_timing_details) {
        return 0.0;
      }
      if (!info_->timing || !info_->timing->connect_timing ||
          info_->timing->connect_timing->domain_lookup_end.is_null()) {
        return domainLookupStart();
      }
      return 1.0;
    }

    DOMHighResTimeStamp PerformanceResourceTiming::connectStart() const {
      // connectStart includes any DNS time, so we may need to trim that off.
      base::TimeTicks connect_start = info_->timing->connect_timing->connect_start;
      if (!info_->timing->connect_timing->domain_lookup_end.is_null()) {
        connect_start = info_->timing->connect_timing->domain_lookup_end;
      }
      return 1.0;
    }

    }  // namespace blink
    """
)


@pytest.fixture()
def nettiming_tree(tmp_path, monkeypatch):
    for rel, content in (
        (PRT_REL, PRT_SNIPPET),
        (RPH_REL, RPH_SNIPPET_19),
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_nettiming():
    applier = apply_module.PatchApplier()
    applier._patch_net_timing()
    return applier


def test_net_timing_applies_cleanly(nettiming_tree):
    assert _run_nettiming().errors == 0


def test_net_timing_forwards_switch(nettiming_tree):
    _run_nettiming()
    out = (nettiming_tree / RPH_REL).read_text()
    assert '"stealth-net-timing",' in out


def test_net_timing_generated_helpers(nettiming_tree):
    _run_nettiming()
    out = (nettiming_tree / PRT_REL).read_text()
    assert 'HasSwitch("stealth-net-timing")' in out
    assert "stealth-profile-seed" in out
    assert "h = h * 31u" in out
    assert "(h & 0xff) * 2.5 / 255.0" in out
    assert "((h >> 8) & 0xff) * 7.5 / 255.0" in out
    assert "did_reuse_connection" in out
    assert "KURL url(info.name)" in out
    assert '#include "base/command_line.h"' in out
    assert '#include "third_party/blink/renderer/platform/weborigin/kurl.h"' in out


def test_net_timing_synthesis_points(nettiming_tree):
    _run_nettiming()
    out = (nettiming_tree / PRT_REL).read_text()
    assert "return fetchStart() + stealth_start;" in out
    assert "synthesized > connect_end_ms" in out
    assert "return domainLookupEnd();" in out
    assert "// a real resolution was recorded - authentic" in out


def test_net_timing_missing_anchor_errors(nettiming_tree):
    (nettiming_tree / PRT_REL).write_text("namespace blink {}\n")
    assert _run_nettiming().errors >= 1


# ---------------------------------------------------------------------------
# Patch 20 (screen-geometry) fixtures and tests
# ---------------------------------------------------------------------------

# v159 shapes verified against the upstream tag.
SCREEN_GEOM_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/frame/screen.h"
    #include "base/numerics/safe_conversions.h"

    int Screen::height() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/false).height();
    }

    int Screen::width() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/false).width();
    }

    int Screen::availLeft() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/true).x();
    }

    int Screen::availTop() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/true).y();
    }

    int Screen::availHeight() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/true).height();
    }

    int Screen::availWidth() const {
      if (!DomWindow())
        return 0;
      return GetRect(/*available=*/true).width();
    }
    """
)

LDW_REL = "third_party/blink/renderer/core/frame/local_dom_window.cc"
LDW_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/frame/local_dom_window.h"
    #include "base/feature_list.h"

    int LocalDOMWindow::screenX() const {
      LocalFrame* frame = GetFrame();
      if (!frame) {
        return 0;
      }

      Page* page = frame->GetPage();
      if (!page) {
        return 0;
      }

      ChromeClient& chrome_client = page->GetChromeClient();
      if (page->GetSettings().GetReportScreenSizeInPhysicalPixelsQuirk()) {
        return static_cast<int>(
            lroundf(chrome_client.RootWindowRect(*frame).x() *
                    chrome_client.GetScreenInfo(*frame).device_scale_factor));
      }
      int screenX = chrome_client.RootWindowRect(*frame).x();
      if (document() && document()->TextScaleMetaTagPresent()) {
        screenX = static_cast<int>(lroundf(
            screenX * chrome_client.GetScreenInfo(*frame).text_scale_multiplier));
      }
      return screenX;
    }

    int LocalDOMWindow::screenY() const {
      LocalFrame* frame = GetFrame();
      if (!frame) {
        return 0;
      }

      Page* page = frame->GetPage();
      if (!page) {
        return 0;
      }

      ChromeClient& chrome_client = page->GetChromeClient();
      if (page->GetSettings().GetReportScreenSizeInPhysicalPixelsQuirk()) {
        return static_cast<int>(
            lroundf(chrome_client.RootWindowRect(*frame).y() *
                    chrome_client.GetScreenInfo(*frame).device_scale_factor));
      }
      int screenY = chrome_client.RootWindowRect(*frame).y();
      return screenY;
    }
    """
)

MV_REL = "third_party/blink/renderer/core/css/media_values.cc"
MV_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/css/media_values.h"

    int MediaValues::CalculateDeviceWidth(LocalFrame* frame) {
      DCHECK(frame && frame->View() && frame->GetSettings() && frame->GetPage());
      const display::ScreenInfo& screen_info =
          frame->GetPage()->GetChromeClient().GetScreenInfo(*frame);
      int device_width = screen_info.rect.width();
      if (frame->GetSettings()->GetReportScreenSizeInPhysicalPixelsQuirk()) {
        device_width = static_cast<int>(
            lroundf(device_width * screen_info.device_scale_factor));
      }
      return device_width;
    }

    int MediaValues::CalculateDeviceHeight(LocalFrame* frame) {
      DCHECK(frame && frame->View() && frame->GetSettings() && frame->GetPage());
      const display::ScreenInfo& screen_info =
          frame->GetPage()->GetChromeClient().GetScreenInfo(*frame);
      int device_height = screen_info.rect.height();
      return device_height;
    }
    """
)

# Forwarding-list state after Patch 18 and Patch 19 added their entries
# (run order: screen-avail, then net-timing).
RPH_SNIPPET_20 = (
    "      // Forward custom stealth switches to renderer processes.\n"
    '      "stealth-native-ua",\n'
    '      "stealth-no-media-devices",\n'
    '      "stealth-input-fidelity",\n'
    '      "stealth-storage-quota",\n'
    '      "stealth-profile-seed",\n'
    '      "stealth-screen-avail-size",\n'
    '      "stealth-device-memory",\n'
    '      "stealth-net-timing",\n'
    "\n"
    "      switches::kWebRtcMaxCaptureFramerate,\n"
)

RPH_REL = "content/browser/renderer_host/render_process_host_impl.cc"


@pytest.fixture()
def geom_tree(tmp_path, monkeypatch):
    for rel, snippet in (
        (SCREEN_REL, SCREEN_GEOM_SNIPPET),
        (LDW_REL, LDW_SNIPPET),
        (MV_REL, MV_SNIPPET),
        (RPH_REL, RPH_SNIPPET_20),
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(snippet)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_geom():
    applier = apply_module.PatchApplier()
    applier._patch_screen_geometry()
    return applier


def test_screen_geometry_applies_cleanly(geom_tree):
    applier = _run_geom()
    assert applier.errors == 0


def test_screen_geometry_idempotent(geom_tree):
    _run_geom()
    applier = _run_geom()
    assert applier.errors == 0


def test_screen_geometry_forwards_switches(geom_tree):
    _run_geom()
    out = (geom_tree / RPH_REL).read_text()
    assert '"stealth-screen-size",' in out
    assert '"stealth-screen-avail-pos",' in out
    assert out.index('"stealth-net-timing",') < out.index('"stealth-screen-size",')


def test_screen_geometry_width_height_override(geom_tree):
    _run_geom()
    out = (geom_tree / SCREEN_REL).read_text()
    assert "stealth_screen_width" in out
    assert "stealth_screen_height" in out
    assert '"stealth-screen-size"' in out
    # original fallback preserved
    assert "return GetRect(/*available=*/false).width();" in out
    assert "return GetRect(/*available=*/false).height();" in out


def test_screen_geometry_avail_pos_override(geom_tree):
    _run_geom()
    out = (geom_tree / SCREEN_REL).read_text()
    assert "stealth_avail_pos_x" in out
    assert "stealth_avail_pos_y" in out
    assert '"stealth-screen-avail-pos"' in out
    assert "return GetRect(/*available=*/true).x();" in out


def test_screen_geometry_screenxy_maximized_scoped(geom_tree):
    _run_geom()
    out = (geom_tree / LDW_REL).read_text()
    # the override must be scoped to maximized-shaped windows: the width
    # comparison guards the return so popups keep honest positions. The
    # threshold is the work-area width (avail), falling back to the screen
    # width when no avail override is present.
    assert "RootWindowRect(*frame).width() >= stealth_max_width" in out
    assert '"stealth-screen-avail-size"' in out
    assert out.count("stealth_avail_pos_x") >= 2 or "stealth_avail_pos_x" in out
    assert "stealth_avail_pos_y" in out


def test_screen_geometry_media_values_override(geom_tree):
    _run_geom()
    out = (geom_tree / MV_REL).read_text()
    assert "stealth_screen_width" in out
    assert "stealth_screen_height" in out
    # base value replacement keeps the quirk-scaling structure intact
    assert "device_scale_factor" in out


def test_screen_geometry_missing_anchor_errors(geom_tree):
    (geom_tree / SCREEN_REL).write_text("int unrelated() { return 0; }\n")
    applier = _run_geom()
    assert applier.errors > 0


def test_screen_geometry_patch_id_registered():
    assert "screen-geometry" in apply_module._patch_ids()


def test_every_patch_method_is_wired_into_run_patches():
    """Regression guard: a patch method that is never invoked compiles into
    nothing while the static manifest still claims it - exactly the wiring
    bug that made the first screen-geometry build a silent no-op."""
    import pathlib
    import re

    src = (pathlib.Path(apply_module.__file__)).read_text()
    defined = set(re.findall(r"def (_patch_\w+)\(self", src))
    m = re.search(r"def run_patches\(self\) -> None:\n(.*?)\n    def ", src, re.DOTALL)
    assert m, "run_patches body not found"
    called = set(re.findall(r"self\.(_patch_\w+)\(\)", m.group(1)))
    unwired = defined - called
    assert not unwired, f"patch methods never invoked by run_patches: {unwired}"


# ---------------------------------------------------------------------------
# Patch 21 (fingerprint noise) fixtures and tests
# ---------------------------------------------------------------------------

FPN_RPH_REL = "content/browser/renderer_host/render_process_host_impl.cc"
FPN_GID_REL = "third_party/blink/renderer/modules/canvas/canvas2d/base_rendering_context_2d.cc"
FPN_IDB_REL = "third_party/blink/renderer/platform/graphics/image_data_buffer.cc"
FPN_ABC_REL = "third_party/blink/renderer/core/html/canvas/canvas_async_blob_creator.cc"
FPN_TM_REL = "third_party/blink/renderer/core/html/canvas/text_metrics.cc"
FPN_EL_REL = "third_party/blink/renderer/core/dom/element.cc"
FPN_RNG_REL = "third_party/blink/renderer/core/dom/range.cc"
FPN_OAC_REL = "third_party/blink/renderer/modules/webaudio/offline_audio_context.cc"
FPN_WGL_REL = "third_party/blink/renderer/modules/webgl/webgl_rendering_context_base.cc"
FPN_HDR_REL = "third_party/blink/renderer/platform/stealth_noise.h"

# The forwarding list in its post-Patch-20 state (run order 18 -> 19 -> 20
# verified composition). Patch 21 anchors on exactly this shape.
RPH_SNIPPET_21 = (
    "      // Forward custom stealth switches to renderer processes.\n"
    '      "stealth-input-fidelity",\n'
    '      "stealth-storage-quota",\n'
    '      "stealth-profile-seed",\n'
    '      "stealth-screen-avail-size",\n'
    '      "stealth-device-memory",\n'
    '      "stealth-net-timing",\n'
    '      "stealth-screen-size",\n'
    '      "stealth-screen-avail-pos",\n'
    "\n"
    "      switches::kWebRtcMaxCaptureFramerate,\n"
)

# Exact needle regions copied from upstream chromium 159.0.8154.59 files.
GID_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/modules/canvas/canvas2d/base_rendering_context_2d.h"

    namespace blink {

    ImageData* BaseRenderingContext2D::getImageDataInternal(
        int sx, int sy, int sw, int sh,
        ImageDataSettings* image_data_settings,
        ExceptionState& exception_state) {
      ImageData* image_data = nullptr;
      if (snapshot) {
        if (!snapshot_rect.Intersects(image_data_rect)) {
          CHECK(validate_and_create_params.zero_initialize);
          return image_data;
        }
      }

      return image_data;
    }

    void BaseRenderingContext2D::putImageData(ImageData* data,
                                              int dx,
                                              int dy,
                                              ExceptionState& exception_state) {
    }
    """
)

IDB_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/platform/graphics/image_data_buffer.h"

    namespace blink {

    ImageDataBuffer::ImageDataBuffer(scoped_refptr<StaticBitmapImage> image) {
      if (target_color_info != paint_image_info.colorInfo() ||
          paint_image.IsTextureBacked() || paint_image.IsLazyGenerated()) {
        sk_sp<SkData> data = SkData::MakeZeroInitialized(size);
        pixmap_ = {info, data->writable_data(), info.minRowBytes()};
        retained_image_ =
            SkImages::RasterFromData(info, std::move(data), row_bytes);
      } else {
        retained_image_ = paint_image.GetSwSkImage();
        if (!retained_image_->peekPixels(&pixmap_))
          return;
      }
      is_valid_ = true;
    }

    ImageDataBuffer::ImageDataBuffer(const SkPixmap& pixmap,
                                     const gfx::HDRMetadata& hdr_metadata) {
    }
    """
)

ABC_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/html/canvas/canvas_async_blob_creator.h"
    #include "third_party/skia/include/core/SkBitmap.h"
    #include "third_party/skia/include/core/SkImage.h"

    namespace blink {

    void Ctor() {
      if (image_) {
        if (skia_image_->isLazyGenerated()) {
          uint8_t pixel[kMaxBytesPerPixel];
          skia_image_->readPixels(info, pixel, info.minRowBytes(), 0, 0);
        }

        if (skia_image_->peekPixels(&src_data_)) {
          static_bitmap_image_loaded_ = true;
        }
      }
    }
    """
)

TM_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/html/canvas/text_metrics.h"
    #include "third_party/blink/renderer/core/geometry/dom_rect_read_only.h"

    namespace blink {

    void TextMetrics::InitFromShapedText() {
      if (!shaped_text_->GetFont()) {
        return;
      }

      width_ = shaped_text_->width();
      const gfx::RectF& glyph_bounds = shaped_text_->GlyphBounds();
    }
    """
)

EL_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/dom/element.h"

    namespace blink {

    DOMRectList* Element::getClientRects() {
      Vector<gfx::RectF> rects = GetClientRectsNoAdjustment();
      if (rects.empty()) {
        return MakeGarbageCollected<DOMRectList>();
      }
      LayoutObject* element_layout_object = GetLayoutObject();
      DCHECK(element_layout_object);
      for (auto& rect : rects) {
        GetDocument().AdjustRectForScrollAndAbsoluteZoom(rect,
                                                         *element_layout_object);
      }
      return MakeGarbageCollected<DOMRectList>(rects);
    }

    HeapVector<Member<DOMQuad>> Element::getBoxQuads(
        const BoxQuadOptions* options,
        ExceptionState& exception_state) const {
    }

    DOMRect* Element::GetBoundingClientRect() {
      GetDocument().UpdateStyleAndLayoutForNode(this,
                                                DocumentUpdateReason::kJavaScript);
      return DOMRect::FromRectF(GetBoundingClientRectNoLifecycleUpdate());
    }
    """
)

RNG_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/core/dom/range.h"

    namespace blink {

    DOMRectList* Range::getClientRects() const {
      owner_document_->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);

      Vector<gfx::QuadF> quads;
      GetBorderAndTextQuads(quads);

      return MakeGarbageCollected<DOMRectList>(quads);
    }

    DOMRect* Range::getBoundingClientRect() const {
      // TODO(crbug.com/1499981): This should be removed once synchronized scrolling
      // impact is understood.
      SyncScrollAttemptHeuristic::DidAccessScrollOffset();
      return DOMRect::FromRectF(BoundingRect());
    }
    """
)

OAC_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/modules/webaudio/offline_audio_context.h"

    #include "base/metrics/histogram_functions.h"
    #include "third_party/blink/renderer/modules/webaudio/audio_listener.h"

    namespace blink {

    void OfflineAudioContext::OnChunkRendered() {
      CHECK(rendered_buffer);
      // Keep the target queued across `Resolve()` so synchronous thenable getters
      // can enqueue more chunks without starting a duplicate render.
      resolver->Resolve(rendered_buffer.Get());
    }
    """
)

WGL_SNIPPET = textwrap.dedent(
    """\
    #include "third_party/blink/renderer/modules/webgl/webgl_rendering_context_base.h"

    namespace blink {

    void WebGLRenderingContextBase::ReadPixelsHelper() {
      {
        ScopedDrawingBufferBinder binder(GetDrawingBuffer(), framebuffer);
        if (!binder.Succeeded()) {
          return;
        }
        ContextGL()->ReadPixels(x, y, width, height, format, type, data);
      }
    }
    """
)


@pytest.fixture()
def fpn_tree(tmp_path, monkeypatch):
    for rel, content in (
        (FPN_RPH_REL, RPH_SNIPPET_21),
        (FPN_GID_REL, GID_SNIPPET),
        (FPN_IDB_REL, IDB_SNIPPET),
        (FPN_ABC_REL, ABC_SNIPPET),
        (FPN_TM_REL, TM_SNIPPET),
        (FPN_EL_REL, EL_SNIPPET),
        (FPN_RNG_REL, RNG_SNIPPET),
        (FPN_OAC_REL, OAC_SNIPPET),
        (FPN_WGL_REL, WGL_SNIPPET),
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run_fpn():
    applier = apply_module.PatchApplier()
    applier._patch_fingerprint_noise()
    return applier


def test_fingerprint_noise_applies_cleanly(fpn_tree):
    assert _run_fpn().errors == 0


def test_fingerprint_noise_idempotent(fpn_tree):
    first = _run_fpn()
    assert first.errors == 0
    second = _run_fpn()
    assert second.errors == 0


def test_fingerprint_noise_patch_id_registered():
    assert "fingerprint-noise" in apply_module.PATCH_IDS


def test_fingerprint_noise_generates_header(fpn_tree):
    applier = _run_fpn()
    assert applier.errors == 0
    header = fpn_tree / FPN_HDR_REL
    assert header.exists()
    content = header.read_text()
    # full-length city64 machinery
    for symbol in (
        "HashLen0to16",
        "HashLen17to32",
        "HashLen33to64",
        "WeakHashLen32WithSeeds",
        "NoisePixels",
        "MeasureTextFactor",
        "RectShiftPx",
        "NoiseAudio",
        "stealth-noise",
        "stealth-profile-seed",
    ):
        assert symbol in content, symbol
    # generated file is tracked separately from patched files so the build
    # workflow can remove it with rm -f (git checkout cannot revert it)
    assert FPN_HDR_REL in applier.generated_files
    assert FPN_HDR_REL not in applier.patched_files


def test_fingerprint_noise_header_is_deterministic_copy(fpn_tree):
    """The generated header must be byte-identical to the repo source."""
    import pathlib

    _run_fpn()
    repo_header = (pathlib.Path(apply_module.__file__).parent / "stealth_noise.h").read_text()
    generated = (fpn_tree / FPN_HDR_REL).read_text()
    assert generated == repo_header


def test_fingerprint_noise_forwards_switch(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_RPH_REL).read_text()
    assert '"stealth-noise",' in content
    # inserted after the screen-geometry entries, before the blank line
    idx_pos = content.index('"stealth-screen-avail-pos",')
    idx_noise = content.index('"stealth-noise",')
    idx_rtc = content.index("switches::kWebRtcMaxCaptureFramerate,")
    assert idx_pos < idx_noise < idx_rtc


def test_fingerprint_noise_getimage_data(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_GID_REL).read_text()
    # tail path plus the out-of-bounds early return path
    assert content.count("stealth_noise::NoisePixels(") == 2
    assert "bytesPerPixel() == 4" in content
    # early path: noise inserted before the early return
    assert content.index("stealth_noise::NoisePixels(") < content.index("return image_data;")
    assert '#include "third_party/blink/renderer/platform/stealth_noise.h"' in content


def test_fingerprint_noise_todataurl_forces_private_copy(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_IDB_REL).read_text()
    # the zero-copy peek branch must be unreachable when noise is active
    assert "paint_image.IsLazyGenerated() ||\n      stealth_noise::Enabled()) {" in content
    assert "stealth_noise::NoisePixels(" in content


def test_fingerprint_noise_toblob_copy_relink(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_ABC_REL).read_text()
    assert "SkBitmap noise_copy;" in content
    assert "skia_image_ = noise_copy.asImage();" in content
    # noise must happen before the peek so the peek exposes the noised copy
    assert content.index("noise_copy.setImmutable();") < content.index("if (skia_image_->peekPixels(&src_data_)) {")


def test_fingerprint_noise_measuretext(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_TM_REL).read_text()
    assert "width_ = shaped_text_->width() * stealth_noise::MeasureTextFactor();" in content


def test_fingerprint_noise_element_geometry(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_EL_REL).read_text()
    # zero-sentinel guard must be present so detached elements report exact zeros
    assert "stealth_rect != gfx::RectF()" in content
    assert content.count("stealth_noise::RectShiftPx") == 2
    # v2: both sites key the shift on the rect position
    assert "stealth_noise::RectShiftPx(stealth_rect.x(), stealth_rect.y()," in content
    assert "stealth_noise::RectShiftPx(rect.x(), rect.y()," in content


def test_fingerprint_noise_range_geometry(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_RNG_REL).read_text()
    assert "stealth_rect != gfx::RectF()" in content
    # v2: per-quad position keying - the shift is computed per quad from its
    # bounding box origin instead of once uniformly for the whole range
    assert "quad.BoundingBox();" in content
    assert "stealth_noise::RectShiftPx(stealth_bounds.x()," in content
    assert "quad += gfx::Vector2dF(" in content


def test_fingerprint_noise_offline_audio(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_OAC_REL).read_text()
    assert "stealth_noise::NoiseAudio(" in content
    assert '#include "third_party/blink/renderer/modules/webaudio/audio_buffer.h"' in content
    # noise must be applied before the promise resolves
    assert content.index("stealth_noise::NoiseAudio(") < content.index("resolver->Resolve(rendered_buffer.Get());")


def test_fingerprint_noise_webgl_format_gated(fpn_tree):
    assert _run_fpn().errors == 0
    content = (fpn_tree / FPN_WGL_REL).read_text()
    assert "format == GL_RGBA && type == GL_UNSIGNED_BYTE" in content
    assert "stealth_noise::NoisePixels(data, width, height," in content


def test_fingerprint_noise_missing_anchor_errors(fpn_tree):
    target = fpn_tree / FPN_TM_REL
    target.write_text(target.read_text().replace("width_ = shaped_text_->width();", ""))
    assert _run_fpn().errors > 0


def test_list_generated_files_excludes_tracked(fpn_tree):
    """--list-generated-files prints only the untracked generated paths."""
    applier = apply_module.PatchApplier()
    applier.list_files_only = True
    applier._patch_fingerprint_noise()
    assert applier.generated_files == [FPN_HDR_REL]


# ---------------------------------------------------------------------------
# Patch 22 (stateful input coalescing, issue #280) tests
# ---------------------------------------------------------------------------


def _run_coalescing():
    """Apply fidelity first (its forwarding line is the coalescing needle's
    anchor), then coalescing - mirroring the real sequence."""
    applier = apply_module.PatchApplier()
    applier._patch_input_fidelity()
    applier._patch_input_coalescing()
    return applier


def test_input_coalescing_applies_cleanly(fidelity_tree):
    applier = _run_coalescing()
    assert not applier.errors


def test_input_coalescing_forwards_switches(fidelity_tree):
    _run_coalescing()
    out = (fidelity_tree / RPH_REL).read_text()
    assert '"stealth-input-coalescing",' in out
    assert '"stealth-mouse-poll-rate",' in out
    # inserted between no-media-devices and input-fidelity: the adjacency no
    # downstream forwarding needle spans
    assert (
        out.index('"stealth-no-media-devices",')
        < out.index('"stealth-input-coalescing",')
        < out.index('"stealth-mouse-poll-rate",')
        < out.index('"stealth-input-fidelity",')
    )


def test_input_coalescing_generates_header(fidelity_tree):
    _run_coalescing()
    header = fidelity_tree / "third_party/blink/renderer/platform/stealth_coalescing.h"
    assert header.exists()
    content = header.read_text()
    assert "SuperFastHash" in content
    assert "stealth-input-coalescing" in content
    assert "stealth-mouse-poll-rate" in content
    assert "ui::KalmanPredictor" in content
    assert "Virtualize(" in content


def test_input_coalescing_virtualization_injection(fidelity_tree):
    _run_coalescing()
    out = (fidelity_tree / PEF_REL).read_text()
    assert "stealth_coalescing::Virtualize(" in out
    assert "stealth_coalescing::ObserveEvent(" in out
    assert "coalescing_state_->Reset();" in out
    # virtualized coalesced and predicted vectors replace the stock singleton
    # lists only for real mouse pointermoves
    assert "*effective_coalesced" in out
    assert "*effective_predicted" in out
    assert "&coalesced_events" in out
    assert "&predicted_events" in out
    # the parent event timestamp follows the virtual hardware sample grid
    assert "type, pointer_event_init, effective_event_time," in out
    assert "DOMWindowPerformance::performance(*view)" in out
    assert "coalesced_events, coalescing_epoch, *coalescing_state_" in out
    # includes landed
    assert "#include <cmath>" in out
    assert "#include <memory>" in out
    assert '#include "third_party/blink/renderer/core/timing/dom_window_performance.h"' in out
    assert '#include "third_party/blink/renderer/platform/stealth_coalescing.h"' in out


def test_input_coalescing_factory_state_and_prediction_dep(fidelity_tree):
    _run_coalescing()
    header = (fidelity_tree / PEFH_REL).read_text()
    assert "#include <memory>" in header
    assert "namespace stealth_coalescing {\nstruct State;\n}" in header
    assert "~PointerEventFactory();" in header
    assert "std::unique_ptr<stealth_coalescing::State> coalescing_state_;" in header

    build = (fidelity_tree / CORE_BUILD_REL).read_text()
    assert '"//ui/base/prediction",' in build


def test_input_coalescing_in_patch_ids():
    ids = apply_module._patch_ids()
    assert "input-coalescing" in ids
