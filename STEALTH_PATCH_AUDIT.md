# Stealth Patch Justification Audit

This reference was extracted from `AGENTS.md` so the always-on project
instructions stay within the agent context budget. It is detailed evidence
and audit history, not a document that needs to be loaded for every task.

Last full no-Patch-3 bot-web-challenge baseline saved by `test_bot_challenge.py` to
`FLARESOLVERR_CHALLENGE_FULL` (e.g. `/tmp/p3_ablation/no_p3_no_swiftshader_challenge_full.json`)
when run against the current custom Chromium build. Verdict: `human`, risk `low`,
zero medium/strong/hard findings, `timing:integrity` passed,
`hasCrossRealmInconsistency` passed, `hasSyntheticEventTrustedInvariant` passed.

Remaining native patches in `chromium-patches/patches/apply.py` and their status:

| Patch | Signal | Justification | Runtime ablatable? | Notes |
|-------|--------|---------------|--------------------|-------|
| 2 | `navigator.webdriver` present, `false` | Stock non-automated browsers expose the property returning `false`; an absent property is impossible on a real browser and was measured to fail Cloudflare managed challenges even with real human clicks | No (C++ patch) | Required. Default since the wdfalse validation: `Navigator::webdriver()` returns `false`, IDL left stock (manifest `webdriver-false`). Ablation variant `FLARESOLVERR_WEBDRIVER_ABSENT_PROPERTY=1` restores the absent-property shape (manifest `webdriver-idl`) and requires `--disable-blink-features=AutomationControlled`. |
| 3 | WebGL vendor/renderer | Was intended to hide headless/container GPU strings | No (C++ switch read) | **Removed after ablation.** In `--headless=new` the GPU process is disabled, so the patch is dormant. With a real display it forced an `Intel` identity over the actual NVIDIA/ANGLE backend, creating a cross-API incoherence. Removing it restores the natural ANGLE/GPU identity and the `bot-web-challenge` verdict did not change. |
| 6 | `HeadlessChrome` → `Chrome` in UA | `HeadlessChrome` token in `navigator.userAgent` is a strong signal | No (constant string) | Required unless using non-headless mode. |
| 6b | `Headless` product token in unified UA | `GetUserAgentInternal` prepends `Headless` to the UA product even when `HeadlessChrome` is renamed; also `--user-agent` suppresses `GetUserAgentMetadata` (no high-entropy UA-CH) | Yes (`--stealth-native-ua`) | Gated at runtime by the binary manifest (`native-ua` patch ID). Only passed when the manifest advertises it; otherwise `--user-agent` fallback stays. |
| 7 | `visualViewport` matches `innerWidth/Height` | Headless can expose visual/layout viewport mismatch | Yes (`--stealth-viewport-size`) | Ablate by not passing the switch. |
| 8/10 | `navigator.languages` / ICU locale | Headless may return `[]` or OS-only locale, mismatching `Accept-Language` and `Intl` | Yes (`--stealth-navigator-languages`) | Ablate by not passing the switch; watch `navigator.languages` and `Intl` consistency. |
| 9 | Forward stealth switches to renderers | Required for any switch-based patch to reach workers/iframes | No (mechanical) | Required infrastructure. |
| 11 | `enumerateDevices()` returns empty | Headless may expose default/fake media devices | Yes (`--stealth-no-media-devices`) | Ablate by not passing the switch; watch `hasInconsistentMediaDevices`. |
| 12 | Remove ChromeDriver CDC alias | `window.cdc_*` is a well-known automation marker | No (chromedriver source patch) | Required while any ChromeDriver path is used. |
| 15 | CDP input-event timestamp perturbation | CDP-synthesized input arrives with continuous microsecond-precision timestamps aged <1ms, while OS-level input is measurably aged and shaped differently - behavioral collectors can classify CDP input from a handful of events | Yes (`--stealth-input-timing`, default-on via `STEALTH_INPUT_TIMING` (`=0` ablates)) | Default-on (issue #195 promotion). Reproduces the exact primitive recovered from a reference proprietary Chromium build: pure function of the live monotonic clock (xor-folded halves, one Numerical Recipes LCG step, positive 0-2999us offset), no quantization or clamping; future and non-monotonic adjacent timestamps are intentional. Explicit client timestamps bypass untouched. Validated by same-binary ablation (43/57 future-timestamped events enabled vs 0 stock) and byte-exact explicit-ts preservation. Does not affect the deviceandbrowserinfo `isAutomatedWithCDP`/`hasInconsistentTimingResolution` verdicts - those are console-serialization session detection and clock-resolution checks, not input timing. |
| 16 | CDP input construction fidelity (mouse pressure, DOM key code, debugger modifier bit) | Stock CDP input exposes `pointerdown.pressure` exactly 0 and empty `keydown.code` for keys sent without an explicit CDP `code` - shapes real hardware never produces; `kFromDebugger` is ORed into every CDP-dispatched event | Yes (`--stealth-input-fidelity`, default-on via `STEALTH_INPUT_FIDELITY` (`=0` ablates)) | Default-on (issue #195 promotion). Three behaviors reproduced from a reference proprietary Chromium build: mouse `force` is quiet NaN when the client omits it so blink derives realistic pressure (0.5 pressed / 0 released); a US-layout DOM code is synthesized via `ui::UsLayoutDomKeyToDomCode` when `code` is omitted (general form, unlike the reference's text-absent-only path); the debugger bit is masked at the renderer boundary in `PointerEventFactory::Create`. The strip is binary-parity: no renderer consumer of the bit exists in stock Chromium, so it is inert by construction, and browser-process plumbing keeps the bit (injection-time stripping would alter real behavior). Explicit client force/code pass through byte-exact. Validated by same-binary ablation (pressure 0 vs 0.5, `code=''` vs `'Enter'`) and end-to-end in CI via the experimental-stealth-flags job. |
| 22 | Coalesced-event fabrication for CDP pointer input | Stock CDP input yields `getCoalescedEvents().length == 1` on every pointermove - one-at-a-time CDP dispatch never queues enough for real coalescing, while hardware at 125-1000Hz polling always coalesces several moves per 60Hz frame; the singleton batch is a hard automation signal no timestamp jitter can fix | Yes (`--stealth-input-coalescing`, opt-in via `STEALTH_INPUT_COALESCING=1`) | Opt-in experimental (issue #195 Layer 3): fabrication injects fabricated input events into pages - the riskiest input surface. Reproduces the reference binary's `PointerEventFactory::Create` patch: 3-5 total entries per move, positions lerp-interpolated along the previous->current movement vector with +-0.15px per-axis jitter, timestamps spread backwards inside the prior 16ms frame, the trailing entry staying the real event. Entries are full copies of the real event with only position/timestamp overridden, so buttons/pointer identity/modifiers are consistent by construction. Seeded from the master profile seed (embedded SuperFastHash, two interleaved LCG streams) - deterministic per identity per movement; the exact reference interleaving is unrecoverable so the scheme is validated on the spec's measurable invariants. Oracle: `tests/unit/coalescing_reference.py` (bit-exact vs the compiled header in the shim harness); runtime validation: the fabrication arm of `tests/integration/test_input_coalesced.py`. |
| 17 | `navigator.storage.estimate()` quota exposes the real disk-derived value | Container/VM hosts leak their environment through unusual quota sizes (small Docker volumes or huge host disks); fingerprinting scripts read the estimate surface directly | Yes (`--stealth-storage-quota[=<MiB>]`, opt-in via `STEALTH_STORAGE_QUOTA`) | Opt-in experimental. Reproduces the reference proprietary Chromium build's quota normalization at the renderer-side estimate resolution point (`QueryStorageUsageAndQuotaCallback` - the same surface the reference patches). Explicit MiB override is byte-exact (`n << 20`; 1024 -> 1073741824, matching the reference dynamic check); the bare switch applies the seed-derived deterministic value inside the reference's 400-600MiB range. Since #196 the bare-switch default is derived from the master profile seed (`--stealth-profile-seed`) byte-exactly reproducing the reference construction (seed 12345 -> 527953376, seed 54321 -> 594197555) with a fixed 503 MiB fallback when no seed is present; explicit MiB takes precedence over the seed. Documented deviations: legacy quota callbacks and the IndexedDB backing-store estimate path not covered in v1. Validated by same-binary ablation (real 10GiB disk-derived vs 527433728 bare vs 1073741824 explicit) and end-to-end through the production pipeline in the experimental-stealth-flags job (manifest-aware hard-fail once :latest carries the patch). |
| 18 | `screen.availWidth/availHeight` expose the full screen height (no panel deduction) and `navigator.deviceMemory` exposes the real host memory | A paneled desktop's work area is smaller than its screen, and a 4-core laptop profile cannot pair with a 32GB memory report - both are cross-surface incoherence tells of the class #196 eliminates | Yes (`--stealth-screen-avail-size=<w>,<h>` / `--stealth-device-memory=<gb>`, passed automatically from the profile; `STEALTH_OMIT_FLAGS` ablatable) | Part of the coherent hardware profile architecture (#196). Values come from the seed-selected profile: avail size = screen minus panel (maximized-window coherence requires innerHeight <= availHeight), deviceMemory = profile RAM class verbatim (Chromium exposes real host memory power-of-two quantized, NOT capped at 8 - measured 32 on a 32GB host). The Device-Memory client hint header is a separate surface not covered, matching the reference's patch-site choice. Requires the post-#196 browser rebuild; the runtime gates the switches on the `screen-avail` manifest entry. |
| 19 | Resource-timing DNS fields expose the proxy-routed shape (zero-duration DNS with broken `domainLookupEnd == connectStart` equality on fresh proxied connections) | The measured compatibility baseline (#197 evidence) showed direct first-contact navigations always carry positive DNS durations with spec-authentic `dnsE == conS`, while proxied first contacts show exactly-zero DNS with the equality broken - a structural proxy tell | Yes (`--stealth-net-timing`, opt-in via `STEALTH_NET_TIMING`; `STEALTH_OMIT_FLAGS` ablatable) | Opt-in experimental. Narrow trigger derived from the baseline: synthesis fires only for the proxied signature (fresh non-reused connection, positive connect duration, no recorded DNS phase, non-IP-literal host) - authentic direct shapes, reuse/preconnect collapse, and cache hits are never touched, because zero-DNS is legitimate direct behavior for those populations. Reference-exact rolling `h*31+c` host hash XORed with the master profile seed (`--stealth-profile-seed`); positive deterministic per-host offsets in the reference ranges (start ~0.5-3.06ms, duration ~0.5-8.1ms); `connectStart` reports the synthesized `domainLookupEnd`, restoring the spec-authentic equality, and the synthesized lookup end is hard-clamped below the real connect end so connect duration stays nonnegative. Unseeded fallback is constant-zero: a per-process random seed would hash the same host differently across renderer processes of one browser - a coherence leak worse than constant offsets. Validated by same-binary ablation through the proxy fixture with real external navigations (ablated: zero-DNS + broken equality; enabled: start 1.415-2.984ms / duration 4.2-5.9ms / exact equality), byte-identical seeded determinism across processes, per-host distinctness, unseeded cross-process coherence. Loopback-proxy navigations cannot exercise the trigger (chromium times only the loopback hop), so the integration test requires external network + the proxy fixture and skips cleanly without them. |

Patches already removed: 1 (trusted synthetic events), 13 (`performance.now` jitter), 14 (`Error.prepareStackTrace` guard), plus the switch-forwarding Patch 9b for Patch 13.

## Audit Findings (graphics, locale, viewport)

### Graphics / GPU identity

Run `tests/integration/test_gpu_architecture.py` to collect the data saved to
`FLARESOLVERR_GPU_DIAG` (default `/tmp/gpu_architecture_<variant>.json`).

- **Headless (`--headless=new`) custom build**: the GPU process is disabled,
  but WebGL works in-renderer via SwANGLE — Chrome injects
  `--use-angle=swiftshader-webgl` into renderer command lines. This requires
  `vk_swiftshader_icd.json` + `libvulkan.so.1` next to `libvk_swiftshader.so`
  in the shipped binary directory; before they were packaged, `getContext`
  returned `null` and the GPU process exited during init
  (`vk_renderer.cpp` Vulkan error -3). With them, headless reports the same
  `SwiftShader Device (Subzero)` renderer as stock headless Chromium.
  WebGPU remains unavailable. Note: `--no-zygote` cannot be combined with a
  hardware-GPU path (`--enable-gpu`) since the zygote spawns the GPU
  process; the default launch keeps `--no-zygote` and relies on SwANGLE.
- **Headless stock Chrome 151.0.7922.108**: same disabled GPU state;
  `navigator.webdriver` is `false` (same as the current custom build's
  present-but-false shape) and
  `enumerateDevices` returns 3 default devices unless the fallback JS is active.
- **Headed custom build (`HEADLESS=false`) on the test device**: the actual
  backend and WebGL `UNMASKED_VENDOR/RENDERER` now agree, both reporting
  `ANGLE (NVIDIA Corporation, NVIDIA GeForce RTX 2080/PCIe/SSE2, OpenGL 4.5.0)`
  / `Google Inc. (NVIDIA Corporation)`. This makes the graphics stack internally
  coherent. `navigator.gpu` is present but `requestAdapter()` returned no adapter
  in the test environment, so no WebGPU identity is currently exposable.

### Locale / language

- Custom build with `--stealth-navigator-languages=en-US,en` keeps
  `navigator.languages`, `navigator.language`, `Intl.DateTimeFormat`, and worker
  contexts at `en-US` consistently.
- Stock headless shows `de-DE,de` in the DedicatedWorker while main/iframe report
  `en-US,en`, demonstrating a cross-realm language inconsistency that the custom
  patch fixes.

### Viewport / screen

- Custom headless: `outerWidth/Height = 1920/1080`, `innerWidth/Height =
  1920/1080`, `visualViewport = 1920/1080`, `screen = 1920/1080`.
- Stock headless: `screen = 800/600`, `inner = 1920/993`, `outer = 1920/1080`,
  `visualViewport` matches `inner`. The custom CDP/flag configuration keeps a
  more consistent desktop-like viewport.

