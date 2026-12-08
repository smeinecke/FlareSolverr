# Stealth Architecture Design Note

This document is the living design note for the custom Chromium stealth layer.
It records the inventory of stealth mechanisms and the ownership model
(native Blink/Chromium vs. launch/CDP configuration vs. JavaScript fallback).

The [Cloudflare detection review](docs/cloudflare-detection-review.md) records
the September 2026 runtime audit, including the UA client-hint gap, the active
unified-Chrome UA path, and proposed corrections to assumptions in this inventory.

## Design rule

```text
Intrinsic browser identity / cross-realm browser state
    -> Chromium / Blink / ANGLE / ChromeDriver native layer

Per-session configuration
    -> supported Chromium launch flags, prefs, or CDP configuration

Browser API emulation through JavaScript
    -> remove wherever possible; keep only in fallback stock-Chromium mode
```

Custom-build mode should rely on native browser state and supported
configuration. Stock-Chromium fallback may retain best-effort JavaScript
compatibility workarounds because the binary is not under our control.

## Inventory and ownership

| Signal | Custom-build ownership | Current implementation | Classification | Notes |
|--------|------------------------|------------------------|----------------|-------|
| `navigator.webdriver` | Native (Blink) | C++ patch makes `Navigator::webdriver()` return `false`; IDL left stock so the property exists | A | Must be present and `false` in all realms — the exact stock non-automated shape. An absent property is impossible on a real browser and was measured to fail Cloudflare managed challenges even with real human clicks. No JS getters. |
| `navigator.language` / `navigator.languages` | Native (Blink) + config | C++ patch `--stealth-navigator-languages=<list>`; `--accept-lang` and `--lang` also forwarded | A/B | Patch parses the switch value as the underlying language state for all contexts. `--lang` (Patch 10) keeps Intl.* defaults aligned with navigator.language. |
| `navigator.userAgent` | Native + config | Patch 6b: `--stealth-native-ua` suppresses the `Headless` product token inside `GetUserAgentInternal`, so no `--user-agent` switch is needed once the binary advertises it via `.stealth-manifest.json`; `--user-agent` remains the fallback for older binaries, and CDP `Emulation.setUserAgentOverride` for stock Chromium | A/B | The native path derives the UA from the real version/brand state, keeping it coherent across main frame, iframes, dedicated and shared workers. |
| `navigator.platform` | Native | Derived from UA / OS | A | No override. |
| `navigator.userAgentData` / UA-CH | Native | With Patch 6b active there is no `--user-agent` switch, so `GetUserAgentMetadata` no longer early-returns and high-entropy `sec-ch-ua-*` request headers and `navigator.userAgentData` are emitted coherently with the UA. The CDP override path sets `userAgentMetadata` explicitly. | A | This was the gap in the 2026 audit: `--user-agent` suppressed high-entropy UA-CH entirely, so the JS brand shims are no longer needed for the custom build. |
| DedicatedWorker identity | Native / config | Same process/flags as main; no custom JS prelude | A/B | `--user-agent` and `--accept-lang` propagate. |
| SharedWorker identity | Native / config | No custom JS wrapper | A/B | UA/languages should derive from common browser state. |
| Permissions API | Native / config | Fallback JS overrides `navigator.permissions.query` for notifications; custom build uses no JS | B | Use Chromium profile / CDP permissions. No fabricated objects. |
| `mediaDevices.enumerateDevices` | Native | C++ patch `--stealth-no-media-devices` returns an empty list | A | No JS shim. Native empty list is less fingerprintable than any fake or real device objects. |
| WebGL vendor / renderer | Native (ANGLE/GPU) | No spoof; WebGL `UNMASKED_VENDOR/RENDERER` reflect the actual ANGLE/GPU identity | A | In `--headless=new` the GPU process is disabled, so WebGL is unavailable. With a real display the natural ANGLE/adapter string is reported, matching the actual GL backend. |
| WebGPU adapter info | Not currently customized | Not patched | A | WebGPU is disabled in `--headless=new`. With a real display `navigator.gpu` is present but `requestAdapter()` returned no adapter in the test environment, so no WebGPU identity is currently exposable. If an adapter becomes available it will reflect the same underlying ANGLE/GPU identity, keeping WebGL and WebGPU coherent. |
| screen / window / outer size | Config | `--window-size`, CDP `setDeviceMetricsOverride`; `outerWidth/outerHeight` JS shim removed | B | Native `outerWidth`/`outerHeight` values are coherent with `--headless=new` and the chosen window size; the JS patch was removed after testing. Since #196 the values derive from the seed-selected hardware profile: the window is sized to the work area while the screen carries the physical dimensions. With Patch 20 the viewport also deducts browser chrome (87px) so inner < outer. |
| `screen.availWidth/availHeight` | Native (Blink) | Patch 18: `--stealth-screen-avail-size=<w>,<h>` carries the profile work area | A | The one geometry surface with no config channel (CDP metrics override has no avail parameters). |
| `screen.width/height`, `screen.availLeft/availTop` | Native (Blink) | Patch 20: `--stealth-screen-size=<w>,<h>` + `--stealth-screen-avail-pos=<x>,<y>` carry the physical resolution and work-area origin | A | Issue #200. Without renderer-side overrides, popups reported impossible geometry (avail larger than screen) because the CDP metrics override is per-target. avail origin models the profile panel layout (GNOME top panel vs KDE/tiling zero origin). |
| `window.screenX/screenY` | Native (Blink) | Patch 20: reports the work-area origin for maximized-shaped windows only | A | Sized popups and ordinary windows keep honest positions - a maximized window at the work-area origin is the coherent real-Chrome shape (measured in the #200 WM-truth audit). |
| CSS `device-width`/`device-height` media queries | Native (Blink) | Patch 20: `MediaValues` follows the profile resolution | A | Media queries otherwise exposed the real headless screen regardless of the CDP override, contradicting every JS surface. |
| inner/outer height delta | Config | CDP viewport deducts the measured 87px browser chrome from avail height (patched headless only) | A | Real maximized Chrome innerHeight = outerHeight - 87 exactly, constant across window sizes. Equating inner with avail was the incoherent shape. |
| `navigator.hardwareConcurrency` | Config | CPU affinity set to the profile core count; real value, worker-inherited | A | No patch needed - affinity cannot exceed host CPUs, so small hosts keep their real lower count. |
| `navigator.deviceMemory` | Native (Blink) | Patch 18: `--stealth-device-memory=<gb>` carries the profile RAM class | A | Chromium exposes real host memory power-of-two quantized (not capped at 8), contradicting low-core profiles on big hosts. |
| hardware/OS profile coherence | Config (Python) | One master seed per browser launch (`STEALTH_PROFILE_SEED`) deterministically selects a weighted pool profile; geometry/cores/memory derive from it | A | Issue #196. Eliminates cross-surface inconsistency by construction. Explicit config overrides individual values. |
| `navigator.storage.estimate()` quota | Native (Blink) | Patch 17: `--stealth-storage-quota[=<MiB>]`; bare switch derives byte-exact value from the master seed | A | Seed derivation reproduces the reference city64 construction byte-exactly; explicit MiB wins over seed. |
| Canvas/WebGL readback noise | Native (Blink) | Patch 21: `--stealth-noise` (opt-in via `STEALTH_NOISE=1` - v2 is also exactness-detectable, see #204 closing notes); edge-aware deterministic noise in `getImageData`, `toDataURL`/`toBlob`/`convertToBlob` and WebGL `readPixels` | A | Issue #204. v2 is content-aware: perfectly uniform content (solid fills) round-trips bit-exactly because real hardware is invariant there - any deviation is positive proof of manipulation to statistical detectors (v1 was caught by exactly this class). Noise hides in non-flat 4-neighborhoods only, adaptive density capped at 10 applications per 40 draws; alpha untouched; export paths force private pixel copies first - upstream zero-copy aliases live canvas memory. Below 8x8 the surfaces stay exact. Deliberately breaks reference-binary parity - yet the 2026-12-08 detector generation still catches it: constant DC audio and width-determined sibling offsets also render exactly on stock browsers, so noise on ANY exact-rendering content is positive proof of manipulation. Generation 3 may only noise content with no universal exactness property. |
| `measureText` width scaling | Native (Blink) | Patch 21: per-seed constant factor in `TextMetrics::InitFromShapedText` | A | Whole-text scaling only; the text-cluster range constructor is untouched so cluster widths stay consistent. |
| `getBoundingClientRect`/`getClientRects` shift | Native (Blink) | Patch 21: fraction-gated, position-keyed subpixel shift (units {-4..-1,+1..+4}/64px) on Element and Range x/y | A | v2: integer-origin rects stay exactly integer (real layout at integer positions is exactly integer); fractional positions get seed- and position-dependent shifts keyed on floored original x/y - the per-element variation breaks the uniform-shift signature v1 was detected by. Width/height stay exact; the zero rect of detached elements stays exactly zero (no-box sentinel); hit testing uses layout internals and is unaffected. |
| Offline audio render noise | Native (Blink) | Patch 21: additive +-5e-6 per-sample noise on nonzero samples in `OfflineAudioContext::OnChunkRendered`, clamped to +-1 | A | v2: exact-zero samples (digital silence) stay exactly zero - silence is perfectly invariant on real hardware, so noise there was pure detector surface with zero anti-fingerprinting benefit. Applied once before promise resolution so promise/event/`copyFromChannel` all agree. Application-requested sample rates are honored; above-unity content flattens to exactly 1.0 (clamp tradeoff). |
| visualViewport | Native (Blink) | C++ patch `--stealth-viewport-size` | B/A | Prevents `visualViewport` vs `innerWidth/innerHeight` mismatch in headless. May be removable if `--window-size` / CDP metrics are sufficient; under evaluation. |
| ChromeDriver CDC artifacts | Native (ChromeDriver) | C++ patch removes `cdc_*` alias injection from chromedriver | A | Prevent marker creation, not page-side cleanup. |
| `Event.isTrusted` | Native (input dispatch) | Global `--enable-trusted-synthetic-events` patch removed. Native CDP/ChromeDriver input stays trusted, JS-dispatched events stay untrusted. | A | Do not force `isTrusted=true` globally. |
| console method replacement | Fallback JS only | `stealth_fallback.js` wraps `console.log` | C | Low-value; keep only in fallback if necessary. |
| `speechSynthesis` fake voices | Fallback JS only | `stealth_fallback.js` inserts a fake voice | C | Low-value; fallback only. |
| `navigator.plugins` / `mimeTypes` | Fallback JS only | `stealth_fallback.js` fakes plugin/mime arrays | C | Low-value; fallback only. |
| `performance.now` | Stock Chromium | No patch. The external `deviceandbrowserinfo.com` timing signal is currently `true` for stock Chrome, the previous custom build, and the current custom build, so the native timing jitter patch (Patch 13) provided no reproducible improvement and was removed. |
| `Error.prepareStackTrace` guard | Removed after ablation | Previously a native V8 flag; reverted because stock V8 does not expose `Error.prepareStackTrace` and disabling the flag produced no regression | D | Do not re-add; the property is not present in stock Chromium 151. |
| `Function.prototype.toString` / descriptor disguises | Remove | Not present in current `stealth.js` | D | Do not re-add. |
| Worker / SharedWorker constructor wrappers | Remove from custom | Only `stealth_fallback.js` wraps `window.Worker` | C | Custom Chromium uses native state, no wrappers. |

## Custom build end state (target)

```text
Custom Chromium
|
├── Native patches
│   ├── webdriver / automation exposure
│   ├── ChromeDriver artifact prevention
│   ├── cross-realm identity propagation gaps
│   ├── coherent GPU identity (WebGL; WebGPU when needed)
│   └── narrow headless-only fixes (visualViewport, outer dimensions if no config exists)
│
├── Supported configuration / CDP
│   ├── UA + UA-CH
│   ├── locale / Accept-Language / --lang
│   ├── permissions
│   ├── viewport / screen
│   └── other session parameters
│
└── stealth.js
    (empty for custom Chromium — all defences are now native; the empty CDP
    injection could be removed, but the file is kept as a placeholder for any
    future JS-only defence that cannot be moved to the native layer immediately.)
```

## GPU architecture comparison

Collected with `tests/integration/test_gpu_architecture.py` on the local test
host (NVIDIA GeForce RTX 2080, driver 610.57.04).

| Configuration | Actual GL backend | WebGL `UNMASKED_VENDOR/RENDERER` | WebGPU | Coherence |
|---------------|-------------------|----------------------------------|--------|-----------|
| Custom build, `HEADLESS=true` (`--headless=new`) | `gl=disabled` (GPU process disabled) | No WebGL context | `navigator.gpu` present, `requestAdapter()` returns no adapter; feature status `disabled_off` | Coherent: all graphics disabled |
| Custom build, `HEADLESS=false` | `ANGLE (NVIDIA ... OpenGL 4.5)` | `Google Inc. (NVIDIA Corporation)` / `ANGLE (NVIDIA ...)` | `navigator.gpu` present, `requestAdapter()` returns no adapter | Coherent: WebGL matches the actual GPU; no WebGPU adapter exposed |
| Stock Chrome 151.0.7922.108, `HEADLESS=true` | `gl=disabled` | No WebGL context | Same disabled state | Coherent: all graphics disabled |
| Stock Chrome 151.0.7922.108, `HEADLESS=false` | `ANGLE (NVIDIA ... OpenGL 4.5)` | `Google Inc. (NVIDIA Corporation)` / `ANGLE (NVIDIA ...)` | `navigator.gpu` present, `requestAdapter()` returns no adapter | Coherent: WebGL matches the actual GPU; no WebGPU adapter exposed |

## Upgrade maintenance notes

- The default Patch 2 shape is `navigator.webdriver` present-but-false
  (`Navigator::webdriver()` returns `false`, IDL stock). This replaced the
  absent-property shape after live Cloudflare testing showed the absent
  property is a patched-binary tell. If upstream moves `navigator.cc` or the
  automation-information IDL, update `apply.py`.
- GPU identity is now coherent. In `--headless=new` the GPU process is
  disabled, so WebGL/WebGPU are unavailable and the identity is consistently
  "no GPU". With a real display the WebGL `UNMASKED_VENDOR/RENDERER` values
  expose the natural ANGLE/adapter string, matching the actual backend. The
  old `--use-gl=swiftshader` launch flag and the WebGL vendor/renderer spoof
  have been removed. Fallback (stock) Chromium still has a JS WebGL spoof for
  compatibility, but the custom build no longer uses it.
- Headless `outerWidth` / `outerHeight` / `visualViewport` patches are
  workarounds for specific headless-shell behavior. Re-evaluate after each
  major Chromium headless refactor. The `outerWidth`/`outerHeight` JS shim was
  removed in this audit; confirm during the next full integration run.
- `mediaDevices.enumerateDevices` is now handled by the `--stealth-no-media-devices`
  native patch (Patch 11). No JS fallback should be re-added.
- Launch configuration: Chrome treats repeated `--disable-features` switches as
  replace-not-merge, so `_build_chrome_options` collects every intended feature
  into one switch. The proxy-manager extension is only loaded when a proxy is
  configured (or the driver is session-scoped).
- `STEALTH_OMIT_FLAGS` (comma-separated switch names without dashes) omits
  switch-gated patches at runtime — ablation of `--stealth-viewport-size`,
  `--stealth-navigator-languages`, `--stealth-no-media-devices` and
  `--stealth-native-ua` needs no rebuild.
- Build provenance: the self-hosted build writes `.stealth-manifest.json`
  next to the binary (Chromium version/revision, patch IDs, `apply.py` and GN
  args hashes, binary hashes). The runtime reads it to gate binary-dependent
  behaviour such as `--stealth-native-ua`, so the Python side is safe to deploy
  before the rebuilt binary exists.
- `FLARESOLVERR_WEBDRIVER_ABSENT_PROPERTY=1` build variant (ablation only):
  Patch 2 gates the IDL attribute on `[RuntimeEnabled=AutomationControlled]`
  so the property is absent entirely; the manifest then lists `webdriver-idl`
  and the runtime passes `--disable-blink-features=AutomationControlled`.
