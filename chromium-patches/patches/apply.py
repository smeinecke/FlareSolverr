#!/usr/bin/env python3
"""
Apply Chromium C++ patches for FlareSolverr stealth mode.

Run from /chromium/src:  python3 /chromium/patches/apply.py

Uses string replacement so patches survive line-number churn.
On failure, prints the relevant section of the target file so the
search string can be fixed without a full re-sync.
"""

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
from datetime import UTC, datetime

# Logical patch identifiers recorded in the build manifest. The runtime
# (utils._custom_chromium_has_patch) gates behavior on these IDs.
PATCH_IDS = [
    "webdriver-false",  # Patch 2: navigator.webdriver present, returns false
    "headless-product-name",  # Patch 6: HeadlessChrome -> Chrome (headless shell path)
    "native-ua",  # Patch 6b: suppress "Headless" token in unified UA path
    "visual-viewport",  # Patch 7: visualViewport == innerWidth/Height
    "navigator-languages",  # Patch 8: navigator.languages from --stealth-navigator-languages
    "renderer-switch-forwarding",  # Patch 9: forward --stealth-* switches to renderers
    "icu-locale",  # Patch 10: ICU default locale in renderers
    "no-media-devices",  # Patch 11: enumerateDevices() -> empty list
    "chromedriver-cdc-removal",  # Patch 12: remove window.cdc_* injection
    "input-timing",  # Patch 15: reshape CDP input-event timestamps (opt-in)
]


def _patch_ids() -> list[str]:
    """Effective patch IDs, adjusted for build variants."""
    ids = list(PATCH_IDS)
    if os.environ.get("FLARESOLVERR_WEBDRIVER_ABSENT_PROPERTY") == "1":
        # Patch 2 ablation variant: navigator.webdriver absent (undefined)
        # instead of present-but-false. The absent shape is a detection tell —
        # 'webdriver' in navigator === false is impossible on a real browser.
        ids[ids.index("webdriver-false")] = "webdriver-idl"
    return ids


def _sha256_file(path: pathlib.Path) -> str | None:
    try:
        h = hashlib.sha256()
        h.update(path.read_bytes())
        return h.hexdigest()
    except OSError:
        return None


def _read_chromium_version(src_root: pathlib.Path) -> str | None:
    version_file = src_root / "chrome" / "VERSION"
    try:
        parts = {}
        for line in version_file.read_text().splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                parts[key.strip()] = value.strip()
        return ".".join(parts[k] for k in ("MAJOR", "MINOR", "BUILD", "PATCH") if parts.get(k))
    except OSError:
        return None


def write_manifest(output_path: str) -> None:
    """Write a build-provenance manifest for the compiled stealth Chromium.

    Records the Chromium version/revision, apply.py and gn-args.txt hashes,
    the logical patch IDs applied, and binary hashes. The runtime reads this
    file (utils._custom_chromium_has_patch) to gate features that depend on
    specific patches.
    """
    src_root = pathlib.Path.cwd()
    # Hash the effective generated args.gn when the build tree exists —
    # provenance must reflect what was actually compiled, not the template.
    effective_gn_args = src_root / "out" / "Release" / "args.gn"
    gn_args = effective_gn_args if effective_gn_args.is_file() else pathlib.Path(__file__).resolve().parent.parent / "gn-args.txt"

    revision = None
    try:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src_root, capture_output=True, text=True, timeout=30, check=False).stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        pass

    binaries = {}
    for name in ("chrome", "chromedriver", "chrome_crashpad_handler"):
        digest = _sha256_file(src_root / "out" / "Release" / name)
        if digest:
            binaries[name] = digest

    manifest = {
        "buildTool": "chromium-patches/patches/apply.py",
        "applyScriptSha256": _sha256_file(pathlib.Path(__file__).resolve()),
        "gnArgsSha256": _sha256_file(gn_args),
        "gnArgsSource": str(gn_args),
        "chromiumVersion": _read_chromium_version(src_root),
        "chromiumRevision": revision,
        "patches": _patch_ids(),
        "binaries": binaries,
        "builtAt": datetime.now(UTC).isoformat(),
    }
    pathlib.Path(output_path).write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Wrote build manifest to {output_path}")


class PatchApplier:
    """Applies Chromium C++ patches and tracks touched files."""

    def __init__(self) -> None:
        self.errors = 0
        self.dry_run = False
        self.list_files_only = False
        self.patched_files: list[str] = []

    def _ctx(self, content: str, pattern: str, radius: int = 20) -> str:
        """Return up to `radius` lines of context around `pattern` in `content`."""
        lines = content.splitlines()
        # Find best matching line index
        best = -1
        best_score = 0
        for i, line in enumerate(lines):
            words = [w for w in re.split(r"\W+", pattern.lower()) if len(w) > 3]
            score = sum(1 for w in words if w in line.lower())
            if score > best_score:
                best_score, best = score, i
        if best < 0:
            best = 0
        lo = max(0, best - radius // 2)
        hi = min(len(lines), best + radius // 2)
        numbered = [f"{lo + i + 1:5}: {line}" for i, line in enumerate(lines[lo:hi])]
        return "\n".join(numbered)

    def patch(self, rel_path: str, old: str, new: str, description: str, fallbacks: "list[str] | None" = None, required: bool = True) -> None:
        if rel_path not in self.patched_files:
            self.patched_files.append(rel_path)
        if self.list_files_only:
            return

        p = pathlib.Path(rel_path)
        if not p.exists():
            if not required:
                print(f"  SKIP  {rel_path}  ({description} – file not found, optional)")
                return
            print(f"\nERROR [{description}]: file not found: {rel_path}", file=sys.stderr)
            self.errors += 1
            return

        content = p.read_text()
        # If the replacement is already present, the patch was applied previously
        if new in content:
            print(f"  SKIP  {rel_path}  ({description} – already patched)")
            return

        for candidate in [old] + (fallbacks or []):
            if candidate in content:
                if self.dry_run:
                    print(f"  WOULD_PATCH  {rel_path}  ({description})")
                else:
                    p.write_text(content.replace(candidate, new, 1))
                    print(f"  OK  {rel_path}  ({description})")
                return

        if not required:
            print(f"  SKIP  {rel_path}  ({description} – old string not found, optional)")
            return
        print(f"\nERROR [{description}]: target string not found in {rel_path}", file=sys.stderr)
        print(f"  Searched for: {old[:120]!r}", file=sys.stderr)
        print("  Nearest context in file:", file=sys.stderr)
        for line in self._ctx(content, old).splitlines():
            print(f"    {line}", file=sys.stderr)
        self.errors += 1

    def patch_regex(
        self,
        rel_path: str,
        pattern: str,
        replacement: str,
        description: str,
        flags: int = 0,
    ) -> None:
        """Apply a regex-based patch.

        Searches `rel_path` for `pattern` and replaces the first match with
        `replacement`.  If `replacement` is already present, skips.
        """
        if rel_path not in self.patched_files:
            self.patched_files.append(rel_path)
        if self.list_files_only:
            return

        p = pathlib.Path(rel_path)
        if not p.exists():
            print(f"\nERROR [{description}]: file not found: {rel_path}", file=sys.stderr)
            self.errors += 1
            return

        content = p.read_text()
        if replacement in content:
            print(f"  SKIP  {rel_path}  ({description} – already patched)")
            return

        m = re.search(pattern, content, flags)
        if m:
            if self.dry_run:
                print(f"  WOULD_PATCH  {rel_path}  ({description})")
            else:
                p.write_text(content[: m.start()] + replacement + content[m.end() :])
                print(f"  OK  {rel_path}  ({description})")
            return

        print(f"\nERROR [{description}]: regex not found in {rel_path}", file=sys.stderr)
        print(f"  Pattern: {pattern[:120]!r}", file=sys.stderr)
        print("  Nearest context in file:", file=sys.stderr)
        for line in self._ctx(content, pattern).splitlines():
            print(f"    {line}", file=sys.stderr)
        self.errors += 1

    def add_include(self, rel_path: str, new_include: str, after_patterns: "list[str] | None" = None) -> None:
        """Insert new_include if not already present.

        Tries each string in after_patterns as an insertion anchor.
        Falls back to inserting before the first #include "third_party/blink/ line,
        then after the last #include "base/ line, in that order.
        """
        if rel_path not in self.patched_files:
            self.patched_files.append(rel_path)
        if self.list_files_only:
            return

        p = pathlib.Path(rel_path)
        if not p.exists():
            print(f"\nERROR [add_include]: file not found: {rel_path}", file=sys.stderr)
            self.errors += 1
            return

        content = p.read_text()

        # Already present?
        if new_include in content:
            print(f"  SKIP {rel_path}  ({new_include!r} already present)")
            return

        # Try explicit anchors first
        for anchor in after_patterns or []:
            if anchor in content:
                if self.dry_run:
                    print(f"  WOULD_INSERT  {rel_path}  ({new_include!r})")
                else:
                    content = content.replace(anchor, anchor + "\n" + new_include, 1)
                    p.write_text(content)
                    print(f"  OK  {rel_path}  (inserted {new_include!r})")
                return

        # Fallback 1: before first #include "third_party/blink/
        m = re.search(r'^(#include "third_party/blink/)', content, re.MULTILINE)
        if m:
            if self.dry_run:
                print(f"  WOULD_INSERT  {rel_path}  ({new_include!r} before third_party/blink includes)")
            else:
                content = content[: m.start()] + new_include + "\n" + content[m.start() :]
                p.write_text(content)
                print(f"  OK  {rel_path}  (inserted {new_include!r} before third_party/blink includes)")
            return

        # Fallback 2: after the last #include "base/ line
        last_base = None
        for m in re.finditer(r'^#include "base/[^\n]+', content, re.MULTILINE):
            last_base = m

        if last_base:
            if self.dry_run:
                print(f"  WOULD_INSERT  {rel_path}  ({new_include!r} after last base include)")
            else:
                end = last_base.end()
                content = content[:end] + "\n" + new_include + content[end:]
                p.write_text(content)
                print(f"  OK  {rel_path}  (inserted {new_include!r} after last base include)")
            return

        print(f"\nERROR [add_include]: no insertion point found in {rel_path}", file=sys.stderr)
        print("  First 30 lines:", file=sys.stderr)
        for line in content.splitlines()[:30]:
            print(f"    {line}", file=sys.stderr)
        self.errors += 1

    def run_patches(self) -> None:
        # NOTE: Patch 1 (global --enable-trusted-synthetic-events) has been removed.
        # Forcing isTrusted=true for all script-dispatched events is detectable and
        # unnecessary: ChromeDriver CDP input events are already trusted by the
        # browser. Arbitrary synthetic events must report isTrusted=false.

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 2: navigator.webdriver → present, always false
        #
        # Default: navigator.webdriver is present but always returns false —
        # the exact shape of a stock non-automated browser. Measured on live
        # Cloudflare managed challenges (tempmailo.com, 2026-09-21): the
        # absent-property build was denied even with real human clicks on the
        # Turnstile checkbox, while this shape passes unaided on the same IP.
        #
        # Ablation variant: FLARESOLVERR_WEBDRIVER_ABSENT_PROPERTY=1 restores
        # the old behavior — gate the IDL attribute on the AutomationControlled
        # Blink runtime feature so the property is absent entirely when Chrome
        # is launched with --disable-blink-features=AutomationControlled.
        # ──────────────────────────────────────────────────────────────────────────────
        if os.environ.get("FLARESOLVERR_WEBDRIVER_ABSENT_PROPERTY") != "1":
            print("Patch 2: navigator.webdriver → false (property present, value false)")
            # The default leaves the IDL stock (property present), but the
            # file must still be listed so `apply.py --list-files` reverts a
            # previously applied IDL gate on rebuilds.
            self.patched_files.append(
                "third_party/blink/renderer/core/frame/navigator_automation_information.idl"
            )
            self.patch(
                "third_party/blink/renderer/core/frame/navigator.cc",
                (
                    "bool Navigator::webdriver() const {\n"
                    "  if (RuntimeEnabledFeatures::AutomationControlledEnabled())\n"
                    "    return true;\n"
                    "\n"
                    "  bool automation_enabled = false;\n"
                    "  probe::ApplyAutomationOverride(GetExecutionContext(), automation_enabled);\n"
                    "  return automation_enabled;\n"
                    "}"
                ),
                (
                    "bool Navigator::webdriver() const {\n"
                    "  // Build variant: always report false so the property is\n"
                    "  // present (stock non-automated shape) instead of absent.\n"
                    "  return false;\n"
                    "}"
                ),
                "navigator.webdriver always returns false",
            )
        else:
            print("Patch 2 variant (ablation): navigator.webdriver → undefined via [RuntimeEnabled=AutomationControlled]")

            # The ablation variant leaves navigator.cc stock, but the file must
            # still be listed so `apply.py --list-files` reverts a previously
            # applied webdriver-false patch on rebuilds.
            self.patched_files.append("third_party/blink/renderer/core/frame/navigator.cc")

            # Chrome 112+: navigator_automation_information.idl in core/frame/
            # The attribute already has [RuntimeEnabled=AutomationControlled] checked at
            # runtime via RuntimeEnabledFeatures. We add it at the IDL level so the Blink
            # bindings generator makes the property absent (not just false) when the
            # feature is disabled.
            self.patch(
                "third_party/blink/renderer/core/frame/navigator_automation_information.idl",
                "    readonly attribute boolean webdriver;",
                "    [RuntimeEnabled=AutomationControlled] readonly attribute boolean webdriver;",
                "gate webdriver on AutomationControlled runtime feature",
                fallbacks=[
                    # Old Patch 2 left the IDL as boolean? - normalise it first.
                    "    readonly attribute boolean? webdriver;",
                    # Older Chrome: modules/navigatorcontrolled/
                    "readonly attribute boolean webdriver;",
                ],
            )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 6: Remove "HeadlessChrome" product name token from UA string and
        # userAgentData brand lists - replace with plain "Chrome" so headless mode
        # is indistinguishable from a normal browser UA.
        # File: headless/lib/browser/headless_browser_impl.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 6: HeadlessChrome → Chrome in UA product name")

        self.patch(
            "headless/lib/browser/headless_browser_impl.cc",
            'const char kHeadlessProductName[] = "HeadlessChrome";',
            'const char kHeadlessProductName[] = "Chrome";',
            "rename HeadlessChrome product token to Chrome",
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 6b: Suppress the "Headless" product token in the unified Chrome
        # UA path (chrome --headless=new). The headless_browser_impl.cc patch
        # above only covers the legacy headless-shell implementation; unified
        # headless builds the UA in GetUserAgentInternal(), which prepends
        # "Headless" to the product token whenever the kHeadless switch is set.
        #
        # Gating on --stealth-native-ua keeps the patch runtime-ablatable:
        # without the switch the binary behaves exactly like stock Chromium.
        # This is required because the alternative --user-agent override
        # suppresses all high-entropy UA client hints (GetUserAgentMetadata
        # early-returns low-entropy data when a command-line UA is set).
        # File: components/embedder_support/user_agent_utils.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 6b: gate 'Headless' UA prepend on --stealth-native-ua")

        self.patch(
            "components/embedder_support/user_agent_utils.cc",
            '  if (base::CommandLine::ForCurrentProcess()->HasSwitch(kHeadless)) {\n    product.insert(0, "Headless");\n  }',
            (
                '  // With --stealth-native-ua, suppress the "Headless" product token\n'
                "  // so unified headless exposes the same UA as headed mode while\n"
                "  // high-entropy UA client hints remain available (unlike the\n"
                "  // --user-agent override, which blanks them).\n"
                "  if (base::CommandLine::ForCurrentProcess()->HasSwitch(kHeadless) &&\n"
                '      !base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-native-ua")) {\n'
                '    product.insert(0, "Headless");\n'
                "  }"
            ),
            "gate Headless UA prepend on stealth-native-ua switch",
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 7: VisualViewport width/height to match innerWidth/innerHeight
        # Prevents detection via visualViewport vs innerWidth/innerHeight mismatch.
        # The width()/height() methods return visible_size_; override to return
        # innerWidth/innerHeight when stealth flag is set.
        # File: third_party/blink/renderer/core/frame/visual_viewport.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 7: visualViewport width/height → innerWidth/innerHeight")

        self.add_include(
            "third_party/blink/renderer/core/frame/visual_viewport.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/check_op.h"',
                '#include "base/notreached.h"',
            ],
        )

        self.patch(
            "third_party/blink/renderer/core/frame/visual_viewport.cc",
            "double VisualViewport::Width() const {\n"
            "  DCHECK(IsActiveViewport());\n"
            "  if (Document* document = LocalMainFrame().GetDocument())\n"
            "    document->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
            "  return VisibleWidthCSSPx();\n"
            "}",
            (
                "double VisualViewport::Width() const {\n"
                "  // When stealth flag is set, return the layout viewport width to avoid\n"
                "  // visualViewport vs innerWidth coherence mismatch detection.\n"
                "  // Note: do NOT call window->innerWidth() here - that recurses back into\n"
                "  // VisualViewport::Width() via Page::GetVisualViewport().Width().\n"
                "  static const bool stealth_viewport =\n"
                '      base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-viewport-size");\n'
                "  if (stealth_viewport && LocalMainFrame().View()) {\n"
                "    return LocalMainFrame().View()->GetLayoutSize().width();\n"
                "  }\n"
                "  DCHECK(IsActiveViewport());\n"
                "  if (Document* document = LocalMainFrame().GetDocument())\n"
                "    document->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
                "  return VisibleWidthCSSPx();\n"
                "}"
            ),
            "visualViewport Width() returns layout viewport width with stealth flag",
        )

        self.patch(
            "third_party/blink/renderer/core/frame/visual_viewport.cc",
            "double VisualViewport::Height() const {\n"
            "  DCHECK(IsActiveViewport());\n"
            "  if (Document* document = LocalMainFrame().GetDocument())\n"
            "    document->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
            "  return VisibleHeightCSSPx();\n"
            "}",
            (
                "double VisualViewport::Height() const {\n"
                "  // When stealth flag is set, return the layout viewport height to avoid\n"
                "  // visualViewport vs innerHeight coherence mismatch detection.\n"
                "  // Note: do NOT call window->innerHeight() here - that recurses back into\n"
                "  // VisualViewport::Height() via Page::GetVisualViewport().Height().\n"
                "  static const bool stealth_viewport =\n"
                '      base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-viewport-size");\n'
                "  if (stealth_viewport && LocalMainFrame().View()) {\n"
                "    return LocalMainFrame().View()->GetLayoutSize().height();\n"
                "  }\n"
                "  DCHECK(IsActiveViewport());\n"
                "  if (Document* document = LocalMainFrame().GetDocument())\n"
                "    document->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
                "  return VisibleHeightCSSPx();\n"
                "}"
            ),
            "visualViewport Height() returns layout viewport height with stealth flag",
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 8: Navigator languages to use the value of --stealth-navigator-languages
        # Headless Chrome returns a single locale or [] which is detectable.
        # The switch value (comma-separated list) becomes the underlying language state
        # consumed by both navigator.language and navigator.languages, so Window,
        # DedicatedWorker and SharedWorker see the same list without realm-specific JS.
        # Falls back to ['en-US', 'en'] when the switch is present with no value.
        # File: third_party/blink/renderer/core/frame/navigator_language.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 8: navigator.languages reads --stealth-navigator-languages value")

        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_language.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/core/frame/navigator_language.h"',
                '#include "third_party/blink/renderer/core/frame/local_frame.h"',
            ],
        )

        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_language.cc",
            "#include <string_view>",
            after_patterns=[
                '#include "third_party/blink/renderer/core/frame/navigator_language.h"',
            ],
        )

        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_language.cc",
            '#include "base/containers/span.h"',
            after_patterns=[
                "#include <string_view>",
            ],
        )

        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_language.cc",
            '#include "base/strings/string_split.h"',
            after_patterns=[
                '#include "base/containers/span.h"',
            ],
        )

        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_language.cc",
            '#include "base/strings/string_util.h"',
            after_patterns=[
                '#include "base/strings/string_split.h"',
            ],
        )

        self.patch(
            "third_party/blink/renderer/core/frame/navigator_language.cc",
            "const Vector<String>& NavigatorLanguage::languages() {\n  EnsureUpdatedLanguage();\n  return languages_;\n}",
            (
                "const Vector<String>& NavigatorLanguage::languages() {\n"
                "  static const bool stealth_languages = base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
                '      "stealth-navigator-languages");\n'
                "  if (stealth_languages) {\n"
                "    languages_.clear();\n"
                "    std::string value = base::CommandLine::ForCurrentProcess()\n"
                '                            ->GetSwitchValueASCII("stealth-navigator-languages");\n'
                "    if (!value.empty()) {\n"
                "      for (const auto& token : base::SplitString(\n"
                '               value, ",", base::TRIM_WHITESPACE,\n'
                "               base::SPLIT_WANT_NONEMPTY)) {\n"
                "        languages_.push_back(\n"
                "            String::FromUtf8(base::as_byte_span(\n"
                "                std::string_view(token))));\n"
                "      }\n"
                "    }\n"
                "    if (languages_.empty()) {\n"
                '      languages_.push_back("en-US");\n'
                '      languages_.push_back("en");\n'
                "    }\n"
                "    return languages_;\n"
                "  }\n"
                "  EnsureUpdatedLanguage();\n"
                "  return languages_;\n"
                "}"
            ),
            "navigator.languages uses --stealth-navigator-languages switch value",
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 9: Forward stealth switches to renderer processes
        # File: content/browser/renderer_host/render_process_host_impl.cc
        # In Chromium 151 the command-line propagation uses the kSwitchNames array
        # inside PropagateBrowserCommandLineToRenderer; we add our custom switches
        # so they are copied to every renderer command line (with their values).
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 9: forward stealth switches to renderer process command line")

        # Primary target is the previously-patched block (keeps re-runs on a
        # dirty checkout idempotent); on a fresh tree the anchor is the
        # unmodified kWebRtcMaxCaptureFramerate line.
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            (
                "      // Forward custom stealth switches to renderer processes.\n"
                '      "stealth-navigator-languages",\n'
                '      "stealth-viewport-size",\n'
                '      "stealth-no-media-devices",\n'
                "\n"
                "      switches::kWebRtcMaxCaptureFramerate,"
            ),
            (
                "      // Forward custom stealth switches to renderer processes.\n"
                '      "stealth-native-ua",\n'
                '      "stealth-navigator-languages",\n'
                '      "stealth-viewport-size",\n'
                '      "stealth-no-media-devices",\n'
                "\n"
                "      switches::kWebRtcMaxCaptureFramerate,"
            ),
            "forward stealth switches to renderer process command line",
            fallbacks=[
                "      switches::kWebRtcMaxCaptureFramerate,",
            ],
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 10: Set ICU default locale from --stealth-navigator-languages in
        # every renderer process
        # The renderer's --lang switch is reset to the browser's application locale
        # in RenderProcessHostImpl::AppendRendererCommandLine, so relying on --lang
        # alone leaves Intl.* aligned with the OS locale in headless or non-matching
        # host locales.  We use the first token of --stealth-navigator-languages
        # (which matches the patched navigator.language) and fall back to --lang.
        # File: content/renderer/renderer_main.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 10: set ICU default locale from stealth-navigator-languages for all renderers")

        self.add_include(
            "content/renderer/renderer_main.cc",
            '#include "base/strings/string_split.h"',
            after_patterns=[
                '#include "base/i18n/rtl.h"',
            ],
        )

        self.patch(
            "content/renderer/renderer_main.cc",
            (
                "#if BUILDFLAG(IS_CHROMEOS)\n"
                "  // As the Zygote process starts up earlier than the browser process, it gets\n"
                "  // its own locale (at login time for Chrome OS). So we have to set the ICU\n"
                "  // default locale for the renderer process here.\n"
                "  // ICU locale will be used for fallback font selection, etc.\n"
                "  if (command_line.HasSwitch(switches::kLang)) {\n"
                "    const std::string locale =\n"
                "        command_line.GetSwitchValueASCII(switches::kLang);\n"
                "    std::optional<base::i18n::LanguageTag> lang_tag =\n"
                "        base::i18n::GetLanguageTagFromString(locale);\n"
                '    CHECK(lang_tag.has_value()) << "Invalid language tag: " << locale;\n'
                "    base::i18n::SetDefaultIcuLocale(base::i18n::DefaultIcuLocaleSetterKey(),\n"
                "                                    *lang_tag);\n"
                "  }\n"
                "\n"
                "  // When we start the renderer on ChromeOS if the system has core scheduling\n"
                "  // available we want to turn it on.\n"
                "  chromeos::system::EnableCoreSchedulingIfAvailable();\n"
                "#endif  // BUILDFLAG(IS_CHROMEOS)"
            ),
            (
                "  // Set the ICU default locale from the stealth-navigator-languages switch\n"
                "  // (or --lang as a fallback) in every renderer process. The renderer's\n"
                "  // --lang switch is reset to the browser application locale in\n"
                "  // RenderProcessHostImpl::AppendRendererCommandLine, so we use the first\n"
                "  // token of --stealth-navigator-languages to match the patched\n"
                "  // navigator.language.\n"
                '  if (command_line.HasSwitch("stealth-navigator-languages")) {\n'
                "    const std::string languages =\n"
                '        command_line.GetSwitchValueASCII("stealth-navigator-languages");\n'
                "    auto tokens = base::SplitString(\n"
                '        languages, ",", base::TRIM_WHITESPACE, base::SPLIT_WANT_NONEMPTY);\n'
                "    if (!tokens.empty()) {\n"
                "      std::optional<base::i18n::LanguageTag> lang_tag =\n"
                "          base::i18n::GetLanguageTagFromString(tokens.front());\n"
                "      if (lang_tag.has_value())\n"
                "        base::i18n::SetDefaultIcuLocale(\n"
                "            base::i18n::DefaultIcuLocaleSetterKey(), *lang_tag);\n"
                "    }\n"
                "  } else if (command_line.HasSwitch(switches::kLang)) {\n"
                "    const std::string locale =\n"
                "        command_line.GetSwitchValueASCII(switches::kLang);\n"
                "    std::optional<base::i18n::LanguageTag> lang_tag =\n"
                "        base::i18n::GetLanguageTagFromString(locale);\n"
                "    if (lang_tag.has_value())\n"
                "      base::i18n::SetDefaultIcuLocale(\n"
                "          base::i18n::DefaultIcuLocaleSetterKey(), *lang_tag);\n"
                "  }\n"
                "\n"
                "#if BUILDFLAG(IS_CHROMEOS)\n"
                "  // When we start the renderer on ChromeOS if the system has core scheduling\n"
                "  // available we want to turn it on.\n"
                "  chromeos::system::EnableCoreSchedulingIfAvailable();\n"
                "#endif  // BUILDFLAG(IS_CHROMEOS)"
            ),
            "set ICU default locale from stealth-navigator-languages in every renderer process",
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 11: --stealth-no-media-devices switch makes enumerateDevices()
        # return an empty list natively. Headless/container Chrome may expose a
        # small set of fake/default media devices that integrity probes flag as
        # non-native. Returning an empty list is less fingerprintable than JS
        # fabricating device objects and will let the JS shim in stealth.js be
        # removed once the custom build includes this patch.
        # File: third_party/blink/renderer/modules/mediastream/media_devices.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 11: --stealth-no-media-devices native enumerateDevices() empty list")

        self.add_include(
            "third_party/blink/renderer/modules/mediastream/media_devices.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/feature_list.h"',
            ],
        )

        self.patch(
            "third_party/blink/renderer/modules/mediastream/media_devices.cc",
            "  const auto promise = result_tracker->Promise();\n\n  SendLogMessage(base::StringPrintf(",
            "  const auto promise = result_tracker->Promise();\n"
            "\n"
            "  // When the --stealth-no-media-devices switch is set, skip the device\n"
            "  // enumeration and resolve with an empty list. This avoids integrity\n"
            "  // probes that flag container/headless default devices as non-native.\n"
            "  if (base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
            '      "stealth-no-media-devices")) {\n'
            "    result_tracker->Resolve(MediaDeviceInfoVector());\n"
            "    return promise;\n"
            "  }\n"
            "\n"
            "  SendLogMessage(base::StringPrintf(",
            "short-circuit enumerateDevices to empty list with --stealth-no-media-devices",
        )

        # ──────────────────────────────────────────────────────────────────────────────
        # Patch 12: Remove chromedriver CDC variable injection
        # ChromeDriver injects window.cdc_adoQpoasnfa76pfcZLmcfl_* aliases into
        # every page via Page.addScriptToEvaluateOnNewDocument / Runtime.evaluate.
        # These variables are a well-known automation fingerprint.
        # The injected JS files (execute_script.js, call_function.js, etc.) all
        # fall back to window.Promise / window.Array / ... when the CDC alias is
        # missing (window.cdc_... || window.X), so removing the injection is
        # safe for chromedriver runtime operation.
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 12: remove chromedriver CDC (window.cdc_*) injection")

        self.patch_regex(
            "chrome/test/chromedriver/chrome/devtools_client_impl.cc",
            r'std::string script =\s*"\(function \(\) \{"\s*(?:"window\.cdc_[^"]+;"\s*)*"\}\) \(\);"\s*;',
            'std::string script =\n        "(function () {})();";',
            "remove CDC alias injection from chromedriver SetUpDevTools",
        )

        self._patch_input_timing()

    def _patch_input_timing(self) -> None:
        # ------------------------------------------------------------------
        # Patch 15 (opt-in experimental): reshape CDP input-event timestamps
        # to match OS-level input.
        #
        # Evidence (measured, same binary, three input arms): OS-level input
        # timestamps are millisecond-quantized (every event clusters at a
        # single timeStamp modulo-1ms value in the DOM) and aged 1.5-17.8ms
        # when handlers run. CDP-synthesized input carries continuous
        # microsecond precision generated at dispatch time (uniform modulo
        # spread) and aging of only 0.2-0.9ms. The distributions do not
        # overlap, so a behavioral collector can classify CDP input from a
        # handful of events.
        #
        # Model: age the event by a random amount drawn from the measured
        # OS-input distribution (tight 1.2-2.2ms base pipeline delay, plus a
        # ~30% scheduler-delay tail of 2-15ms), THEN truncate to whole
        # milliseconds so the quantization of real input is reproduced (the
        # quantization noise folds into the aging variance). Monotonicity is
        # clamped: real input streams are non-decreasing. Input dispatch is
        # confined to the browser UI thread, so the function-local static is
        # sequence-safe; cross-target coupling only ever reduces aging toward
        # monotonicity, never creates future timestamps. Explicit client
        # timestamps bypass the reshape entirely.
        # ------------------------------------------------------------------
        print("Patch 15: reshape CDP input-event timestamps with --stealth-input-timing")

        self.add_include(
            "content/browser/devtools/protocol/input_handler.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/check.h"',
            ],
        )
        self.add_include(
            "content/browser/devtools/protocol/input_handler.cc",
            '#include "base/rand_util.h"',
            after_patterns=[
                '#include "base/rand_util.h"',  # pragma: allowlist secret
                '#include "base/memory/raw_ptr.h"',
            ],
        )

        self.patch(
            "content/browser/devtools/protocol/input_handler.cc",
            (
                "  if (!timestamp.has_value()) {\n"
                "    return base::TimeTicks::Now();\n"
                "  }"
            ),
            (
                "  if (!timestamp.has_value()) {\n"
                "    static const bool stealth_input_timing =\n"
                "        base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
                '            "stealth-input-timing");\n'
                "    base::TimeTicks now = base::TimeTicks::Now();\n"
                "    if (!stealth_input_timing) {\n"
                "      return now;\n"
                "    }\n"
                "    // Age first, then quantize, so the millisecond quantization\n"
                "    // of real OS input survives. Aging model measured against\n"
                "    // X11 input: tight base pipeline delay plus scheduler tail.\n"
                "    double age_ms = 1.2 + base::RandDouble() * 1.0;\n"
                "    if (base::RandDouble() < 0.3) {\n"
                "      age_ms += 2.0 + base::RandDouble() * 13.0;\n"
                "    }\n"
                "    base::TimeTicks aged = now - base::Milliseconds(age_ms);\n"
                "    base::TimeTicks quantized =\n"
                "        base::TimeTicks() +\n"
                "        base::Milliseconds(aged.since_origin().InMilliseconds());\n"
                "    // Input dispatch is confined to the browser UI thread, so\n"
                "    // this static is sequence-local. Real input streams are\n"
                "    // non-decreasing; clamping only ever reduces aging toward\n"
                "    // monotonicity and never creates future timestamps.\n"
                "    static base::TimeTicks last_emitted;\n"
                "    if (quantized < last_emitted) {\n"
                "      quantized = last_emitted;\n"
                "    }\n"
                "    last_emitted = quantized;\n"
                "    return quantized;\n"
                "  }"
            ),
            "reshape CDP input-event timestamps with --stealth-input-timing",
        )


    def get_patched_files(self) -> list[str]:
        """Return the deduplicated list of files that are touched by patches."""
        return list(dict.fromkeys(self.patched_files))

    def print_patched_files(self) -> None:
        """Print the list of patched files, one per line."""
        for f in self.get_patched_files():
            print(f)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Apply Chromium C++ patches")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be patched without writing")
    parser.add_argument("--list-files", action="store_true", help="Print the list of files touched by patches and exit")
    parser.add_argument("--print-patch-ids", action="store_true", help="Print the logical patch IDs and exit")
    parser.add_argument("--write-manifest", metavar="PATH", help="Write a build-provenance manifest JSON to PATH and exit")
    args = parser.parse_args()

    if args.print_patch_ids:
        for patch_id in _patch_ids():
            print(patch_id)
        sys.exit(0)

    if args.write_manifest:
        write_manifest(args.write_manifest)
        sys.exit(0)

    applier = PatchApplier()
    if args.list_files:
        applier.list_files_only = True
        import io

        _old_stdout = sys.stdout
        sys.stdout = io.StringIO()
        applier.run_patches()
        sys.stdout = _old_stdout
        applier.print_patched_files()
        sys.exit(0)

    if args.dry_run:
        applier.dry_run = True
        print("*** DRY RUN - no files will be modified ***\n")

    applier.run_patches()

    if applier.errors:
        print(f"\n{applier.errors} patch(es) failed - see errors above.", file=sys.stderr)
        sys.exit(1)

    if applier.dry_run:
        print("No files modified (dry run).")
    else:
        print("\nAll patches applied successfully.")
