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
    "input-timing",  # Patch 15: CDP input timestamp perturbation (opt-in)
    "input-fidelity",  # Patch 16: input fidelity fixes (opt-in)
    "input-coalescing",  # Patch 22: stateful coalesced-event virtualization (opt-in, issue #280)
    "storage-quota",  # Patch 17: storage quota normalization (opt-in)
    "screen-avail",  # Patch 18: screen.availWidth/availHeight work-area override
    "net-timing",  # Patch 19: resource-timing DNS synthesis (opt-in)
    "screen-geometry",  # Patch 20: screen geometry coherence (issue #200)
    "fingerprint-noise",  # Patch 21: deterministic seeded readback noise (issue #204)
    "google-brand",  # Patch 23: emit branded Google Chrome userAgentData/sec-ch-ua brand entry
    "gpu-identity",  # Patch 24: SwiftShader presents NVIDIA RTX 3060 PCI identity
]


def _patch_ids() -> list[str]:
    """Effective patch IDs, adjusted for build variants."""
    ids = list(PATCH_IDS)
    # Construction-version marker: this apply.py generates the content-aware
    # v2 noise (issue #204). v1 binaries carry only "fingerprint-noise"; the
    # integration harness gates v2-strict assertions on the v2 marker so
    # pre-refresh production binaries skip instead of failing.
    ids.append("fingerprint-noise-v2")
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
        # Generated (untracked) files created wholesale by the patchset.
        # They are deliberately NOT part of patched_files: the build
        # workflow reverts those with `git checkout --`, which fails for
        # untracked paths and would break the whole revert batch. Generated
        # files are cleaned with `rm -f` instead (--list-generated-files).
        self.generated_files: list[str] = []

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

    def write_file(self, rel_path: str, content: str, description: str) -> None:
        """Create a generated source file with deterministic content.

        Idempotent: rewriting identical content is a no-op. The path is
        tracked in generated_files so the build workflow can remove it with
        `rm -f` when rolling back to a patchset revision that does not
        generate it (git checkout cannot revert untracked files).
        """
        if rel_path not in self.generated_files:
            self.generated_files.append(rel_path)
        if self.list_files_only:
            return

        p = pathlib.Path(rel_path)
        if p.exists() and p.read_text() == content:
            print(f"  SKIP  {rel_path}  ({description} - already up to date)")
            return
        if self.dry_run:
            print(f"  WOULD_WRITE  {rel_path}  ({description})")
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        print(f"  OK  {rel_path}  ({description})")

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
            self.patched_files.append("third_party/blink/renderer/core/frame/navigator_automation_information.idl")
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
        # Patch 23: Emit the branded "Google Chrome" userAgentData/sec-ch-ua
        # brand entry even in chromium-branding builds. Upstream gates the
        # brand on #if !BUILDFLAG(CHROMIUM_BRANDING), so vanilla builds ship
        # brand lists containing only the grease entry + "Chromium" - a
        # minority-browser shape that is trivially distinguishable from stock
        # Google Chrome at the network layer before any JavaScript runs.
        # The grease generation, brand ordering shuffle and version selection
        # in GenerateBrandVersionList are seeded purely by the major version
        # and identical between branded and vanilla builds, so supplying the
        # branded product name reproduces stock Chrome's brand list exactly.
        # Covers both the low-entropy major-version list and the high-entropy
        # full-version list because both flow through GetUserAgentBrandList.
        # Gated on --stealth-google-brand so the shape stays runtime-ablatable.
        # File: components/embedder_support/user_agent_utils.cc
        # ──────────────────────────────────────────────────────────────────────────────
        print("Patch 23: gate Google Chrome brand entry on --stealth-google-brand")

        self.patch(
            "components/embedder_support/user_agent_utils.cc",
            (
                "  std::optional<std::string> brand;\n"
                "#if !BUILDFLAG(CHROMIUM_BRANDING)\n"
                "  brand = version_info::GetProductName();\n"
                "#endif\n"
            ),
            (
                "  std::optional<std::string> brand;\n"
                "#if !BUILDFLAG(CHROMIUM_BRANDING)\n"
                "  brand = version_info::GetProductName();\n"
                "#endif\n"
                "  // With --stealth-google-brand, emit the branded Google Chrome\n"
                "  // brand entry even in chromium-branding builds. The shuffle\n"
                "  // and grease in GenerateBrandVersionList are seeded by the\n"
                "  // major version and identical across build brandings, so the\n"
                "  // result matches stock Google Chrome's brand list exactly.\n"
                '  if (base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-google-brand")) {\n'
                '    brand = "Google Chrome";\n'
                "  }\n"
            ),
            "gate Google Chrome brand entry on stealth-google-brand switch",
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

        self.add_include(
            "third_party/blink/renderer/core/frame/visual_viewport.cc",
            '#include "third_party/blink/renderer/core/layout/layout_view.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/core/frame/visual_viewport.h"',
            ],
        )
        self.add_include(
            "third_party/blink/renderer/core/frame/visual_viewport.cc",
            '#include "third_party/blink/renderer/core/layout/adjust_for_absolute_zoom.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/core/layout/layout_view.h"',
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
                "  // When stealth flag is set, report the layout viewport width inside\n"
                "  // scrollbars - the exact primitive documentElement.clientWidth uses\n"
                "  // (LayoutView::GetLayoutSize(kExcludeScrollbars)), so visualViewport\n"
                "  // stays coherent with clientWidth in every scrollbar shape. Classic\n"
                "  // scrollbars deduct on real desktop browsers, and visualViewport must\n"
                "  // deduct equally; pinning the un-deducted frame size contradicted\n"
                "  // clientWidth by the scrollbar thickness on every scrolled page.\n"
                "  // Note: do NOT call window->innerWidth() here - that recurses back into\n"
                "  // VisualViewport::Width() via Page::GetVisualViewport().Width().\n"
                "  static const bool stealth_viewport =\n"
                '      base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-viewport-size");\n'
                "  if (stealth_viewport) {\n"
                "    if (Document* stealth_doc = LocalMainFrame().GetDocument()) {\n"
                "      stealth_doc->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
                "      if (LayoutView* stealth_layout_view = stealth_doc->GetLayoutView()) {\n"
                "        return AdjustForAbsoluteZoom::AdjustInt(\n"
                "            stealth_layout_view->GetLayoutSize(kExcludeScrollbars).width(),\n"
                "            stealth_layout_view->Style());\n"
                "      }\n"
                "    }\n"
                "  }\n"
                "  DCHECK(IsActiveViewport());\n"
                "  if (Document* document = LocalMainFrame().GetDocument())\n"
                "    document->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
                "  return VisibleWidthCSSPx();\n"
                "}"
            ),
            "visualViewport Width() returns scrollbar-excluding layout width with stealth flag",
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
                "  // When stealth flag is set, report the layout viewport height inside\n"
                "  // scrollbars - the exact primitive documentElement.clientHeight uses.\n"
                "  // See Width() above for the coherence rationale.\n"
                "  // Note: do NOT call window->innerHeight() here - that recurses back into\n"
                "  // VisualViewport::Height() via Page::GetVisualViewport().Height().\n"
                "  static const bool stealth_viewport =\n"
                '      base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-viewport-size");\n'
                "  if (stealth_viewport) {\n"
                "    if (Document* stealth_doc = LocalMainFrame().GetDocument()) {\n"
                "      stealth_doc->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
                "      if (LayoutView* stealth_layout_view = stealth_doc->GetLayoutView()) {\n"
                "        return AdjustForAbsoluteZoom::AdjustInt(\n"
                "            stealth_layout_view->GetLayoutSize(kExcludeScrollbars).height(),\n"
                "            stealth_layout_view->Style());\n"
                "      }\n"
                "    }\n"
                "  }\n"
                "  DCHECK(IsActiveViewport());\n"
                "  if (Document* document = LocalMainFrame().GetDocument())\n"
                "    document->UpdateStyleAndLayout(DocumentUpdateReason::kJavaScript);\n"
                "  return VisibleHeightCSSPx();\n"
                "}"
            ),
            "visualViewport Height() returns scrollbar-excluding layout height with stealth flag",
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
        self._patch_input_fidelity()
        self._patch_input_coalescing()
        self._patch_storage_quota()
        self._patch_screen_avail()
        self._patch_net_timing()
        self._patch_screen_geometry()
        self._patch_fingerprint_noise()
        self._patch_gpu_identity()

    def _patch_gpu_identity(self) -> None:
        # ──────────────────────────────────────────────────────────────────────────
        # Patch 24: give SwiftShader a real GPU's PCI identity at the Vulkan layer.
        #
        # Motivation (GPU_FINGERPRINTING.md): Cloudflare's production challenge
        # sensor calls navigator.gpu.requestAdapter() (verified live - the call
        # comes from the canonical /cdn-cgi/challenge-platform page context,
        # i.e. one implementation on every CF site; Iphey, CreepJS,
        # FingerprintJS Pro and the Vastel sites do the same or deeper). The
        # adapter we expose reports info.vendor "google" /
        # info.architecture "swiftshader", and the WebGL unmasked renderer is
        # "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)
        # (0x0000C0DE)), SwiftShader driver)" - a triple hit on CF's documented
        # software-renderer blocklist.
        #
        # Every one of those values descends from the PCI identity constants in
        # third_party/swiftshader/src/Vulkan/VkConfig.hpp plus the device/driver
        # property fills in VkPhysicalDevice.cpp. ANGLE composes GL_RENDERER
        # from them (vendor name, "Vulkan <apiVersion> (<deviceName>
        # (0x<deviceID>))" description, "<driverName>-<driverVersion>" suffix,
        # NVIDIA-specific version bit unpacking) and Dawn resolves
        # GPUAdapterInfo from the same vendorID/deviceID pair via
        # dawn/gpu_info.json (0x10DE/0x25xx -> vendor "nvidia", arch "Ampere").
        # Patching the source values once therefore produces genuinely coherent
        # WebGL + WebGPU identities in every context (page, iframe, worker) -
        # no JS surface is touched, so nothing is introspectable.
        #
        # The profile is a real-captured NVIDIA/RTX-3060-on-Linux identity
        # (Chrome gpu dump reference: "ANGLE (NVIDIA, Vulkan 1.3.260 (NVIDIA
        # NVIDIA GeForce RTX 3060 Laptop GPU (0x00002520)), NVIDIA-545.29.6.0)").
        # 0x2503 is the desktop RTX 3060 (GA106); Dawn masks deviceID with
        # 0xFFFFFF00 -> 0x2500 -> architecture "Ampere".
        #
        # Dawn classifies adapters as fallback/SwiftShader purely by
        # IsGoogleSwiftshader(vendorID, deviceID), and mAdapterType::CPU comes
        # from VK_PHYSICAL_DEVICE_TYPE_CPU - both corrected here so the adapter
        # reads as an ordinary discrete GPU through Chrome's own machinery.
        # ──────────────────────────────────────────────────────────────────────────
        print("Patch 24: SwiftShader -> NVIDIA RTX 3060 identity (Vulkan layer)")

        vk_config = "third_party/swiftshader/src/Vulkan/VkConfig.hpp"

        self.patch(
            vk_config,
            '#define SWIFTSHADER_DEVICE_NAME "SwiftShader Device"',
            '#define SWIFTSHADER_DEVICE_NAME "NVIDIA GeForce RTX 3060"',
            "SwiftShader device name -> NVIDIA RTX 3060",
        )

        # deviceUUID/driverUUID (VkPhysicalDeviceIDProperties) - never a
        # self-identifying ASCII blob.
        self.patch(
            vk_config,
            '#define SWIFTSHADER_UUID "SwiftShaderUUID"',
            '#define SWIFTSHADER_UUID "\\x96\\x2a\\x4f\\x1b\\x8e\\x3c\\x4d\\xa2'
            '\\x9f\\x71\\x5c\\xd8\\x0e\\x6b\\x2f\\x49"',
            "SwiftShader pipeline cache UUID -> opaque bytes",
        )

        # NVIDIA reports Vulkan 1.3.x patch versions (real capture: 1.3.260).
        # VK_API_VERSION_1_3 encodes 1.3.0, which mismatches a mid-cycle
        # driver; advertise the captured value instead.
        self.patch(
            vk_config,
            "constexpr uint32_t API_VERSION = VK_API_VERSION_1_3;",
            "constexpr uint32_t API_VERSION = VK_MAKE_API_VERSION(0, 1, 3, 260);",
            "Vulkan apiVersion 1.3.0 -> 1.3.260 (real NVIDIA capture)",
        )

        # NVIDIA encodes driverVersion as major<<22 | minor<<14 |
        # subminor<<6 | patch (ANGLE's ANGLE_VK_VERSION_*_NVIDIA macros decode
        # it into e.g. "545.29.6.0"). 545.29.06 is a real, attested Linux
        # driver version from the capture above.
        self.patch(
            vk_config,
            "constexpr uint32_t DRIVER_VERSION = VK_MAKE_VERSION(MAJOR_VERSION, MINOR_VERSION, PATCH_VERSION);",
            "constexpr uint32_t DRIVER_VERSION = ((545u << 22) | (29u << 14) | (6u << 6) | 0u);  // NVIDIA-packed 545.29.6.0",
            "driverVersion -> NVIDIA-encoded 545.29.6.0",
        )

        self.patch(
            vk_config,
            "constexpr uint32_t VENDOR_ID = 0x1AE0;",
            "constexpr uint32_t VENDOR_ID = 0x10DE;  // NVIDIA",
            "Vulkan vendorID 0x1AE0 (Google) -> 0x10DE (NVIDIA)",
        )

        self.patch(
            vk_config,
            "constexpr uint32_t DEVICE_ID = 0xC0DE;",
            "constexpr uint32_t DEVICE_ID = 0x2503;  // RTX 3060 (GA106)",
            "Vulkan deviceID 0xC0DE -> 0x2503 (RTX 3060)",
        )

        vk_phys = "third_party/swiftshader/src/Vulkan/VkPhysicalDevice.cpp"

        # VK_PHYSICAL_DEVICE_TYPE_CPU is itself a fingerprint and feeds Dawn's
        # wgpu::AdapterType::CPU - a discrete GPU is the coherent claim.
        # NB: SwiftShader sources are tab-indented.
        self.patch(
            vk_phys,
            "\t\t\tVK_PHYSICAL_DEVICE_TYPE_CPU,  // deviceType",
            "\t\t\tVK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU,  // deviceType",
            "Vulkan deviceType CPU -> discrete GPU",
        )

        # The Reactor backend suffix " (Subzero)" leaks the JIT backend into
        # every renderer string downstream.
        self.patch(
            vk_phys,
            (
                "\t\tsnprintf(properties.deviceName, VK_MAX_PHYSICAL_DEVICE_NAME_SIZE,\n"
                '\t\t         "%s (%s)", SWIFTSHADER_DEVICE_NAME, rr::Caps::backendName().c_str());'
            ),
            (
                "\t\tsnprintf(properties.deviceName, VK_MAX_PHYSICAL_DEVICE_NAME_SIZE,\n"
                '\t\t         "%s", SWIFTSHADER_DEVICE_NAME);'
            ),
            "drop '(Subzero)' Reactor backend suffix from deviceName",
        )

        # VK_KHR_driver_properties / Vulkan-1.2 core driver identity: ANGLE's
        # "<driverName>-<version>" renderer suffix and Dawn's driver
        # description both read these fields.
        self.patch(
            vk_phys,
            (
                "\tproperties->driverID = VK_DRIVER_ID_GOOGLE_SWIFTSHADER_KHR;\n"
                '\tstrcpy(properties->driverName, "SwiftShader driver");\n'
                '\tstrcpy(properties->driverInfo, "");\n'
                "\tproperties->conformanceVersion = { 1, 3, 3, 1 };"
            ),
            (
                "\tproperties->driverID = VK_DRIVER_ID_NVIDIA_PROPRIETARY_KHR;\n"
                '\tstrcpy(properties->driverName, "NVIDIA");\n'
                '\tstrcpy(properties->driverInfo, "545.29.06");\n'
                "\tproperties->conformanceVersion = { 1, 3, 7, 1 };"
            ),
            "Vulkan driver identity -> NVIDIA proprietary 545.29.06",
        )

    def _patch_input_timing(self) -> None:
        # ------------------------------------------------------------------
        # Patch 15 (opt-in): reproduce the reference binary's CDP input
        # timestamp perturbation.
        #
        # Binary evidence (reference Chromium 146.0.7680.177 build, function
        # content::protocol::(anonymous namespace)::GetEventTimeTicks at
        # 0x5ff7cf0): when fingerprinting is active and the CDP client did not
        # provide an explicit timestamp, the browser takes the live monotonic
        # clock and ADDS a deterministic 0-2999 microsecond offset. The value
        # is a pure function of the clock value: fold the high and low 32-bit
        # halves with xor, advance the Numerical Recipes LCG once, and reduce
        # modulo 3000. There is deliberately no millisecond quantization,
        # aging-to-the-past, or monotonicity clamp. In particular events can
        # carry timestamps slightly in the future and adjacent events can be
        # non-monotonic, both of which are observable in the original binary.
        # Exactness matters more than intuitive cleanup here.
        # ------------------------------------------------------------------
        print("Patch 15: reproduce reference CDP input timestamp perturbation with --stealth-input-timing")

        self.add_include(
            "content/browser/devtools/protocol/input_handler.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/check.h"',
            ],
        )
        self.add_include(
            "content/browser/devtools/protocol/input_handler.cc",
            '#include "base/time/time_override.h"',
            after_patterns=[
                '#include "base/time/time_override.h"',
                '#include "base/task/single_thread_task_runner.h"',
            ],
        )
        self.patch(
            "content/browser/devtools/protocol/input_handler.cc",
            ("  if (!timestamp.has_value()) {\n    return base::TimeTicks::Now();\n  }"),
            (
                "  if (!timestamp.has_value()) {\n"
                "    static const bool stealth_input_timing =\n"
                "        base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
                '            "stealth-input-timing");\n'
                "    const base::LiveTicks live_now =\n"
                "        base::subtle::LiveTicksNowIgnoringOverride();\n"
                "    const int64_t now_us = live_now.since_origin().InMicroseconds();\n"
                "    if (!stealth_input_timing) {\n"
                "      return base::TimeTicks() + base::Microseconds(now_us);\n"
                "    }\n"
                "    // Exact reference timing perturbation, recovered from\n"
                "    // GetEventTimeTicks: fold the timestamp halves, advance\n"
                "    // this LCG once, then add a positive sub-3ms offset. Do\n"
                "    // not quantize or clamp; the original intentionally\n"
                "    // permits future and non-monotonic adjacent timestamps.\n"
                "    const uint64_t ticks = static_cast<uint64_t>(now_us);\n"
                "    uint32_t x = static_cast<uint32_t>(ticks) ^\n"
                "                 static_cast<uint32_t>(ticks >> 32);\n"
                "    x = x * 1664525u + 1013904223u;\n"
                "    return base::TimeTicks() +\n"
                "        base::Microseconds(now_us + static_cast<int64_t>(x % 3000u));\n"
                "  }"
            ),
            "reproduce reference CDP input timestamp perturbation with --stealth-input-timing",
        )

    def _patch_input_fidelity(self) -> None:
        # ------------------------------------------------------------------
        # Patch 16 (opt-in): input fidelity fixes reproducing the reference
        # binary's CDP input construction, gated on --stealth-input-fidelity.
        #
        # Binary evidence (reference proprietary Chromium build): three
        # separate input-construction patches confirmed dynamically.
        # (a) Mouse events carry force=quiet-NaN ("pressure unsupported"),
        #     so blink derives realistic pressure (0.5 pressed / 0 released)
        #     instead of the exactly-zero pressure stock CDP input produces
        #     and real hardware never generates.
        # (b) Keyboard events without an explicit CDP code get a US-layout
        #     DOM code synthesized, so key='Enter' exposes code='Enter'
        #     instead of the empty string real keyboards never produce.
        # (c) The kFromDebugger modifier bit stock Chromium ORs into every
        #     CDP-dispatched event is masked at the renderer boundary in
        #     blink::PointerEventFactory::Create. NOTE: no renderer-side
        #     consumer of this bit exists in stock Chromium, so the strip
        #     is behavioral binary-parity with the reference rather than a
        #     measured-effect change; the bit must NOT be stripped at
        #     injection time because browser-process plumbing (InputEventAck
        #     handling, aura event routing) depends on it.
        # Explicit client-provided force/code values always pass through.
        # ------------------------------------------------------------------
        print("Patch 16: input fidelity fixes with --stealth-input-fidelity")

        # Forward the switch to renderer processes (needed for part c).
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            ('      "stealth-no-media-devices",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            ('      "stealth-no-media-devices",\n      "stealth-input-fidelity",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            "forward stealth-input-fidelity to renderer process command line",
        )

        # Part (a): mouse pressure normalization.
        self.patch(
            "content/browser/devtools/protocol/input_handler.cc",
            ('  mouse_event->pointer_type = GetPointerType(pointer_type.value_or(""));\n  mouse_event->force = force.value_or(0);'),
            (
                '  mouse_event->pointer_type = GetPointerType(pointer_type.value_or(""));\n'
                "  mouse_event->force = force.value_or(0);\n"
                "  {\n"
                "    static const bool stealth_input_fidelity =\n"
                "        base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
                '            "stealth-input-fidelity");\n'
                "    // Reference input construction: a real mouse reports no\n"
                "    // pressure channel, so force is quiet NaN and blink\n"
                "    // derives pressure from button state. Stock CDP input\n"
                "    // zeroes it, yielding pressure exactly 0 on click.\n"
                "    if (stealth_input_fidelity && !force.has_value()) {\n"
                "      mouse_event->force = std::numeric_limits<float>::quiet_NaN();\n"
                "    }\n"
                "  }"
            ),
            "mouse force quiet-NaN with --stealth-input-fidelity",
        )

        # Part (b): DOM code synthesis for keyboard events.
        self.add_include(
            "content/browser/devtools/protocol/input_handler.cc",
            '#include "ui/events/keycodes/keyboard_code_conversion.h"',
            after_patterns=[
                '#include "ui/events/keycodes/keyboard_code_conversion.h"',
                '#include "ui/events/keycodes/dom/keycode_converter.h"',
            ],
        )
        self.patch(
            "content/browser/devtools/protocol/input_handler.cc",
            ("  if (key.has_value()) {\n    event.dom_key =\n        static_cast<int>(ui::KeycodeConverter::KeyStringToDomKey(key.value()));\n  }\n"),
            (
                "  if (key.has_value()) {\n"
                "    event.dom_key =\n"
                "        static_cast<int>(ui::KeycodeConverter::KeyStringToDomKey(key.value()));\n"
                "  }\n"
                "  {\n"
                "    static const bool stealth_input_fidelity =\n"
                "        base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
                '            "stealth-input-fidelity");\n'
                "    // Reference input construction: physical keyboards always\n"
                "    // produce a DOM code. When the CDP client omits it,\n"
                "    // synthesize the US-layout code from the key. Explicit\n"
                "    // client-provided code values always win. Unlike the\n"
                "    // reference (text-absent path only) this applies to all\n"
                "    // keys, matching real hardware for text-producing keys.\n"
                "    if (stealth_input_fidelity && !code.has_value() &&\n"
                "        key.has_value()) {\n"
                "      event.dom_code = static_cast<int>(\n"
                "          ui::UsLayoutDomKeyToDomCode(\n"
                "              static_cast<ui::DomKey>(event.dom_key)));\n"
                "    }\n"
                "  }\n"
            ),
            "synthesize DOM code with --stealth-input-fidelity",
        )

        # Part (c): strip kFromDebugger at the renderer boundary.
        self.add_include(
            "third_party/blink/renderer/core/events/pointer_event_factory.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/command_line.h"',
                '#include "base/notreached.h"',
            ],
        )
        self.patch(
            "third_party/blink/renderer/core/events/pointer_event_factory.cc",
            (
                "  UIEventWithKeyState::SetFromWebInputEventModifiers(\n"
                "      pointer_event_init,\n"
                "      static_cast<WebInputEvent::Modifiers>(web_pointer_event.GetModifiers()));"
            ),
            (
                "  {\n"
                "    static const bool stealth_input_fidelity =\n"
                "        base::CommandLine::ForCurrentProcess()->HasSwitch(\n"
                '            "stealth-input-fidelity");\n'
                "    // Reference renderer-boundary strip: CDP-dispatched input\n"
                "    // carries WebInputEvent::kFromDebugger (bit 23). Mask it\n"
                "    // here so DOM-visible events are indistinguishable from\n"
                "    // OS-originated input for any logic keyed on that bit.\n"
                "    int effective_modifiers = web_pointer_event.GetModifiers();\n"
                "    if (stealth_input_fidelity) {\n"
                "      effective_modifiers &= ~WebInputEvent::kFromDebugger;\n"
                "    }\n"
                "    UIEventWithKeyState::SetFromWebInputEventModifiers(\n"
                "        pointer_event_init,\n"
                "        static_cast<WebInputEvent::Modifiers>(effective_modifiers));\n"
                "  }"
            ),
            "mask kFromDebugger in PointerEventFactory::Create with --stealth-input-fidelity",
        )

    def _patch_input_coalescing(self) -> None:
        # ------------------------------------------------------------------
        # Patch 22 (opt-in): stateful coalesced-event virtualization for
        # CDP-dispatched pointer input (issue #280), gated on
        # --stealth-input-coalescing.
        #
        # Stock CDP input always yields getCoalescedEvents().length == 1 and a
        # singleton predicted-event list because one-at-a-time dispatch never
        # feeds Chromium's real frame-aligned coalescing queue. The v2 model
        # keeps a virtual hardware stream per PointerEventFactory: the profile
        # carries a 125/250/500/1000Hz polling rate, a per-stream polling-grid
        # phase derives batch counts from the measured dispatch gap, parent and
        # coalesced timestamps stay on the document-relative integer-ms grid,
        # and interior positions are integer-rounded like Linux input at DSF=1.
        # The virtual samples feed a real ui::KalmanPredictor to produce the
        # fractional predicted-event list real hardware exposes. Long gaps and
        # non-move events reset the stream instead of pretending every missed
        # frame dispatched.
        # ------------------------------------------------------------------
        print("Patch 22: stateful coalesced-event virtualization with --stealth-input-coalescing")

        # Forward both switches to renderer processes (the factory lives in
        # blink, renderer-side).
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            # Insert between no-media-devices and input-fidelity: no other
            # forwarding needle spans that adjacency, while needles downstream
            # (storage-quota, profile-seed) DO depend on input-fidelity
            # staying adjacent to the blank line before the switches entry.
            ('      "stealth-no-media-devices",\n      "stealth-input-fidelity",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            ('      "stealth-no-media-devices",\n      "stealth-input-coalescing",\n      "stealth-mouse-poll-rate",\n      "stealth-input-fidelity",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            "forward stealth-input-coalescing and stealth-mouse-poll-rate to renderer process command line",
        )

        # Generated helper header (same mechanism as stealth_noise.h).
        header_path = "third_party/blink/renderer/platform/stealth_coalescing.h"
        header_content = open(
            pathlib.Path(__file__).parent / "stealth_coalescing.h"
        ).read()
        self.write_file(header_path, header_content, "generate stealth coalescing helper header")

        # PointerEventFactory owns one virtual input stream per document/frame.
        # The header only forward-declares the state; the complete generated
        # type stays renderer-implementation-local in the .cc.
        factory_h = "third_party/blink/renderer/core/events/pointer_event_factory.h"
        factory_cc = "third_party/blink/renderer/core/events/pointer_event_factory.cc"
        self.patch(
            factory_h,
            "#include <array>\n#include <optional>",
            "#include <array>\n#include <memory>\n#include <optional>",
            "include memory for coalescing state pointer",
        )
        self.patch(
            factory_h,
            "namespace blink {\n\n// Helper class for tracking the pointer ids",
            "namespace stealth_coalescing {\nstruct State;\n}\n\nnamespace blink {\n\n// Helper class for tracking the pointer ids",
            "forward-declare stealth coalescing state",
        )
        self.patch(
            factory_h,
            "  PointerEventFactory();\n",
            "  PointerEventFactory();\n  ~PointerEventFactory();\n",
            "declare PointerEventFactory destructor for incomplete state",
        )
        self.patch(
            factory_h,
            "  IncomingIdToPointerIdMap pointer_incoming_id_mapping_;",
            "  IncomingIdToPointerIdMap pointer_incoming_id_mapping_;\n\n  std::unique_ptr<stealth_coalescing::State> coalescing_state_;",
            "store per-factory coalescing state",
        )
        self.patch(
            "third_party/blink/renderer/core/BUILD.gn",
            '"//ui/base/dragdrop/mojom:mojom_blink",\n    "//ui/gfx:gfx_skia",',
            '"//ui/base/dragdrop/mojom:mojom_blink",\n    "//ui/base/prediction",\n    "//ui/gfx:gfx_skia",',
            "depend on ui prediction for virtual coalescing",
        )

        self.patch(
            factory_cc,
            '#include "third_party/blink/renderer/core/events/pointer_event_factory.h"\n\n#include "base/notreached.h"',
            '#include "third_party/blink/renderer/core/events/pointer_event_factory.h"\n\n#include <cmath>\n#include <memory>\n\n#include "base/notreached.h"',
            "include math and memory helpers for coalescing state construction",
        )
        self.add_include(
            factory_cc,
            '#include "third_party/blink/renderer/core/timing/dom_window_performance.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/core/pointer_type_names.h"',
                '#include "third_party/blink/renderer/core/frame/local_frame_view.h"',
                '#include "base/notreached.h"',
            ],
        )
        self.add_include(
            factory_cc,
            '#include "third_party/blink/renderer/platform/stealth_coalescing.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/core/pointer_type_names.h"',
                '#include "third_party/blink/renderer/core/timing/dom_window_performance.h"',
                '#include "base/notreached.h"',
            ],
        )
        self.patch(
            factory_cc,
            "PointerEventFactory::PointerEventFactory() {\n  Clear();\n}",
            "PointerEventFactory::PointerEventFactory()\n    : coalescing_state_(stealth_coalescing::Enabled()\n                            ? std::make_unique<stealth_coalescing::State>()\n                            : nullptr) {\n  Clear();\n}\n\nPointerEventFactory::~PointerEventFactory() = default;",
            "initialize per-factory coalescing state",
        )
        self.patch(
            factory_cc,
            "  pointer_id_to_attributes_.clear();\n  recently_removed_pointers_.clear();",
            "  pointer_id_to_attributes_.clear();\n  recently_removed_pointers_.clear();\n  if (coalescing_state_) {\n    coalescing_state_->Reset();\n  }",
            "reset coalescing state with pointer factory",
        )
        self.patch(
            factory_cc,
            "  SetEventSpecificFields(pointer_event_init, type);\n\n  HeapVector<Member<PointerEvent>> coalesced_pointer_events,\n      predicted_pointer_events;",
            "  SetEventSpecificFields(pointer_event_init, type);\n\n  if (coalescing_state_) {\n    stealth_coalescing::ObserveEvent(web_pointer_event, *coalescing_state_);\n  }\n\n  HeapVector<Member<PointerEvent>> coalesced_pointer_events,\n      predicted_pointer_events;",
            "observe pointer stream boundaries for coalescing",
        )

        # Virtualize only real mouse pointermoves whose upstream batch is the
        # usual CDP singleton. Natural multi-entry batches keep their own
        # timestamps/positions but still update the virtual predictor stream.
        self.patch(
            factory_cc,
            (
                "  if (type == event_type_names::kPointermove ||\n"
                "      type == event_type_names::kPointerrawupdate) {\n"
                "    coalesced_pointer_events = CreateEventSequence(\n"
                "        web_pointer_event, pointer_event_init, coalesced_events, view);\n"
                "  }"
            ),
            (
                "  Vector<WebPointerEvent> virtual_coalesced, virtual_predicted;\n"
                "  const Vector<WebPointerEvent>* effective_coalesced = &coalesced_events;\n"
                "  const Vector<WebPointerEvent>* effective_predicted = &predicted_events;\n"
                "  base::TimeTicks effective_event_time = web_pointer_event.TimeStamp();\n"
                "  // Event.timeStamp subtracts the clamped performance origin from the clamped\n"
                "  // event time. Anchor virtual USB ticks to that origin's clamped absolute\n"
                "  // position so their DOM-visible timestamps stay on an integer-ms grid.\n"
                "  base::TimeTicks coalescing_epoch;\n"
                "  if (view && coalescing_state_) {\n"
                "    WindowPerformance* performance = DOMWindowPerformance::performance(*view);\n"
                "    coalescing_epoch =\n"
                "        base::TimeTicks() +\n"
                "        base::Microseconds(std::llround(\n"
                "            performance->ClampTimeResolution(\n"
                "                performance->GetTimeOriginInternal().since_origin(),\n"
                "                performance->CrossOriginIsolatedCapability()) *\n"
                "            1000.0));\n"
                "  }\n"
                "  if (type == event_type_names::kPointermove ||\n"
                "      type == event_type_names::kPointerrawupdate) {\n"
                "    if (type == event_type_names::kPointermove && coalescing_state_ &&\n"
                "        stealth_coalescing::Virtualize(\n"
                "            web_pointer_event,\n"
                "            GetLastPointerPosition(pointer_event_init->pointerId(),\n"
                "                                   web_pointer_event, event_type),\n"
                "            coalesced_events, coalescing_epoch, *coalescing_state_,\n"
                "            virtual_coalesced, virtual_predicted,\n"
                "            effective_event_time)) {\n"
                "      effective_coalesced = &virtual_coalesced;\n"
                "      effective_predicted = &virtual_predicted;\n"
                "    }\n"
                "    coalesced_pointer_events = CreateEventSequence(\n"
                "        web_pointer_event, pointer_event_init, *effective_coalesced, view);\n"
                "  }"
            ),
            "virtualize coalesced and predicted batches in PointerEventFactory::Create",
        )
        self.patch(
            factory_cc,
            "  if (type == event_type_names::kPointermove) {\n    predicted_pointer_events = CreateEventSequence(\n        web_pointer_event, pointer_event_init, predicted_events, view);\n  }",
            "  if (type == event_type_names::kPointermove) {\n    predicted_pointer_events = CreateEventSequence(\n        web_pointer_event, pointer_event_init, *effective_predicted, view);\n  }",
            "use virtual predicted events for pointermove",
        )
        self.patch(
            factory_cc,
            "      type, pointer_event_init, web_pointer_event.TimeStamp(),",
            "      type, pointer_event_init, effective_event_time,",
            "use virtual hardware timestamp for parent pointermove",
        )

    def _patch_screen_avail(self) -> None:
        # ------------------------------------------------------------------
        # Patch 18: screen.availWidth/availHeight work-area override via
        # --stealth-screen-avail-size=<w>,<h> (issue #196).
        #
        # Every other geometry surface has a configuration channel
        # (--window-size, CDP Emulation.setDeviceMetricsOverride), but the
        # avail* work-area values do not - the CDP override carries no avail
        # parameters. The runtime derives the work area from the coherent
        # hardware profile (screen height minus desktop panel) and passes it
        # here so screen.availHeight == screen.height - panel like a real
        # paneled desktop. Without the switch the values are stock.
        # ------------------------------------------------------------------
        print("Patch 18: screen.availWidth/availHeight + deviceMemory with --stealth-screen-avail-size/--stealth-device-memory")

        # Forward the switch to renderer processes (Screen::avail* is
        # resolved in the renderer). The anchor matches the forwarding list
        # after Patch 17 added its entries.
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            ('      "stealth-input-fidelity",\n      "stealth-storage-quota",\n      "stealth-profile-seed",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            (
                '      "stealth-input-fidelity",\n'
                '      "stealth-storage-quota",\n'
                '      "stealth-profile-seed",\n'
                '      "stealth-screen-avail-size",\n'
                '      "stealth-device-memory",\n'
                "\n"
                "      switches::kWebRtcMaxCaptureFramerate,"
            ),
            "forward stealth-screen-avail-size and stealth-device-memory to renderer process command line",
        )

        self.add_include(
            "third_party/blink/renderer/core/frame/screen.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/command_line.h"',
                '#include "base/numerics/safe_conversions.h"',
            ],
        )
        self.add_include(
            "third_party/blink/renderer/core/frame/screen.cc",
            '#include "base/strings/string_number_conversions.h"',
            after_patterns=[
                '#include "base/strings/string_number_conversions.h"',
                '#include "base/command_line.h"',
            ],
        )

        # Verified upstream shape (chromium 159.0.8154.59 screen.cc):
        #   int Screen::availWidth() const {
        #     if (!DomWindow())
        #       return 0;
        #     return GetRect(/*available=*/true).width();
        #   }
        self.patch(
            "third_party/blink/renderer/core/frame/screen.cc",
            ("int Screen::availWidth() const {\n  if (!DomWindow())\n    return 0;\n  return GetRect(/*available=*/true).width();\n}"),
            (
                "int Screen::availWidth() const {\n"
                "  if (!DomWindow())\n"
                "    return 0;\n"
                "  static const int stealth_avail_width = []() -> int {\n"
                "    const std::string value =\n"
                "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                '            "stealth-screen-avail-size");\n'
                "    const size_t comma = value.find(',');\n"
                "    int width = 0;\n"
                "    if (comma != std::string::npos)\n"
                "      base::StringToInt(value.substr(0, comma), &width);\n"
                "    return width;\n"
                "  }();\n"
                "  if (stealth_avail_width > 0)\n"
                "    return stealth_avail_width;\n"
                "  return GetRect(/*available=*/true).width();\n"
                "}"
            ),
            "override screen.availWidth with --stealth-screen-avail-size width",
        )

        self.patch(
            "third_party/blink/renderer/core/frame/screen.cc",
            ("int Screen::availHeight() const {\n  if (!DomWindow())\n    return 0;\n  return GetRect(/*available=*/true).height();\n}"),
            (
                "int Screen::availHeight() const {\n"
                "  if (!DomWindow())\n"
                "    return 0;\n"
                "  static const int stealth_avail_height = []() -> int {\n"
                "    const std::string value =\n"
                "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                '            "stealth-screen-avail-size");\n'
                "    const size_t comma = value.find(',');\n"
                "    int height = 0;\n"
                "    if (comma != std::string::npos)\n"
                "      base::StringToInt(value.substr(comma + 1), &height);\n"
                "    return height;\n"
                "  }();\n"
                "  if (stealth_avail_height > 0)\n"
                "    return stealth_avail_height;\n"
                "  return GetRect(/*available=*/true).height();\n"
                "}"
            ),
            "override screen.availHeight with --stealth-screen-avail-size height",
        )

        # deviceMemory: Chromium exposes the host's real physical memory
        # (power-of-two quantized, NOT capped at 8 - a 32GB host reports 32),
        # which contradicts low-core laptop profiles. The reference patches
        # this surface (fixed at 8); this implementation carries the coherent
        # profile RAM class verbatim. Verified upstream shape (chromium
        # 159.0.8154.59 navigator_device_memory.cc). Note the Device-Memory
        # client hint header is a separate surface not covered here, matching
        # the reference's patch-site choice.
        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_device_memory.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/command_line.h"',
                '#include "third_party/blink/public/common/device_memory/approximated_device_memory.h"',
            ],
        )
        self.add_include(
            "third_party/blink/renderer/core/frame/navigator_device_memory.cc",
            '#include "base/strings/string_number_conversions.h"',
            after_patterns=[
                '#include "base/strings/string_number_conversions.h"',
                '#include "base/command_line.h"',
            ],
        )
        self.patch(
            "third_party/blink/renderer/core/frame/navigator_device_memory.cc",
            ("float NavigatorDeviceMemory::deviceMemory() const {\n  return ApproximatedDeviceMemory::GetApproximatedDeviceMemory();\n}"),
            (
                "float NavigatorDeviceMemory::deviceMemory() const {\n"
                "  static const double stealth_device_memory = []() -> double {\n"
                "    const std::string value =\n"
                "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                '            "stealth-device-memory");\n'
                "    double memory_gb = 0.0;\n"
                "    if (!value.empty())\n"
                "      base::StringToDouble(value, &memory_gb);\n"
                "    return memory_gb;\n"
                "  }();\n"
                "  if (stealth_device_memory > 0.0)\n"
                "    return static_cast<float>(stealth_device_memory);\n"
                "  return ApproximatedDeviceMemory::GetApproximatedDeviceMemory();\n"
                "}"
            ),
            "override navigator.deviceMemory with --stealth-device-memory",
        )

    def _patch_storage_quota(self) -> None:
        # ------------------------------------------------------------------
        # Patch 17 (opt-in): storage quota normalization, reproducing the
        # reference binary's quota surface, gated on --stealth-storage-quota.
        #
        # Binary evidence (reference proprietary Chromium build, function
        # blink::(anonymous namespace)::NormalizeQuotaForFingerprint): when
        # active, navigator.storage.estimate() quota is overridden instead of
        # the real disk-derived value - container/VM environments otherwise
        # expose unusual small or huge quotas that leak the environment.
        # The reference derives a per-seed deterministic value in the
        # 400-600MiB range from the master seed; the bare switch reproduces
        # that derivation byte-exactly (city64 of the decimal seed plus the
        # storagequota salt, low 32 bits scaled into range) when
        # --stealth-profile-seed is present, and falls back to the fixed
        # in-range default without one.
        # Legacy quota callbacks and the IndexedDB backing-store estimate are
        # not covered (v1 covers the primary navigator.storage.estimate()
        # surface only).
        # ------------------------------------------------------------------
        print("Patch 17: storage quota normalization with --stealth-storage-quota")

        # Forward the switch to renderer processes (the estimate is
        # resolved in the renderer).
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            ('      "stealth-input-fidelity",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            ('      "stealth-input-fidelity",\n      "stealth-storage-quota",\n      "stealth-profile-seed",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            "forward stealth-storage-quota and stealth-profile-seed to renderer process command line",
        )

        self.add_include(
            "third_party/blink/renderer/modules/quota/storage_manager.cc",
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/command_line.h"',
                '#include "third_party/blink/public/mojom/quota/quota_types.mojom-blink.h"',
            ],
        )
        self.add_include(
            "third_party/blink/renderer/modules/quota/storage_manager.cc",
            '#include "base/strings/string_number_conversions.h"',
            after_patterns=[
                '#include "base/strings/string_number_conversions.h"',
                '#include "base/command_line.h"',
            ],
        )
        self.patch(
            "third_party/blink/renderer/modules/quota/storage_manager.cc",
            "  estimate->setQuota(quota_in_bytes);",
            (
                "  int64_t effective_quota = quota_in_bytes;\n"
                "  {\n"
                "    static const base::CommandLine* stealth_cmdline =\n"
                "        base::CommandLine::ForCurrentProcess();\n"
                '    if (stealth_cmdline->HasSwitch("stealth-storage-quota")) {\n'
                "      int64_t quota_mb = 0;\n"
                "      if (base::StringToInt64(\n"
                "              stealth_cmdline->GetSwitchValueASCII(\n"
                '                  "stealth-storage-quota"),\n'
                "              &quota_mb) &&\n"
                "          quota_mb > 0) {\n"
                "        // Explicit value in MiB: exact, takes precedence over\n"
                "        // the seed (issue #196 precedence rule).\n"
                "        effective_quota = quota_mb << 20;\n"
                "      } else {\n"
                "        // Bare switch: derive the in-range value from the\n"
                "        // master profile seed so it varies coherently per\n"
                "        // browser identity. The construction reproduces the\n"
                "        // reference binary byte-exactly (verified: seed 12345\n"
                "        // -> 527953376, seed 54321 -> 594197555):\n"
                '        // city64(str(seed) + "storagequota") low 32 bits,\n'
                "        // scaled into 400-600MiB. city64 is the libc++\n"
                "        // std::__murmur2_or_cityhash<uint64_t,64> flavor.\n"
                "        static const int64_t stealth_seed_quota = []() -> int64_t {\n"
                "          const base::CommandLine* cmd =\n"
                "              base::CommandLine::ForCurrentProcess();\n"
                "          uint64_t seed = 0;\n"
                '          if (!cmd->HasSwitch("stealth-profile-seed") ||\n'
                "              !base::StringToUint64(\n"
                '                  cmd->GetSwitchValueASCII("stealth-profile-seed"),\n'
                "                  &seed)) {\n"
                "            return -1;\n"
                "          }\n"
                "          const std::string input =\n"
                '              base::NumberToString(seed) + "storagequota";\n'
                "          const size_t len = input.size();\n"
                "          const uint64_t k0 = 0xc3a5c85c97cb3127ULL;\n"
                "          const uint64_t k1 = 0xb492b66fbe98f273ULL;\n"
                "          const uint64_t k2 = 0x9ae16a3b2f90404fULL;\n"
                "          const uint64_t k3 = 0xc949d7c7509e6557ULL;\n"
                "          auto fetch64 = [&input](size_t pos) -> uint64_t {\n"
                "            uint64_t r = 0;\n"
                "            for (size_t i = 0; i < 8; i++)\n"
                "              r |= static_cast<uint64_t>(\n"
                "                       static_cast<uint8_t>(input.at(pos + i)))\n"
                "                   << (8 * i);\n"
                "            return r;\n"
                "          };\n"
                "          auto rotate = [](uint64_t val, uint64_t shift) -> uint64_t {\n"
                "            return shift == 0 ? val\n"
                "                              : ((val >> shift) | (val << (64 - shift)));\n"
                "          };\n"
                "          auto hash_len_16 = [](uint64_t u, uint64_t v) -> uint64_t {\n"
                "            const uint64_t mul = 0x9ddfea08eb382d69ULL;\n"
                "            uint64_t a = (u ^ v) * mul;\n"
                "            a ^= (a >> 47);\n"
                "            uint64_t b = (v ^ a) * mul;\n"
                "            b ^= (b >> 47);\n"
                "            b *= mul;\n"
                "            return b;\n"
                "          };\n"
                "          uint64_t hash;\n"
                "          if (len <= 16) {\n"
                "            // len 13-16 for seeds up to 9999; shorter inputs\n"
                "            // are impossible by construction.\n"
                "            const uint64_t a = fetch64(0);\n"
                "            const uint64_t b = fetch64(len - 8);\n"
                "            hash = hash_len_16(a, rotate(b + len, static_cast<int>(len))) ^ b;\n"
                "          } else {\n"
                "            // len 17-32 (20 seed digits + 12 salt max).\n"
                "            const uint64_t a = fetch64(0) * k1;\n"
                "            const uint64_t b = fetch64(8);\n"
                "            const uint64_t c = fetch64(len - 8) * k2;\n"
                "            const uint64_t d = fetch64(len - 16) * k0;\n"
                "            hash = hash_len_16(\n"
                "                rotate(a - b, 43) + rotate(c, 30) + d,\n"
                "                a + rotate(b ^ k3, 20) - c + len);\n"
                "          }\n"
                "          const uint32_t h32 =\n"
                "              static_cast<uint32_t>(hash & 0xffffffffu);\n"
                "          return 419430400 + static_cast<int64_t>(\n"
                "                                 (static_cast<uint64_t>(h32) *\n"
                "                                  209715200ULL) >>\n"
                "                                 32);\n"
                "        }();\n"
                "        effective_quota =\n"
                "            stealth_seed_quota >= 0 ? stealth_seed_quota\n"
                "                                    : (int64_t{503} << 20);\n"
                "      }\n"
                "    }\n"
                "  }\n"
                "  estimate->setQuota(effective_quota);"
            ),
            "normalize storage estimate quota with --stealth-storage-quota",
        )

    def _patch_net_timing(self) -> None:
        # ------------------------------------------------------------------
        # Patch 18 (opt-in): resource-timing DNS synthesis, reproducing the
        # reference binary's ComputeDnsOffsets behavior, gated on
        # --stealth-net-timing.
        #
        # Binary evidence (reference proprietary Chromium build): per-host
        # deterministic positive DNS offsets synthesized from a rolling
        # h*31+c host hash XORed with the fingerprint seed. Measured baseline
        # (issue #197 evidence): proxied first-contact entries show populated
        # connect timing with NO DNS phase (null lookup fields, fallback
        # chain) while direct first-contact shows positive DNS with
        # connectStart == domainLookupEnd exactly.
        #
        # Trigger semantics are deliberately narrow: synthesis fires only
        # when a real fresh connection exists (connect timing present,
        # positive connect duration), no DNS phase was recorded, the
        # connection was not reused, and the host is not an IP literal.
        # Direct first-contact always records a resolution (fields non-null),
        # direct reuse/preconnect carries did_reuse_connection, and cache
        # hits have no connect timing - so none of the legitimate direct
        # shapes are altered. Documented in the issue evidence comment.
        # ------------------------------------------------------------------
        print("Patch 19: resource-timing DNS synthesis with --stealth-net-timing")

        # Forward the switch to renderer processes.
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            ('      "stealth-device-memory",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            ('      "stealth-device-memory",\n      "stealth-net-timing",\n\n      switches::kWebRtcMaxCaptureFramerate,'),
            "forward stealth-net-timing to renderer process command line",
        )

        target = "third_party/blink/renderer/core/timing/performance_resource_timing.cc"

        self.add_include(
            target,
            '#include "base/command_line.h"',
            after_patterns=[
                '#include "base/command_line.h"',
                '#include "base/containers/fixed_flat_set.h"',
            ],
        )
        self.add_include(
            target,
            '#include "base/strings/string_number_conversions.h"',
            after_patterns=[
                '#include "base/strings/string_number_conversions.h"',
                '#include "base/command_line.h"',
            ],
        )

        self.add_include(
            target,
            '#include "third_party/blink/renderer/platform/weborigin/kurl.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/platform/weborigin/kurl.h"',
                '#include "base/strings/string_number_conversions.h"',
            ],
        )

        self.add_include(
            target,
            '#include "third_party/blink/renderer/platform/wtf/text/string_view.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/platform/wtf/text/string_view.h"',
                '#include "third_party/blink/renderer/platform/weborigin/kurl.h"',
            ],
        )
        self.add_include(
            target,
            '#include "third_party/blink/renderer/platform/wtf/text/code_point_iterator.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/platform/wtf/text/code_point_iterator.h"',
                '#include "third_party/blink/renderer/platform/wtf/text/string_view.h"',
            ],
        )

        # Helper block inserted immediately before the fetchStart definition.
        helpers = (
            "namespace {\n"
            "\n"
            "// Stealth net-timing synthesis (patch: net-timing). When enabled,\n"
            "// entries whose connection carried no DNS phase (the proxied\n"
            "// shape) receive deterministic per-host positive DNS offsets,\n"
            "// reproducing the reference binary's ComputeDnsOffsets formula.\n"
            "bool StealthNetTimingEnabled() {\n"
            "  static const bool enabled =\n"
            '      base::CommandLine::ForCurrentProcess()->HasSwitch("stealth-net-timing");\n'
            "  return enabled;\n"
            "}\n"
            "\n"
            "uint32_t StealthNetTimingSeed() {\n"
            "  static const uint32_t seed = [] {\n"
            "    const base::CommandLine* cmdline = base::CommandLine::ForCurrentProcess();\n"
            "    int64_t value = 0;\n"
            '    if (base::StringToInt64(cmdline->GetSwitchValueASCII("stealth-profile-seed"),\n'
            "                            &value) &&\n"
            "        value > 0) {\n"
            "      return static_cast<uint32_t>(value);\n"
            "    }\n"
            "    // Unseeded fallback must be constant: a per-process random\n"
            "    // value would hash the same host differently across renderer\n"
            "    // processes of one browser - itself detectable. Production\n"
            "    // launches always carry the profile seed (issue #196).\n"
            "    return 0u;\n"
            "  }();\n"
            "  return seed;\n"
            "}\n"
            "\n"
            "void ComputeStealthDnsOffsets(StringView host,\n"
            "                              double& start_out,\n"
            "                              double& end_out) {\n"
            "  uint32_t h = 0;\n"
            "  for (UChar32 c : host)\n"
            "    h = h * 31u + static_cast<uint32_t>(c);\n"
            "  h ^= StealthNetTimingSeed();\n"
            "  start_out = 0.5 + ((h & 0xff) * 2.5 / 255.0) + ((h >> 26) / 10000.0);\n"
            "  end_out =\n"
            "      0.5 + (((h >> 8) & 0xff) * 7.5 / 255.0) + (((h >> 16) & 0x3ff) / 10000.0);\n"
            "}\n"
            "\n"
            "bool StealthHostIsIpLiteral(StringView host) {\n"
            "  if (host.length() == 0)\n"
            "    return false;\n"
            "  bool digits_only = true;\n"
            "  for (UChar32 c : host) {\n"
            "    if (c == ':')\n"
            "      return true;\n"
            "    if (!(c >= '0' && c <= '9') && c != '.')\n"
            "      digits_only = false;\n"
            "  }\n"
            "  return digits_only;\n"
            "}\n"
            "\n"
            "bool StealthDnsSynthesisApplies(\n"
            "    const mojom::blink::ResourceTimingInfo& info) {\n"
            "  if (!StealthNetTimingEnabled())\n"
            "    return false;\n"
            "  if (!info.timing || !info.timing->connect_timing)\n"
            "    return false;\n"
            "  const auto& connect = info.timing->connect_timing;\n"
            "  if (!connect->domain_lookup_start.is_null())\n"
            "    return false;  // a real resolution was recorded - authentic\n"
            "  if (info.did_reuse_connection)\n"
            "    return false;  // pooled/preconnected reuse collapses legitimately\n"
            "  if (connect->connect_start.is_null() || connect->connect_end.is_null())\n"
            "    return false;\n"
            "  if (!(connect->connect_end > connect->connect_start))\n"
            "    return false;  // no real connect activity\n"
            "  return true;\n"
            "}\n"
            "\n"
            "bool StealthDnsSynthesizable(const mojom::blink::ResourceTimingInfo& info,\n"
            "                             double& start_out,\n"
            "                             double& end_out) {\n"
            "  if (!StealthDnsSynthesisApplies(info))\n"
            "    return false;\n"
            "  const KURL url(info.name);\n"
            "  if (!url.IsValid() || StealthHostIsIpLiteral(url.Host()))\n"
            "    return false;\n"
            "  ComputeStealthDnsOffsets(url.Host(), start_out, end_out);\n"
            "  return true;\n"
            "}\n"
            "\n"
            "}  // namespace\n"
            "\n"
            "DOMHighResTimeStamp PerformanceResourceTiming::fetchStart() const {"
        )
        self.patch(
            target,
            "DOMHighResTimeStamp PerformanceResourceTiming::fetchStart() const {",
            helpers,
            "insert stealth net-timing synthesis helpers",
        )

        # domainLookupStart fallback branch.
        self.patch(
            target,
            (
                "  if (!info_->timing || !info_->timing->connect_timing ||\n"
                "      info_->timing->connect_timing->domain_lookup_start.is_null()) {\n"
                "    return fetchStart();\n"
                "  }\n"
            ),
            (
                "  if (!info_->timing || !info_->timing->connect_timing ||\n"
                "      info_->timing->connect_timing->domain_lookup_start.is_null()) {\n"
                "    double stealth_start = 0.0;\n"
                "    double stealth_end = 0.0;\n"
                "    if (StealthDnsSynthesizable(*info_, stealth_start, stealth_end)) {\n"
                "      return fetchStart() + stealth_start;\n"
                "    }\n"
                "    return fetchStart();\n"
                "  }\n"
            ),
            "synthesize positive domainLookupStart offset when no DNS phase recorded",
        )

        # domainLookupEnd fallback branch.
        self.patch(
            target,
            (
                "  if (!info_->timing || !info_->timing->connect_timing ||\n"
                "      info_->timing->connect_timing->domain_lookup_end.is_null()) {\n"
                "    return domainLookupStart();\n"
                "  }\n"
            ),
            (
                "  if (!info_->timing || !info_->timing->connect_timing ||\n"
                "      info_->timing->connect_timing->domain_lookup_end.is_null()) {\n"
                "    double stealth_start = 0.0;\n"
                "    double stealth_end = 0.0;\n"
                "    if (StealthDnsSynthesizable(*info_, stealth_start, stealth_end)) {\n"
                "      double synthesized = domainLookupStart() + stealth_end;\n"
                "      // Nonnegative connect duration is a hard invariant: never\n"
                "      // let the synthesized lookup end pass the real connect end.\n"
                "      double connect_end_ms = Performance::MonotonicTimeToDOMHighResTimeStamp(\n"
                "          TimeOrigin(), info_->timing->connect_timing->connect_end,\n"
                "          info_->allow_negative_values, CrossOriginIsolatedCapability());\n"
                "      if (synthesized > connect_end_ms)\n"
                "        synthesized = connect_end_ms;\n"
                "      return synthesized;\n"
                "    }\n"
                "    return domainLookupStart();\n"
                "  }\n"
            ),
            "synthesize positive domainLookupEnd duration with connect-end clamp",
        )

        # connectStart: report the synthesized lookup end (spec-authentic equality).
        self.patch(
            target,
            (
                "  // connectStart includes any DNS time, so we may need to trim that off.\n"
                "  base::TimeTicks connect_start = info_->timing->connect_timing->connect_start;\n"
                "  if (!info_->timing->connect_timing->domain_lookup_end.is_null()) {\n"
                "    connect_start = info_->timing->connect_timing->domain_lookup_end;\n"
                "  }\n"
            ),
            (
                "  // connectStart includes any DNS time, so we may need to trim that off.\n"
                "  base::TimeTicks connect_start = info_->timing->connect_timing->connect_start;\n"
                "  if (!info_->timing->connect_timing->domain_lookup_end.is_null()) {\n"
                "    connect_start = info_->timing->connect_timing->domain_lookup_end;\n"
                "  }\n"
                "  double stealth_start = 0.0;\n"
                "  double stealth_end = 0.0;\n"
                "  if (StealthDnsSynthesizable(*info_, stealth_start, stealth_end)) {\n"
                "    // Direct connections structurally report connectStart ==\n"
                "    // domainLookupEnd; reproduce that shape for synthesized entries.\n"
                "    return domainLookupEnd();\n"
                "  }\n"
            ),
            "report synthesized lookup end as connectStart for coherent entries",
        )

    def get_patched_files(self) -> list[str]:
        """Return the deduplicated list of files that are touched by patches."""
        return list(dict.fromkeys(self.patched_files))

    def print_patched_files(self) -> None:
        """Print the list of patched files, one per line."""
        for f in self.get_patched_files():
            print(f)

    def print_generated_files(self) -> None:
        """Print the list of generated (untracked) files, one per line."""
        for path in self.generated_files:
            print(path)


    def _patch_screen_geometry(self) -> None:
        # ------------------------------------------------------------------
        # Patch 20: screen geometry coherence (issue #200).
        #
        # Audit evidence (issue #200 audit comment): the CDP device-metrics
        # override is per-target, so popup windows expose the fictional
        # headless 800x600 screen while the process-global Patch-18 avail
        # switches keep reporting the profile work area - avail larger than
        # screen, impossible geometry. screenX/screenY report the constant
        # headless inset (10,10) instead of the maximized work-area origin,
        # and availTop/availLeft ignore the panel reservation entirely.
        # Only native renderer-side overrides cover every target uniformly.
        #
        # Switches (python derives all values from the coherent profile):
        #   --stealth-screen-size=<w>,<h>      physical screen dimensions
        #   --stealth-screen-avail-pos=<x>,<y> work-area origin
        # screenX/screenY report the work-area origin only when the window
        # actually spans the work-area width (maximized-shaped); smaller
        # windows (popups) keep their honest positions. The width threshold
        # prefers --stealth-screen-avail-size and falls back to the physical
        # screen width when no avail override is present.
        # ------------------------------------------------------------------
        print("Patch 20: screen geometry coherence with --stealth-screen-size/--stealth-screen-avail-pos")

        # Forward the switches to renderer processes. The anchor matches the
        # forwarding list after Patch 18 added its entries.
        # The anchor encodes the list state after Patch 19 added
        # stealth-net-timing (run order: screen-avail, net-timing, then this).
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            ('      "stealth-input-fidelity",\n      "stealth-storage-quota",\n'
             '      "stealth-profile-seed",\n      "stealth-screen-avail-size",\n'
             '      "stealth-device-memory",\n      "stealth-net-timing",\n\n'
             '      switches::kWebRtcMaxCaptureFramerate,'),
            (
                '      "stealth-input-fidelity",\n'
                '      "stealth-storage-quota",\n'
                '      "stealth-profile-seed",\n'
                '      "stealth-screen-avail-size",\n'
                '      "stealth-device-memory",\n'
                '      "stealth-net-timing",\n'
                '      "stealth-screen-size",\n'
                '      "stealth-screen-avail-pos",\n'
                "\n"
                "      switches::kWebRtcMaxCaptureFramerate,"
            ),
            "forward stealth-screen-size and stealth-screen-avail-pos to renderer process command line",
        )

        # --- Screen::width/height (physical dimensions) --------------------
        # Verified upstream shape (chromium 159.0.8154.59 screen.cc):
        #   int Screen::width() const {
        #     if (!DomWindow())
        #       return 0;
        #     return GetRect(/*available=*/false).width();
        #   }
        width_parse = (
            "  static const int stealth_screen_width = []() -> int {\n"
            "    const std::string value =\n"
            "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
            '            "stealth-screen-size");\n'
            "    const size_t comma = value.find(',');\n"
            "    int width = 0;\n"
            "    if (comma != std::string::npos)\n"
            "      base::StringToInt(value.substr(0, comma), &width);\n"
            "    return width;\n"
            "  }();\n"
        )
        height_parse = width_parse.replace("stealth_screen_width", "stealth_screen_height").replace(
            "int width = 0;", "int height = 0;").replace(
            "base::StringToInt(value.substr(0, comma), &width);", "base::StringToInt(value.substr(comma + 1), &height);").replace(
            "return width;", "return height;")

        self.patch(
            "third_party/blink/renderer/core/frame/screen.cc",
            ("int Screen::width() const {\n  if (!DomWindow())\n    return 0;\n"
             "  return GetRect(/*available=*/false).width();\n}"),
            (
                "int Screen::width() const {\n"
                "  if (!DomWindow())\n"
                "    return 0;\n"
                + width_parse +
                "  if (stealth_screen_width > 0)\n"
                "    return stealth_screen_width;\n"
                "  return GetRect(/*available=*/false).width();\n"
                "}"
            ),
            "override screen.width with --stealth-screen-size width",
        )
        self.patch(
            "third_party/blink/renderer/core/frame/screen.cc",
            ("int Screen::height() const {\n  if (!DomWindow())\n    return 0;\n"
             "  return GetRect(/*available=*/false).height();\n}"),
            (
                "int Screen::height() const {\n"
                "  if (!DomWindow())\n"
                "    return 0;\n"
                + height_parse +
                "  if (stealth_screen_height > 0)\n"
                "    return stealth_screen_height;\n"
                "  return GetRect(/*available=*/false).height();\n"
                "}"
            ),
            "override screen.height with --stealth-screen-size height",
        )

        # --- Screen::availLeft/availTop (work-area origin) ------------------
        # Verified upstream shape (chromium 159.0.8154.59 screen.cc).
        pos_x_parse = (
            "  static const int stealth_avail_pos_x = []() -> int {\n"
            "    const std::string value =\n"
            "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
            '            "stealth-screen-avail-pos");\n'
            "    const size_t comma = value.find(',');\n"
            "    int pos_x = -1;\n"
            "    if (comma != std::string::npos)\n"
            "      base::StringToInt(value.substr(0, comma), &pos_x);\n"
            "    return pos_x;\n"
            "  }();\n"
        )
        pos_y_parse = pos_x_parse.replace("stealth_avail_pos_x", "stealth_avail_pos_y").replace(
            "int pos_x = -1;", "int pos_y = -1;").replace(
            "base::StringToInt(value.substr(0, comma), &pos_x);", "base::StringToInt(value.substr(comma + 1), &pos_y);").replace(
            "return pos_x;", "return pos_y;")

        self.patch(
            "third_party/blink/renderer/core/frame/screen.cc",
            ("int Screen::availLeft() const {\n  if (!DomWindow())\n    return 0;\n"
             "  return GetRect(/*available=*/true).x();\n}"),
            (
                "int Screen::availLeft() const {\n"
                "  if (!DomWindow())\n"
                "    return 0;\n"
                + pos_x_parse +
                "  if (stealth_avail_pos_x >= 0)\n"
                "    return stealth_avail_pos_x;\n"
                "  return GetRect(/*available=*/true).x();\n"
                "}"
            ),
            "override screen.availLeft with --stealth-screen-avail-pos x",
        )
        self.patch(
            "third_party/blink/renderer/core/frame/screen.cc",
            ("int Screen::availTop() const {\n  if (!DomWindow())\n    return 0;\n"
             "  return GetRect(/*available=*/true).y();\n}"),
            (
                "int Screen::availTop() const {\n"
                "  if (!DomWindow())\n"
                "    return 0;\n"
                + pos_y_parse +
                "  if (stealth_avail_pos_y >= 0)\n"
                "    return stealth_avail_pos_y;\n"
                "  return GetRect(/*available=*/true).y();\n"
                "}"
            ),
            "override screen.availTop with --stealth-screen-avail-pos y",
        )

        # --- LocalDOMWindow::screenX/screenY (maximized-scoped position) ----
        # Verified upstream shape (chromium 159.0.8154.59 local_dom_window.cc).
        # The override applies only when the window spans the screen width -
        # a maximized-shaped window sits at the work-area origin, smaller
        # windows (popups) keep honest positions.
        for func, posvar, poscomp in (("screenX", "stealth_avail_pos_x", "0"), ("screenY", "stealth_avail_pos_y", "1")):
            substr_expr = "value.substr(0, comma)" if poscomp == "0" else "value.substr(comma + 1)"
            inject = (
                f"  static const int {posvar} = []() -> int {{\n"
                "    const std::string value =\n"
                "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                '            "stealth-screen-avail-pos");\n'
                "    const size_t comma = value.find(',');\n"
                "    int pos = -1;\n"
                "    if (comma != std::string::npos)\n"
                f"      base::StringToInt({substr_expr}, &pos);\n"
                "    return pos;\n"
                "  }();\n"
                f"  if ({posvar} >= 0) {{\n"
                "    static const int stealth_max_width = []() -> int {\n"
                "      const std::string avail =\n"
                "          base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                '              "stealth-screen-avail-size");\n'
                "      const size_t avail_comma = avail.find(',');\n"
                "      int avail_width = 0;\n"
                "      if (avail_comma != std::string::npos)\n"
                "        base::StringToInt(avail.substr(0, avail_comma), &avail_width);\n"
                "      if (avail_width > 0)\n"
                "        return avail_width;\n"
                "      const std::string screen =\n"
                "          base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                '              "stealth-screen-size");\n'
                "      const size_t screen_comma = screen.find(',');\n"
                "      int screen_width = 0;\n"
                "      if (screen_comma != std::string::npos)\n"
                "        base::StringToInt(screen.substr(0, screen_comma), &screen_width);\n"
                "      return screen_width;\n"
                "    }();\n"
                "    if (stealth_max_width > 0 &&\n"
                "        chrome_client.RootWindowRect(*frame).width() >= stealth_max_width)\n"
                f"      return {posvar};\n"
                "  }\n"
            )
            needle = (
                f"int LocalDOMWindow::{func}() const {{\n  LocalFrame* frame = GetFrame();\n"
                "  if (!frame) {\n    return 0;\n  }\n\n  Page* page = frame->GetPage();\n"
                "  if (!page) {\n    return 0;\n  }\n\n"
                "  ChromeClient& chrome_client = page->GetChromeClient();\n"
            )
            self.patch(
                "third_party/blink/renderer/core/frame/local_dom_window.cc",
                needle,
                needle + inject,
                f"override {func} with work-area origin for maximized-shaped windows",
            )

        # --- MediaValues::CalculateDeviceWidth/Height -----------------------
        # Verified upstream shape (chromium 159.0.8154.59 media_values.cc):
        # the override replaces the base value before the physical-pixels
        # quirk scaling, so device-scale-factor behavior is unchanged.
        for func, dim in (("CalculateDeviceWidth", "width"), ("CalculateDeviceHeight", "height")):
            substr_expr = "value.substr(0, comma)" if dim == "width" else "value.substr(comma + 1)"
            self.patch(
                "third_party/blink/renderer/core/css/media_values.cc",
                f"  int device_{dim} = screen_info.rect.{dim}();",
                (
                    f"  int device_{dim} = screen_info.rect.{dim}();\n"
                    f"  static const int stealth_screen_{dim} = []() -> int {{\n"
                    "    const std::string value =\n"
                    "        base::CommandLine::ForCurrentProcess()->GetSwitchValueASCII(\n"
                    '            "stealth-screen-size");\n'
                    "    const size_t comma = value.find(',');\n"
                    f"    int {dim} = 0;\n"
                    "    if (comma != std::string::npos)\n"
                    f"      base::StringToInt({substr_expr}, &{dim});\n"
                    f"    return {dim};\n"
                    "  }();\n"
                    f"  if (stealth_screen_{dim} > 0)\n"
                    f"    device_{dim} = stealth_screen_{dim};"
                ),
                f"override media-query device-{dim} with --stealth-screen-size {dim}",
            )

        for cc in (
            "third_party/blink/renderer/core/frame/screen.cc",
            "third_party/blink/renderer/core/frame/local_dom_window.cc",
            "third_party/blink/renderer/core/css/media_values.cc",
        ):
            self.add_include(
                cc,
                '#include "base/command_line.h"',
                after_patterns=[
                    '#include "base/check.h"',
                    '#include "base/feature_list.h"',
                ],
            )
            self.add_include(
                cc,
                '#include "base/strings/string_number_conversions.h"',
                after_patterns=[
                    '#include "base/command_line.h"',
                ],
            )

    def _patch_fingerprint_noise(self) -> None:
        # ------------------------------------------------------------------
        # Patch 21 (default-on): deterministic seeded noise on readbacks
        # (issue #204), replicating the reference binary's constructions
        # bit-exactly. Noise is keyed off the raw --stealth-profile-seed
        # decimal string concatenated with per-surface salts, hashed with
        # libc++ std::__murmur2_or_cityhash<uint64_t,64> (ABI version 2,
        # verified against chromium's buildtools __config_site).
        #
        # Evidence anchors (issue #204 consolidated spec, validated against a
        # standalone build of the verbatim libc++ source): quota vectors
        # byte-exact (seed 12345 -> 527953376, 54321 -> 594197555), rect
        # shifts (12345 -> +1,+1; 54321 -> +2,+3; 77777 -> +4,+2 units/64),
        # measureText factors invert with zero error for seeds 12345/54321.
        #
        # v159 injection design notes:
        # - getImageData output buffers are always freshly allocated, noise
        #   at the tail is safe.
        # - toDataURL flows through ImageDataBuffer, whose zero-copy branch
        #   aliases live canvas memory. Noise forces the copy path so the
        #   noised pixmap is always privately owned.
        # - toBlob/convertToBlob share CanvasAsyncBlobCreator, which peeks
        #   zero-copy into image memory. Noise copies into a private bitmap
        #   first and re-links skia_image_ so the peek picks up the noised
        #   copy. LSB-set is idempotent by construction, but mutating shared
        #   canvas memory is still unacceptable (application-owned data).
        # - Geometry shifts apply at JS-boundary sites with a zero-sentinel
        #   guard: detached elements and collapsed ranges must report exact
        #   zeros.
        # - Audio noise applies once at offline render completion, before
        #   the promise resolves, so promise/event/copyFromChannel all agree
        #   and repeated getChannelData reads are stable. Realtime requested
        #   sample rates are honored (no flattening).
        # ------------------------------------------------------------------
        print("Patch 21: deterministic seeded readback noise with --stealth-noise")

        # --- Generated helper header ---------------------------------------
        # Content is deterministic; rewritten identically on rebuilds. The
        # path is tracked as a generated file (removed with rm -f on rollback
        # rather than git checkout, which cannot revert untracked files).
        header_path = "third_party/blink/renderer/platform/stealth_noise.h"
        header_content = open(
            pathlib.Path(__file__).parent / "stealth_noise.h"
        ).read()
        self.write_file(header_path, header_content, "generate stealth noise helper header")

        noise_include = '#include "third_party/blink/renderer/platform/stealth_noise.h"'

        def add_noise_include(target: str) -> None:
            self.add_include(target, noise_include)

        # --- Forwarding ------------------------------------------------------
        # The anchor encodes the list state after Patch 20 added its entries
        # (run order: ..., net-timing, screen-geometry, then this).
        self.patch(
            "content/browser/renderer_host/render_process_host_impl.cc",
            (
                '      "stealth-input-fidelity",\n'
                '      "stealth-storage-quota",\n'
                '      "stealth-profile-seed",\n'
                '      "stealth-screen-avail-size",\n'
                '      "stealth-device-memory",\n'
                '      "stealth-net-timing",\n'
                '      "stealth-screen-size",\n'
                '      "stealth-screen-avail-pos",\n'
                "\n"
                "      switches::kWebRtcMaxCaptureFramerate,"
            ),
            (
                '      "stealth-input-fidelity",\n'
                '      "stealth-storage-quota",\n'
                '      "stealth-profile-seed",\n'
                '      "stealth-screen-avail-size",\n'
                '      "stealth-device-memory",\n'
                '      "stealth-net-timing",\n'
                '      "stealth-screen-size",\n'
                '      "stealth-screen-avail-pos",\n'
                '      "stealth-noise",\n'
                "\n"
                "      switches::kWebRtcMaxCaptureFramerate,"
            ),
            "forward stealth-noise to renderer process command line",
        )

        # --- Canvas getImageData ---------------------------------------------
        # Verified upstream shape (chromium 159.0.8154.59
        # base_rendering_context_2d.cc): pixels are read into the freshly
        # created ImageData buffer and the tail returns it unconditionally.
        gid_target = "third_party/blink/renderer/modules/canvas/canvas2d/base_rendering_context_2d.cc"
        add_noise_include(gid_target)
        self.patch(
            gid_target,
            (
                "  }\n"
                "\n"
                "  return image_data;\n"
                "}\n"
                "\n"
                "void BaseRenderingContext2D::putImageData("
            ),
            (
                "  }\n"
                "\n"
                "  // Stealth: deterministic seeded readback noise (Patch 21).\n"
                "  // The output buffer is always freshly allocated here, so\n"
                "  // noise never touches shared canvas memory.\n"
                "  if (image_data) {\n"
                "    SkPixmap noise_pixmap = image_data->GetSkPixmap();\n"
                "    if (noise_pixmap.info().bytesPerPixel() == 4) {\n"
                "      stealth_noise::NoisePixels(\n"
                "          static_cast<uint8_t*>(noise_pixmap.writable_addr()),\n"
                "          sw, sh, noise_pixmap.rowBytes());\n"
                "    }\n"
                "  }\n"
                "\n"
                "  return image_data;\n"
                "}\n"
                "\n"
                "void BaseRenderingContext2D::putImageData("
            ),
            "getImageData seeded noise",
        )

        # The fully-out-of-bounds early return also yields a (zero-initialized)
        # fresh buffer. Noise must apply there too: an out-of-bounds region is
        # transparent black, indistinguishable in content from an in-bounds
        # transparent region - but only if the noise treatment matches.
        self.patch(
            gid_target,
            (
                "      CHECK(validate_and_create_params.zero_initialize);\n"
                "      return image_data;\n"
            ),
            (
                "      CHECK(validate_and_create_params.zero_initialize);\n"
                "      // Stealth: deterministic seeded readback noise (Patch 21).\n"
                "      // Same treatment as the tail path - transparent black is\n"
                "      // transparent black whether in or out of bounds.\n"
                "      {\n"
                "        SkPixmap noise_pixmap = image_data->GetSkPixmap();\n"
                "        if (noise_pixmap.info().bytesPerPixel() == 4) {\n"
                "          stealth_noise::NoisePixels(\n"
                "              static_cast<uint8_t*>(noise_pixmap.writable_addr()),\n"
                "              sw, sh, noise_pixmap.rowBytes());\n"
                "        }\n"
                "      }\n"
                "      return image_data;\n"
            ),
            "getImageData out-of-bounds early return seeded noise",
        )

        # --- Canvas toDataURL (ImageDataBuffer) ------------------------------
        # Verified upstream shape: the constructor either copies into private
        # SkData (conversion/texture/lazy) or zero-copy peeks into the image.
        # Noise forces the copy path so pixmap_ is always privately owned
        # when noised.
        idb_target = "third_party/blink/renderer/platform/graphics/image_data_buffer.cc"
        add_noise_include(idb_target)
        self.patch(
            idb_target,
            (
                "  if (target_color_info != paint_image_info.colorInfo() ||\n"
                "      paint_image.IsTextureBacked() || paint_image.IsLazyGenerated()) {"
            ),
            (
                "  // Stealth: noise requires privately owned pixel memory\n"
                "  // (Patch 21) - the peek branch below aliases shared image\n"
                "  // data, so force the copy path whenever noise is active.\n"
                "  if (target_color_info != paint_image_info.colorInfo() ||\n"
                "      paint_image.IsTextureBacked() || paint_image.IsLazyGenerated() ||\n"
                "      stealth_noise::Enabled()) {"
            ),
            "toDataURL force private copy when noise active",
        )
        self.patch(
            idb_target,
            (
                "  is_valid_ = true;\n"
                "}\n"
                "\n"
                "ImageDataBuffer::ImageDataBuffer(const SkPixmap& pixmap,"
            ),
            (
                "  // Stealth: deterministic seeded readback noise (Patch 21).\n"
                "  // The forced copy path above guarantees pixmap_ is private\n"
                "  // whenever noise is active.\n"
                "  if (stealth_noise::Enabled() && pixmap_.info().bytesPerPixel() == 4) {\n"
                "    stealth_noise::NoisePixels(\n"
                "        static_cast<uint8_t*>(pixmap_.writable_addr()),\n"
                "        pixmap_.width(), pixmap_.height(), pixmap_.rowBytes());\n"
                "  }\n"
                "  is_valid_ = true;\n"
                "}\n"
                "\n"
                "ImageDataBuffer::ImageDataBuffer(const SkPixmap& pixmap,"
            ),
            "toDataURL seeded noise",
        )

        # --- Canvas toBlob / OffscreenCanvas convertToBlob -------------------
        # Verified upstream shape: the constructor peeks src_data_ zero-copy
        # out of skia_image_. Insert a copy-noise-relink step before the
        # peek: copy pixels into a private bitmap, noise them, re-link
        # skia_image_ so the peek exposes the noised copy. The bitmap pixel
        # ref is refcounted and kept alive by the skia_image_ member.
        abc_target = "third_party/blink/renderer/core/html/canvas/canvas_async_blob_creator.cc"
        add_noise_include(abc_target)
        self.patch(
            abc_target,
            (
                "      skia_image_->readPixels(info, pixel, info.minRowBytes(), 0, 0);\n"
                "    }\n"
                "\n"
                "    if (skia_image_->peekPixels(&src_data_)) {"
            ),
            (
                "      skia_image_->readPixels(info, pixel, info.minRowBytes(), 0, 0);\n"
                "    }\n"
                "\n"
                "    // Stealth: deterministic seeded readback noise (Patch 21).\n"
                "    // peekPixels below aliases the image's pixel memory, which\n"
                "    // can be shared with the live canvas backing store - noise\n"
                "    // must never mutate shared content. Copy into a private\n"
                "    // bitmap, noise the copy, and re-link skia_image_ so the\n"
                "    // peek picks up the noised private pixels.\n"
                "    if (stealth_noise::Enabled() &&\n"
                "        skia_image_->imageInfo().bytesPerPixel() == 4) {\n"
                "      SkBitmap noise_copy;\n"
                "      if (noise_copy.tryAllocPixels(skia_image_->imageInfo()) &&\n"
                "          skia_image_->readPixels(noise_copy.pixmap(), 0, 0)) {\n"
                "        SkPixmap noise_pixmap = noise_copy.pixmap();\n"
                "        stealth_noise::NoisePixels(\n"
                "            static_cast<uint8_t*>(noise_pixmap.writable_addr()),\n"
                "            noise_pixmap.width(), noise_pixmap.height(),\n"
                "            noise_pixmap.rowBytes());\n"
                "        noise_copy.setImmutable();\n"
                "        skia_image_ = noise_copy.asImage();\n"
                "      }\n"
                "    }\n"
                "\n"
                "    if (skia_image_->peekPixels(&src_data_)) {"
            ),
            "toBlob/convertToBlob seeded noise",
        )

        # --- measureText width scaling ---------------------------------------
        # Verified upstream shape (text_metrics.cc): InitFromShapedText is the
        # whole-text constructor path used by measureText only - the text
        # cluster range constructor sets width_ = run_width and is untouched.
        tm_target = "third_party/blink/renderer/core/html/canvas/text_metrics.cc"
        add_noise_include(tm_target)
        self.patch(
            tm_target,
            "  width_ = shaped_text_->width();\n",
            (
                "  // Stealth: deterministic seeded width scaling (Patch 21).\n"
                "  width_ = shaped_text_->width() * stealth_noise::MeasureTextFactor();\n"
            ),
            "measureText seeded width scaling",
        )

        # --- Element geometry -------------------------------------------------
        el_target = "third_party/blink/renderer/core/dom/element.cc"
        add_noise_include(el_target)
        self.patch(
            el_target,
            (
                "DOMRect* Element::GetBoundingClientRect() {\n"
                "  GetDocument().UpdateStyleAndLayoutForNode(this,\n"
                "                                            DocumentUpdateReason::kJavaScript);\n"
                "  return DOMRect::FromRectF(GetBoundingClientRectNoLifecycleUpdate());\n"
                "}"
            ),
            (
                "DOMRect* Element::GetBoundingClientRect() {\n"
                "  GetDocument().UpdateStyleAndLayoutForNode(this,\n"
                "                                            DocumentUpdateReason::kJavaScript);\n"
                "  gfx::RectF stealth_rect = GetBoundingClientRectNoLifecycleUpdate();\n"
                "  // Stealth: deterministic seeded subpixel shift (Patch 21).\n"
                "  // The zero rect is the no-box sentinel (detached elements,\n"
                "  // display:none) and must stay exact.\n"
                "  if (stealth_noise::Enabled() && stealth_rect != gfx::RectF()) {\n"
                "    double stealth_dx = 0.0, stealth_dy = 0.0;\n"
                "    stealth_noise::RectShiftPx(stealth_rect.x(), stealth_rect.y(),\n"
                "                               stealth_dx, stealth_dy);\n"
                "    stealth_rect.Offset(static_cast<float>(stealth_dx),\n"
                "                        static_cast<float>(stealth_dy));\n"
                "  }\n"
                "  return DOMRect::FromRectF(stealth_rect);\n"
                "}"
            ),
            "Element getBoundingClientRect seeded shift",
        )
        self.patch(
            el_target,
            (
                "  for (auto& rect : rects) {\n"
                "    GetDocument().AdjustRectForScrollAndAbsoluteZoom(rect,\n"
                "                                                     *element_layout_object);\n"
                "  }\n"
                "  return MakeGarbageCollected<DOMRectList>(rects);\n"
                "}\n"
                "\n"
                "HeapVector<Member<DOMQuad>> Element::getBoxQuads("
            ),
            (
                "  for (auto& rect : rects) {\n"
                "    GetDocument().AdjustRectForScrollAndAbsoluteZoom(rect,\n"
                "                                                     *element_layout_object);\n"
                "  }\n"
                "  // Stealth: content-aware seeded subpixel shift (Patch 21 v2).\n"
                "  if (stealth_noise::Enabled()) {\n"
                "    for (auto& rect : rects) {\n"
                "      double stealth_dx = 0.0, stealth_dy = 0.0;\n"
                "      stealth_noise::RectShiftPx(rect.x(), rect.y(),\n"
                "                                 stealth_dx, stealth_dy);\n"
                "      rect.Offset(static_cast<float>(stealth_dx),\n"
                "                  static_cast<float>(stealth_dy));\n"
                "    }\n"
                "  }\n"
                "  return MakeGarbageCollected<DOMRectList>(rects);\n"
                "}\n"
                "\n"
                "HeapVector<Member<DOMQuad>> Element::getBoxQuads("
            ),
            "Element getClientRects seeded shift",
        )

        # --- Range geometry ---------------------------------------------------
        rng_target = "third_party/blink/renderer/core/dom/range.cc"
        add_noise_include(rng_target)
        self.patch(
            rng_target,
            (
                "DOMRect* Range::getBoundingClientRect() const {\n"
                "  // TODO(crbug.com/1499981): This should be removed once synchronized scrolling\n"
                "  // impact is understood.\n"
                "  SyncScrollAttemptHeuristic::DidAccessScrollOffset();\n"
                "  return DOMRect::FromRectF(BoundingRect());\n"
                "}"
            ),
            (
                "DOMRect* Range::getBoundingClientRect() const {\n"
                "  // TODO(crbug.com/1499981): This should be removed once synchronized scrolling\n"
                "  // impact is understood.\n"
                "  SyncScrollAttemptHeuristic::DidAccessScrollOffset();\n"
                "  gfx::RectF stealth_rect = BoundingRect();\n"
                "  // Stealth: deterministic seeded subpixel shift (Patch 21).\n"
                "  // The zero rect of a collapsed range must stay exact.\n"
                "  if (stealth_noise::Enabled() && stealth_rect != gfx::RectF()) {\n"
                "    double stealth_dx = 0.0, stealth_dy = 0.0;\n"
                "    stealth_noise::RectShiftPx(stealth_rect.x(), stealth_rect.y(),\n"
                "                               stealth_dx, stealth_dy);\n"
                "    stealth_rect.Offset(static_cast<float>(stealth_dx),\n"
                "                        static_cast<float>(stealth_dy));\n"
                "  }\n"
                "  return DOMRect::FromRectF(stealth_rect);\n"
                "}"
            ),
            "Range getBoundingClientRect seeded shift",
        )
        self.patch(
            rng_target,
            (
                "  Vector<gfx::QuadF> quads;\n"
                "  GetBorderAndTextQuads(quads);\n"
                "\n"
                "  return MakeGarbageCollected<DOMRectList>(quads);\n"
                "}\n"
                "\n"
                "DOMRect* Range::getBoundingClientRect() const {"
            ),
            (
                "  Vector<gfx::QuadF> quads;\n"
                "  GetBorderAndTextQuads(quads);\n"
                "\n"
                "  // Stealth: deterministic seeded subpixel shift (Patch 21).\n"
                "  // Translation commutes with bounding-box computation, so\n"
                "  // shifting the quads shifts the reported rects exactly.\n"
                "  if (stealth_noise::Enabled()) {\n"
                "    for (auto& quad : quads) {\n"
                "      const gfx::RectF stealth_bounds = quad.BoundingBox();\n"
                "      double stealth_dx = 0.0, stealth_dy = 0.0;\n"
                "      stealth_noise::RectShiftPx(stealth_bounds.x(),\n"
                "                                 stealth_bounds.y(),\n"
                "                                 stealth_dx, stealth_dy);\n"
                "      quad += gfx::Vector2dF(static_cast<float>(stealth_dx),\n"
                "                             static_cast<float>(stealth_dy));\n"
                "    }\n"
                "  }\n"
                "\n"
                "  return MakeGarbageCollected<DOMRectList>(quads);\n"
                "}\n"
                "\n"
                "DOMRect* Range::getBoundingClientRect() const {"
            ),
            "Range getClientRects seeded shift",
        )

        # --- Offline audio render completion ----------------------------------
        # Verified upstream shape (offline_audio_context.cc OnChunkRendered):
        # the completed buffer is handed to resolver->Resolve() and later to
        # FireCompletionEvent - same object. Noise once before Resolve so all
        # consumers agree and repeated getChannelData reads are stable.
        oac_target = "third_party/blink/renderer/modules/webaudio/offline_audio_context.cc"
        add_noise_include(oac_target)
        self.add_include(
            oac_target,
            '#include "third_party/blink/renderer/modules/webaudio/audio_buffer.h"',
            after_patterns=[
                '#include "third_party/blink/renderer/modules/webaudio/audio_listener.h"',
            ],
        )
        self.patch(
            oac_target,
            (
                "  CHECK(rendered_buffer);\n"
                "  // Keep the target queued across `Resolve()` so synchronous thenable getters\n"
                "  // can enqueue more chunks without starting a duplicate render.\n"
                "  resolver->Resolve(rendered_buffer.Get());"
            ),
            (
                "  CHECK(rendered_buffer);\n"
                "  // Stealth: deterministic seeded audio noise (Patch 21). Applied\n"
                "  // once here, before first exposure, so the promise result,\n"
                "  // the completion event and copyFromChannel all agree and\n"
                "  // repeated getChannelData reads are stable.\n"
                "  if (stealth_noise::Enabled()) {\n"
                "    for (unsigned stealth_ch = 0;\n"
                "         stealth_ch < rendered_buffer->numberOfChannels(); ++stealth_ch) {\n"
                "      auto stealth_samples = rendered_buffer->getChannelData(stealth_ch)->AsSpan();\n"
                "      stealth_noise::NoiseAudio(stealth_samples.data(),\n"
                "                                stealth_samples.size());\n"
                "    }\n"
                "  }\n"
                "  // Keep the target queued across `Resolve()` so synchronous thenable getters\n"
                "  // can enqueue more chunks without starting a duplicate render.\n"
                "  resolver->Resolve(rendered_buffer.Get());"
            ),
            "offline audio render completion seeded noise",
        )

        # --- WebGL readPixels ---------------------------------------------------
        # Verified upstream shape (webgl_rendering_context_base.cc
        # ReadPixelsHelper): the actual read is the last statement inside the
        # ScopedDrawingBufferBinder scope. Noise restricted to RGBA/
        # UNSIGNED_BYTE - other format/type combinations have layouts that
        # byte-level noise would corrupt (floats, packed 565, depth). RGBA/
        # UNSIGNED_BYTE rows are always tightly packed (width*4 is a
        # multiple of every PACK_ALIGNMENT).
        wgl_target = "third_party/blink/renderer/modules/webgl/webgl_rendering_context_base.cc"
        add_noise_include(wgl_target)
        self.patch(
            wgl_target,
            (
                "    ContextGL()->ReadPixels(x, y, width, height, format, type, data);\n"
                "  }\n"
                "}"
            ),
            (
                "    ContextGL()->ReadPixels(x, y, width, height, format, type, data);\n"
                "    // Stealth: deterministic seeded readback noise (Patch 21),\n"
                "    // RGBA/UNSIGNED_BYTE only - other format/type combinations\n"
                "    // have memory layouts that byte-level noise would corrupt.\n"
                "    if (format == GL_RGBA && type == GL_UNSIGNED_BYTE) {\n"
                "      stealth_noise::NoisePixels(data, width, height,\n"
                "                                 static_cast<size_t>(width) * 4);\n"
                "    }\n"
                "  }\n"
                "}"
            ),
            "WebGL readPixels seeded noise",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Apply Chromium C++ patches")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be patched without writing")
    parser.add_argument("--list-files", action="store_true", help="Print the list of files touched by patches and exit")
    parser.add_argument("--list-generated-files", action="store_true", help="Print the list of generated (untracked) files created by patches and exit")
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
    if args.list_files or args.list_generated_files:
        applier.list_files_only = True
        import io

        _old_stdout = sys.stdout
        sys.stdout = io.StringIO()
        applier.run_patches()
        sys.stdout = _old_stdout
        if args.list_files:
            applier.print_patched_files()
        else:
            applier.print_generated_files()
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

