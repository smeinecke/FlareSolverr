# Agent Notes

## Project

FlareSolverr is a proxy server that uses Chromium (custom-patched or stock via `undetected_chromedriver`) to bypass Cloudflare / DDoS-GUARD challenges. The main source lives in `src/flaresolverr/`.

## Git

- Never pass `-c user.name`/`user.email` to git commands: the repo config carries the correct identity and plain `git commit` picks it up.

## Verification

Run the test suite before finishing work:

```bash
# Full local validation (format, lint, typecheck, bandit, vulture, tests)
uv run make

# Unit tests only (default; integration tests are excluded by pyproject addopts)
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/unit

# Bot challenge integration test (requires the custom Chromium build)
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/integration/test_bot_challenge.py -m integration -s

# Integration JS-injection tests (requires a running server and httpbin on 127.0.0.1:8080)
# The duplicate-basename issue with tests/unit/test_js_injection.py is fixed by renaming
# the integration file to tests/integration/test_js_injection_integration.py.
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/integration/test_js_injection_integration.py -m integration -v
```

Integration tests are marked `integration` and excluded by default (`addopts = "-m 'not integration'"`).

For the full `tests/integration/test_api.py` suite, start `go-httpbin` on `127.0.0.1:8080`:

```bash
docker compose -f docker-compose.integration.yml up -d go-httpbin
```

The companion `bot-web-challenge` project uses:

```bash
npm run typecheck
npm run test
npm run build
```

## Key Architecture

- `src/flaresolverr/flaresolverr_service.py` — HTTP API and session lifecycle.
- `src/flaresolverr/services/` — pluggable challenge modules (`cloudflare`, `ddos_guard`, `powblock`, `brave`, `fcaptcha`, `privatecaptcha`, `altcha`); the active set is `enabledServices` (default: cloudflare+ddos_guard+powblock+fcaptcha+privatecaptcha+altcha, shared `sessions.DEFAULT_ENABLED_SERVICES`). `altcha.py` handles ALTCHA proof-of-work widgets (v3): detects the upgraded `<altcha-widget>` light-DOM root `.altcha[data-state]`, clicks the checkbox with human-like input (keeps the optional HIS `untrusted` counter at zero), falls back to the element's `verify()` method for hidden modes, and surfaces the hidden-input payload as `solution.altcha_payload`. v2-legacy widgets render inside a closed shadow root and are not detected. `powblock.py` handles POWBlock proof-of-work gates (e.g. `mangadex.org/edge/challenge`): detects the hidden `pre#c/#d/#h` markup, mines `SHA-<h>(token+n)` for `d` leading zero bits in Python (~1.5 MH/s, difficulty 20 ≈ 1s) and submits `?powblock=<n>&pbchal=<token>` (token appended raw - the server rejects percent-encoding). The page's own JS is never relied on: `navigator.webdriver` or a `HeadlessChrome` UA sends it into an endless solve loop, so it cannot be waited out on non-stealth backends. `fcaptcha.py` handles FCaptcha (WebDecoy) checkbox widgets: detects a visible unsolved `.fcaptcha-checkbox[role=checkbox]` (solved/verified widgets do not re-detect), clicks it via `_human_like_click`, polls `FCaptcha.getResponse`/`input[name=fcaptcha_token]` for the token and stashes it as `driver._flaresolverr_fcaptcha_token` so `_build_challenge_result` exposes `solution.fcaptcha_token`. Invisible-mode FCaptcha is application-driven (site submit handler calls `FCaptcha.execute`) - drive it with request actions; it is intentionally not auto-solved. `privatecaptcha.py` handles PrivateCaptcha (proof-of-work, blake2b/argon2id solved client-side in WASM workers): detects a constructed but unverified widget, clicks `input#pc-checkbox` inside the `<private-captcha>` open shadow root (selenium-only piercing via the raw element; playwright/camoufox fall back to the documented `privateCaptcha.autoWidget.execute()` API, which produces an identical token since solving is purely local), and harvests the token via `privateCaptcha.getResponse()`/hidden solution input into `solution.privatecaptcha_token`. There is no behavioral scoring - the puzzle is the proof - but client-hint automation flags (`navigator.webdriver`, cdc_*, headless UA, untrusted activation events) are sent at puzzle-fetch time, so the trusted-click path matters on unpatched stacks.
- `src/flaresolverr/utils.py` — Chrome start-up, options, stealth flag handling, proxy extension, custom-Chromium debugger connection.
- WebRTC UDP leak protection (issue #198): chromium ICE traffic bypasses HTTP/SOCKS5 proxies entirely (measured on stock and custom builds - STUN binding requests egress direct while HTTP transits the proxy), exposing the real host egress in srflx candidates. The proxy-manager extension therefore carries the `privacy` permission and pins `webRTCIPHandlingPolicy` to `disable_non_proxied_udp` whenever `fixed_servers` is applied (and back to `default` on direct), so protection follows every proxy state transition atomically - including mid-session mutations - with no python-side tracking. Cost: zero ICE candidates / dead WebRTC on proxied sessions, the authentic shape of browsers behind UDP-less proxies. Default-on via `STEALTH_WEBRTC_UDP_PROTECTION`; opt-out rewrites the flag in the per-launch extension copy. Backends without the extension (seleniumbase, playwright, camoufox) refuse proxied drivers while enabled - fail-closed, since they cannot deliver protection. Validation: `docker compose -f docker-compose.webrtc-test.yml up -d` brings up the self-contained fixture network (STUN logger, probe origin, proxy on fixed 172.30.0.x addresses); `tests/integration/test_webrtc_udp_protection.py` asserts wire silence plus zero candidates when protected, and the leak's return when ablated.
- `src/flaresolverr/stealth.js` — minimal JS-only CDP-injected patches for custom Chromium.
- `src/flaresolverr/stealth_fallback.js` — CDP/fingerprint evasion for stock Chromium (i386/ARM where custom binary is unavailable).
- `src/flaresolverr/chrome/chrome` — default custom patched Chromium binary.
- `chromium-patches/patches/apply.py` — applies C++ source patches for custom Chromium builds. `--print-patch-ids` lists patch IDs; `--write-manifest <path>` emits `.stealth-manifest.json` build provenance (the remote workflow writes it next to the binary; the runtime reads it to gate `--stealth-native-ua`).
- `src/flaresolverr/build_package.py` — standalone release packaging. Linux tarballs extract `/opt/chromium` from `ghcr.io/smeinecke/chromium-stealth` (`CHROMIUM_STEALTH_IMAGE` env override, default `:latest`; `PACKAGE_STOCK_CHROMIUM=1` forces the snapshot CDN fallback) so the package ships the patched binary with working SwANGLE WebGL, `.stealth-patched`, and `.stealth-manifest.json`. Windows zips always use a stock snapshot — no Windows stealth build exists. All data files (`chrome/`, `stealth*.js`, `proxy_extension/`) must be added under the `flaresolverr/` destination prefix — frozen `__file__` resolves to `_internal/flaresolverr/`, so a bare `chrome` target is invisible to `get_chrome_exe_path()`.
- Frozen Linux multiprocessing is import-order-sensitive: `multiprocessing.freeze_support()` in `flaresolverr.py` must run before vendored `undetected_chromedriver` imports. Python 3.14 uses forkserver/resource-tracker helpers that re-enter the frozen executable; reaching the hook only inside the `__main__` block is too late and recursively respawns the server.
- Custom Chromium auto-detection must use `.stealth-patched` adjacent to the browser/driver actually being launched (resolving symlinks). Do not key it to a hard-coded host path such as `/opt/chromium`: a host extraction can otherwise make a stock PyInstaller package run the wrong startup path.

## CI release automation

- `.github/workflows/backend-updates.yml` runs daily and compares the newest Chromium stable version with the `org.opencontainers.image.version` label of `ghcr.io/smeinecke/chromium-stealth:latest`. It dispatches `build-chromium-selfhosted.yml` only when the image is behind and avoids duplicate dispatches while a master build is queued or running.
- `build-chromium-selfhosted.yml` has no independent schedule. Master builds publish production tags and directly dispatch `release-docker.yml` (`refresh_latest_release=true`) plus `refresh-release-binaries.yml`; non-master builds get `-dev-<sha>` tags unless `publish_production_tags` is explicitly enabled, so experimental branches cannot overwrite `:latest` by accident.
- `refresh-release-binaries.yml` intentionally overwrites the Linux/Windows assets on the latest release. It builds the release tag source and overlays the default-branch `build_package.py` only when the release is too old to contain dynamic stock-Chromium snapshot resolution.

## Failure diagnostics

- Challenge/resolve timeouts raise `ChallengeError` with a `details` object: `failureKind` (`challenge_timeout`, `challenge_denied`, `nav_error`, `browser_crash`, `solver_timeout`) plus bounded evidence — final document status/`cf-mitigated`/`cf-ray`/redirect chain from the performance log, `_cf_chl_opt` fields, cookie names (never values), browser/driver versions, launch args, screenshot.
- Performance logging (`goog:loggingPrefs`) is enabled for every driver, not just sessions/`recordHar` requests. Keep `get_performance_log`/`get_document_response_evidence` best-effort — some drivers/test doubles don't expose `get_log`.
- `request.post` + `postDataRaw` stores the XHR status/headers/body in window globals *and* stashes the completed result on the driver object (`_flaresolverr_raw_post_result`) so a later navigation cannot wipe it; empty bodies are preserved, and `cf-mitigated: challenge` responses are marked `challenged` rather than reported as solved (including under `returnOnlyCookies`). The same `challenged` flag is set when the top-level document exchange or `sessions.fetch` response carries `cf-mitigated: challenge` or `x-vercel-mitigated: challenge`, or when the body looks like a WAF challenge page (`_cf_chl_opt`, `cf-challenge`, `Just a moment`, `Vercel Security Checkpoint`, `/__ray_static/` for Hetzner HeRay) — see `_is_challenge_response`/`_looks_like_challenge_html`. The heuristic is applied to the final `page_source` body too, not just raw-POST/fetch payloads.
- `solution.status`/`solution.headers` for `request.get`/`request.post` come from the real top-level document exchange via `get_document_response_evidence` (one shared perf-log drain with HAR, captured *after* request actions/waits so action-triggered navigations are reflected). `status` is `null` when unknown or when the exchange cannot be tied to the main frame (`mainFrameIdentified: false`) — never a fabricated 200 — and `set-cookie` is filtered from `headers`.
- `sessions.fetch` runs an in-page `fetch()` with `mode: 'same-origin'` by default (cross-origin redirects become network errors — a 307/308 cannot forward body/headers off-origin); `allowCrossOriginRedirect: true` switches to CORS mode and reports `crossOriginRedirect` instead of failing. It raises the driver script timeout to `timeoutMs + 10s` and updates `session.request_count`/`touch()` — see API.md.
- On request timeout/failure, `_resolve_challenge` calls `_abort_pending_raw_post` so a still-running raw-POST XHR cannot mutate session state after the API returned.

## Learned Configuration

- Set `STEALTH_MODE=standard` to use the custom patched Chromium with active stealth.
- `get_webdriver()` starts custom Chromium manually (`subprocess.Popen`) and connects via the remote-debugging port to avoid `chromedriver` adding `--enable-automation`.
- `proxy_ext_dir` and `user_data_dir` are cleaned up in `get_webdriver()` if Chrome fails to start.
- UA is handled natively once the binary advertises Patch 6b in `.stealth-manifest.json` (`--stealth-native-ua` removes the `Headless` token inside `GetUserAgentInternal`, restoring coherent high-entropy UA-CH). On older binaries the `--user-agent` CLI switch remains the fallback — it is used instead of CDP `Emulation.setUserAgentOverride` so the UA is consistent across main, dedicated worker and shared worker contexts.
- The Cloudflare resolver must not run heavy challenge-state probes early: `_probe_challenge_state`'s DOM walk forces layout on the live challenge page and measurably stalls Turnstile auto-verification. `resolve()` waits `CHALLENGE_PROBE_GRACE` seconds (default 12) before probing or clicking, then rate-limits probes to once per 5s; automatic challenges pass in ~4s undisturbed. `page_source` reads are cheap enough to keep during grace (needed for early hard-block detection).
- On Camoufox/Firefox the managed-challenge widget mounts inside a closed shadow root: `document.querySelectorAll('iframe')` returns 0 while `window.frames.length` is 1. The probe reports `hiddenFrameCount = window.frames.length - DOM frame elements`; a positive count is treated as an interactive control so the TAB+SPACE verify click is attempted (verified: clears the scrapingcourse.com interstitial on Camoufox). On Playwright's Chromium the widget never mounts at all (`window.frames.length == 0`) — that failure is upstream of detection.
- `window.frames` shadow-frame exposure is version-dependent: Firefox 135 (Camoufox 0.4.x) counts shadow iframes, Firefox 156 (Camoufox 0.5.x) no longer does — a shadow-mounted widget produces a bare probe (zero markers) there. As a last resort `resolve()` allows the TAB+SPACE keyboard path after the first bare probe (`no_marker_streak >= 2`); on a confirmed CF challenge page the keys are inert when no widget exists, and `verifying`/`success` states still suppress clicks.
- `wait_for_page_stable`/`retry_driver_read` treat navigation-race eval errors from every driver family as transient (`_is_navigation_race_error`): Selenium's "no such execution context"/"aborted by navigation" and Playwright's "Execution context was destroyed, most likely because of a navigation" — without this Camoufox throws a 500 right after a successful challenge solve.
- `--stealth-navigator-languages` and `--stealth-viewport-size` custom switches are forwarded by `apply.py` to renderer processes. Patch 20 (`screen-geometry`) natively aligns `screen.width/height`, `screen.availLeft/availTop`, maximized-window `screenX/screenY` and CSS `device-width/height` media queries with the profile via `--stealth-screen-size`/`--stealth-screen-avail-pos`; the CDP viewport override deducts 87px of browser chrome on patched headless binaries (issue #200).
- Patch 21 (`fingerprint-noise`, issue #204) applies deterministic seeded noise to canvas/WebGL pixel readbacks, `measureText` width, Element/Range rect x/y, and offline-audio renders. The v2 construction is content-aware - a deliberate break with the reference binary, whose content-blind v1 noise is statically detectable (bot-web-challenge `hasCanvasSolidFillNoise`/`hasGeometryReadbackNoise`/`hasAudioSilenceNoise` fired on production within a day of the v1 rollout): perfectly-invariant content round-trips bit-exactly, so readback-analysis detectors have nothing to fire on. Solid/uniform fills and exact-zero audio samples stay exact; canvas/WebGL noise hides in non-flat pixel neighborhoods (edge-aware, adaptive density capped at 10 applications per 40 draws); integer-origin rects stay exactly integer while fractional positions receive position-keyed shifts; `measureText` keeps the uniform factor. Opt-in only (`STEALTH_NOISE=1` on any patched binary): the detector evolution of 2026-12-08 (`hasSiblingLayoutIncoherence`/`hasAudioConstantDCNoise`/sharp-edge exactness probes) catches v2 as well - constant DC audio and width-determined sibling offsets also render exactly on stock browsers, so ANY noise on exact-rendering content is positive proof of manipulation in principle. A viable generation-3 design may only noise content with no universal exactness property (complex textured pixels, non-constant waveforms) - which is what fingerprinting scripts actually render, so the restriction costs little. Until that redesign exists, noise stays available for threat models without readback-analysis detectors but never activates by default. Positions/bits/shifts derive from the master seed through the libc++ city64 chain; the python mirror lives in `stealth_profile.cityhash64_libcxx` and `tests/unit/noise_reference.py` is the prediction oracle. Canvas export paths force private pixel copies before noising - upstream zero-copy aliases live canvas memory. Noise never touches alpha, gates below 8x8, keeps detached-element rects exactly zero, and clamps audio to +-1. NOT idempotent by design: repeated readbacks of changing content re-derive noise per redraw. Runtime validation: `tests/integration/test_fingerprint_noise.py` compares byte-exactly against predictions across same-seed/cross-seed/ablation arms (requires the v2 manifest marker).
- `navigator.hardwareConcurrency` is kept at a plausible value via CPU affinity (`_limit_cpu_affinity`) rather than JS patching.
- Issue #196 (coherent hardware/OS identity): one master seed per browser launch deterministically selects a weighted hardware profile (`src/flaresolverr/stealth_profile.py`); geometry (`--window-size` + CDP metrics override), core count (CPU affinity) and the native `--stealth-screen-avail-size`/`--stealth-device-memory`/`--stealth-profile-seed` switches all derive from the same profile. Pin `STEALTH_PROFILE_SEED` for reproducibility; unset means random per launch (logged at info level). The window is sized to the work area (`width x height-panel`) while CDP `screenWidth/Height` carry the physical dimensions - innerHeight must never exceed availHeight on a paneled desktop. `random.Random(seed)` weighted selection means pool edits change the seed-to-profile mapping (documented in the pool: seeds identify entries only per pool version).
- `performance.now()` uses stock Chromium behavior. The native timing jitter patch (Patch 13) was removed after ablation showed no reproducible difference from stock Chrome on the external timing signal and no internal regression.
- `Error.prepareStackTrace` uses stock V8 behavior; the non-writable property patch was removed after ablation.
- `navigator.mediaDevices.enumerateDevices` is handled natively by the `--stealth-no-media-devices` C++ patch (Patch 11). No JS shim is used.
- GPU / graphics identity is collected by `tests/integration/test_gpu_architecture.py` using CDP `SystemInfo.getInfo` and cross-realm page probes. The native WebGL vendor/renderer spoof (Patch 3) and the stale `--use-gl=swiftshader` flag have been removed; the custom build now exposes the natural ANGLE/GPU identity. In `--headless=new` the GPU process is disabled, but renderer-side WebGL works via SwANGLE (same as stock headless, requires `vk_swiftshader_icd.json` + `libvulkan.so.1` shipped next to `libvk_swiftshader.so`); WebGPU remains unavailable. With a real display WebGL `UNMASKED_VENDOR/RENDERER` match the actual backend, making the graphics stack internally coherent.

## External Checks

The `bot-web-challenge` integration tests (`test_bot_challenge.py`) pass with only a `weak` `outer-eq-inner` finding and an `info`-level `runtime-api:integrity` finding for a page-local `console.log` wrapper.

`https://deviceandbrowserinfo.com/are_you_a_bot` has recently started reporting `isAutomatedWithCDP: true` and `hasInconsistentTimingResolution: true` for this environment; both signals also appear with stock Chrome and with previous custom builds, so they are not regressions from the current patch configuration. A no-Patch-13 ablation confirmed the same `bot-web-challenge` verdict and cross-realm consistency, so the native `performance.now()` jitter patch was removed.

Additional integration tests:

```bash
# Cloudflare challenge matrix: same targets across attachment/display arms
# (manual headless/headed, uc-chromedriver, zero-CDP --dump-dom); records
# Ray-ID-level results to FLARESOLVERR_CF_MATRIX (default /tmp/cf_challenge_matrix.json)
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/integration/test_cf_challenge_matrix.py -m integration -s

# Cross-vendor WAF matrix: non-CF challenge systems (Vercel checkpoint, HeRay,
# Anubis, DataDome, PerimeterX) per DRIVER_BACKEND; records verdicts to
# FLARESOLVERR_WAF_MATRIX (default /tmp/waf_challenge_matrix.json).
# Targets via WAF_MATRIX_TARGETS, backends via WAF_MATRIX_BACKENDS.
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/integration/test_waf_challenge_matrix.py -m integration -s

# Event.isTrusted regression and cross-realm browser consistency
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/integration/test_event_istrusted.py tests/integration/test_browser_consistency.py -m integration -s

# GPU / graphics identity diagnostic (custom build; compare with stock via CHROME_EXE_PATH / GPU_DIAG_VARIANT=stock)
PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard uv run python -m pytest tests/integration/test_gpu_architecture.py -m integration -s
```

The consistency diagnostic lives in `src/flaresolverr/diagnostics.py` and is
invoked by `diagnostics.collect_browser_consistency(driver, page_url=...)`.
It should be run against an http/https origin (not `data:`) so that
Worker/SharedWorker construction and `navigator.userAgentData` are available.

## Patch Justification Audit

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

## Stealth Design

See `STEALTH_DESIGN.md` for the full ownership inventory of every stealth
mechanism (native Chromium vs. launch/CDP configuration vs. JavaScript
compatibility workaround).
