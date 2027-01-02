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
- `src/flaresolverr/services/` — pluggable challenge modules (`cloudflare`, `ddos_guard`, `powblock`, `brave`, `fcaptcha`, `privatecaptcha`, `altcha`, `careerjet`); the active set is `enabledServices` (default: cloudflare+ddos_guard+powblock+fcaptcha+privatecaptcha+altcha+careerjet, shared `sessions.DEFAULT_ENABLED_SERVICES`). `careerjet.py` handles the Careerjet hidden-captcha interstitial (issue #256, upstream FlareSolverr#1823): detects `script/iframe[src*="captcha.careerjet.net"]` or the inline `cj_captcha_callback` hook, clicks a rendered Turnstile checkbox when a variant gates the flow behind one (after the shared `CHALLENGE_PROBE_GRACE` auto-verify window), and waits for `cj_captcha_trigger` -> hidden iframe -> `cj_captcha_callback` -> `/bi-verifycc` -> reload. A denied token populates `#birp` with the report-problem UI: after a short retry window (the 403 response can eval a captcha retry via `json.c`) resolve() raises instead of returning the interstitial as a successful response. `altcha.py` handles ALTCHA proof-of-work widgets (v3): detects the upgraded `<altcha-widget>` light-DOM root `.altcha[data-state]`, clicks the checkbox with human-like input (keeps the optional HIS `untrusted` counter at zero), falls back to the element's `verify()` method for hidden modes, and surfaces the hidden-input payload as `solution.altcha_payload`. v2-legacy widgets render inside a closed shadow root and are not detected. `powblock.py` handles POWBlock proof-of-work gates (e.g. `mangadex.org/edge/challenge`): detects the hidden `pre#c/#d/#h` markup, mines `SHA-<h>(token+n)` for `d` leading zero bits in Python (~1.5 MH/s, difficulty 20 ≈ 1s) and submits `?powblock=<n>&pbchal=<token>` (token appended raw - the server rejects percent-encoding). The page's own JS is never relied on: `navigator.webdriver` or a `HeadlessChrome` UA sends it into an endless solve loop, so it cannot be waited out on non-stealth backends. `fcaptcha.py` handles FCaptcha (WebDecoy) checkbox widgets: detects a visible unsolved `.fcaptcha-checkbox[role=checkbox]` (solved/verified widgets do not re-detect), clicks it via `_human_like_click`, polls `FCaptcha.getResponse`/`input[name=fcaptcha_token]` for the token and stashes it as `driver._flaresolverr_fcaptcha_token` so `_build_challenge_result` exposes `solution.fcaptcha_token`. Invisible-mode FCaptcha is application-driven (site submit handler calls `FCaptcha.execute`) - drive it with request actions; it is intentionally not auto-solved. `privatecaptcha.py` handles PrivateCaptcha (proof-of-work, blake2b/argon2id solved client-side in WASM workers): detects a constructed but unverified widget, clicks `input#pc-checkbox` inside the `<private-captcha>` open shadow root (selenium-only piercing via the raw element; playwright/camoufox fall back to the documented `privateCaptcha.autoWidget.execute()` API, which produces an identical token since solving is purely local), and harvests the token via `privateCaptcha.getResponse()`/hidden solution input into `solution.privatecaptcha_token`. There is no behavioral scoring - the puzzle is the proof - but client-hint automation flags (`navigator.webdriver`, cdc_*, headless UA, untrusted activation events) are sent at puzzle-fetch time, so the trusted-click path matters on unpatched stacks.
- `src/flaresolverr/services/datadome.py` is a reporting-only pseudo-service, not a `ChallengeService`. When the effective `enabledServices` list contains `datadome`, `_resolve_challenge` filters it out of solver dispatch (unless a plugin registered a real `datadome` service via `FLARESOLVERR_PLUGINS_DIR`) and `_build_challenge_result` classifies the returned document/XHR body for explicit DataDome markers (`data-dd-response-page`, `*.captcha-delivery.com` iframe/form targets, or the strict `#cmsg`+animation+hostname-title stub). A match sets `solution.challenged` and changes the request message to `Challenge detected.`; without a plugin it never solves, retries, inspects child frames, or changes `sessions.fetch`.
- `FLARESOLVERR_PLUGINS_DIR`: external plugin directory. Every `.py` module in it is imported at startup (before browser test) and self-registers with `SERVICE_MANAGER`/`SOLVER_MANAGER`; a registered `datadome` service takes over dispatch from the reporting-only pseudo-service. The comeso-space DataDome solver lives in the abcrawler fs-plugins submodule
(bugtracker.vpn.comeso.org/comeso/fs-plugins). Broken plugins are logged and skipped.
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

## CI test environment

- GitHub-hosted shared runners have extreme CPU-contention variance, and every browser-heavy integration test tails badly under contention: WebGL null contexts (GL init in the GPU process is one-shot per browser instance; WebGPU still resolves because Dawn initializes independently), chrome launch connect timeouts, bot-challenge suite timeouts (63 detectors do not finish on a starved VM), input-timing cross-arm statistics inverting, tinyproxy CONNECT log lines lagging (they are written when the tunnel closes, not opens). Red runs correlate across heavy tests while deterministic jobs stay green - treat single-test reds in the heavy jobs as environmental first, not code regressions.
- `runner-select` in `check.yml` probes the repository runners API (works with the default `GITHUB_TOKEN`, verified) and routes the three heavy job types (full integration matrix, docker+proxies, experimental stealth flags) to the self-hosted runner when one is online. Fallback is `ubuntu-latest` in every failure direction, and `pull_request` events never route to self-hosted. Validate Code, Build Docker Image and the backend matrix intentionally stay hosted for fast parallel feedback. A single self-hosted runner serializes the heavy jobs - that is the price of a quiet machine; registering multiple runner instances on the same host restores parallelism.
- Test-level hardening already applied (keep the mechanisms, they still guard real regressions): webgl test relaunches the browser once because availability is per-instance (a dropped `--enable-unsafe-swiftshader` breaks every instance deterministically); proxy-log assertions poll 20s; bot-challenge tests wait on the scoring-completion badge instead of fixed sleeps; `get_webdriver` retries once on transient launch-connect failures only (config errors propagate immediately).

## Failure diagnostics

- Challenge/resolve timeouts raise `ChallengeError` with a `details` object: `failureKind` (`challenge_timeout`, `challenge_denied`, `nav_error`, `browser_crash`, `solver_timeout`) plus bounded evidence — final document status/`cf-mitigated`/`cf-ray`/redirect chain from the performance log, `_cf_chl_opt` fields, cookie names (never values), browser/driver versions, launch args, screenshot.
- Performance logging (`goog:loggingPrefs`) is enabled for every driver, not just sessions/`recordHar` requests. Keep `get_performance_log`/`get_document_response_evidence` best-effort — some drivers/test doubles don't expose `get_log`.
- `request.post` + `postDataRaw` stores the XHR status/headers/body in window globals *and* stashes the completed result on the driver object (`_flaresolverr_raw_post_result`) so a later navigation cannot wipe it; empty bodies are preserved, and `cf-mitigated: challenge` responses are marked `challenged` rather than reported as solved (including under `returnOnlyCookies`). The same `challenged` flag is set when the top-level document exchange or `sessions.fetch` response carries `cf-mitigated: challenge` or `x-vercel-mitigated: challenge`, or when the body looks like a WAF challenge page (`_cf_chl_opt`, `cf-challenge`, `Just a moment`, `Vercel Security Checkpoint`, `/__ray_static/` for Hetzner HeRay) — see `_is_challenge_response`/`_looks_like_challenge_html`. The heuristic is applied to the final `page_source` body too, not just raw-POST/fetch payloads. Opt-in `datadome` reporting is deliberately separate from that generic heuristic and sets `Challenge detected.` only when the request-local report state saw explicit DataDome evidence.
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
- `turnstile_click.locate_turnstile` (issue #254, locator portion of upstream PR #1735) attaches to the widget's out-of-process frame target for exact checkbox coordinates: the pierced `DOM.getDocument` yields the `challenges.cloudflare.com/cdn-cgi/challenge-platform/` iframe's `frameId`, the browser's `http://<debuggerAddress>/json/list` maps it to a websocket URL, and a raw frame-session `DOM.getDocument` finds the `INPUT[type=checkbox]` whose `checked`/`disabled` state gates the click. Frame-session `DOM.getBoxModel` quads are frame-relative; viewport coords add the iframe's border-quad origin from the page session. `(x,y)` = click it, `False` = widget present but not interactive (suppresses blind clicks and the TAB+SPACE fallback, which could uncheck a solved box), `None` = probe unavailable and the fixed-offset geometry click applies. Verified end-to-end with the CF test sitekey `3x00000000000000000000FF` (forces an interactive widget on any egress).
- Packaged-tarball runtime deps (issue #255 audit): the frozen binary's bundled Chromium needs ~20 system libs (glib/nss/atk/atspi/dbus/expat/xcb/xkbcommon/asound/gbm/X11 family + ca-certificates + fontconfig/fonts) - the exact minimal Debian 13 set is documented in INSTALL.md and was verified by ldd + live launch in a bare `debian:trixie-slim` container. `HEADLESS=false` needs an external display: `xvfb-run -a` wraps the whole binary (XAUTHORITY propagates via `_build_chrome_env`'s `os.environ.copy()`). On Linux/FreeBSD + `HEADLESS=true`, `_configure_headless` starts Xvfb only for the stock UC path; that browser runs head-full inside the virtual display with `--ozone-platform=x11` by default (`CHROME_HEADFUL_XVFB=false` restores `--headless=new`). The first stock launch profile supplies the Xvfb dimensions unless `XVFB_WIDTH`/`XVFB_HEIGHT` override them. Custom Chromium and macOS headless launches need no display. `_internal/` also collects a few libs (libtinfo/libasound/libglib) built against a newer glibc than trixie's - unused at runtime today, but they make Debian 13/Ubuntu 24.04 the practical floor.
- `--stealth-navigator-languages` and `--stealth-viewport-size` custom switches are forwarded by `apply.py` to renderer processes. Patch 20 (`screen-geometry`) natively aligns `screen.width/height`, `screen.availLeft/availTop`, maximized-window `screenX/screenY` and CSS `device-width/height` media queries with the profile via `--stealth-screen-size`/`--stealth-screen-avail-pos`; the CDP viewport override deducts 87px of browser chrome on patched headless binaries (issue #200).
- Patch 21 (`fingerprint-noise`, issue #204) applies deterministic seeded noise to canvas/WebGL pixel readbacks, `measureText` width, Element/Range rect x/y, and offline-audio renders. The v2 construction is content-aware - a deliberate break with the reference binary, whose content-blind v1 noise is statically detectable (bot-web-challenge `hasCanvasSolidFillNoise`/`hasGeometryReadbackNoise`/`hasAudioSilenceNoise` fired on production within a day of the v1 rollout): perfectly-invariant content round-trips bit-exactly, so readback-analysis detectors have nothing to fire on. Solid/uniform fills and exact-zero audio samples stay exact; canvas/WebGL noise hides in non-flat pixel neighborhoods (edge-aware, adaptive density capped at 10 applications per 40 draws); integer-origin rects stay exactly integer while fractional positions receive position-keyed shifts; `measureText` keeps the uniform factor. Opt-in only (`STEALTH_NOISE=1` on any patched binary): the detector evolution of 2026-12-08 (`hasSiblingLayoutIncoherence`/`hasAudioConstantDCNoise`/sharp-edge exactness probes) catches v2 as well - constant DC audio and width-determined sibling offsets also render exactly on stock browsers, so ANY noise on exact-rendering content is positive proof of manipulation in principle. Development is frozen as of 2026-12-08: even a generation-3 design confined to non-exact content (complex textured pixels, non-constant waveforms) is not pursued - the detector-first exercise showed output randomization is structurally losing, and the productive surface is coherent identity diversity instead. The opt-in surface is retained unchanged for compatibility and for threat models without readback-analysis detectors, but it never activates by default and integration tests pin it off because bot-web-challenge convicts every noise generation. Positions/bits/shifts derive from the master seed through the libc++ city64 chain; the python mirror lives in `stealth_profile.cityhash64_libcxx` and `tests/unit/noise_reference.py` is the prediction oracle. Canvas export paths force private pixel copies before noising - upstream zero-copy aliases live canvas memory. Noise never touches alpha, gates below 8x8, keeps detached-element rects exactly zero, and clamps audio to +-1. NOT idempotent by design: repeated readbacks of changing content re-derive noise per redraw. Runtime validation: `tests/integration/test_fingerprint_noise.py` compares byte-exactly against predictions across same-seed/cross-seed/ablation arms (requires the v2 manifest marker).
- `navigator.hardwareConcurrency` is kept at a plausible value via CPU affinity (`_limit_cpu_affinity`) rather than JS patching.
- `CHROME_EXTRA_FLAGS` accepts the fork's legacy comma-separated syntax or shell-style whitespace separation and is appended explicitly by `_build_chrome_options`; `_build_chrome_env` must strip the raw variable because Linux Chrome 113+ also reads it natively as whitespace-separated text, otherwise the browser appends the whole comma-separated string again as one malformed argument.
- Hardware WebGL measurements on the RTX 2080 host (Chromium 159): `--use-angle=vulkan` alone switches both custom headless Chromium and stock head-full Xvfb Chrome from SwiftShader to real NVIDIA Vulkan; `--enable-features=Vulkan` is not required for WebGL and changed compositing/readback status in the custom arm. With `STEALTH_PROFILE_SEED=12345`, the bot-web-challenge static page convicted the software-renderer baseline as `bot` (medium WebGL + weak viewport/CDP evidence) while the Vulkan arm passed the integration assertion as only `suspicious` (medium findings zero). Stock UC remains convicted either way because the JS fallback leaves hard runtime-API/cross-realm tampering evidence, so head-full Xvfb cannot be evaluated meaningfully through that detector stack.
- Issue #196 (coherent hardware/OS identity): one master seed per browser launch deterministically selects a weighted hardware profile (`src/flaresolverr/stealth_profile.py`); geometry (`--window-size` + CDP metrics override), core count (CPU affinity) and the native `--stealth-screen-avail-size`/`--stealth-device-memory`/`--stealth-profile-seed` switches all derive from the same profile. Pin `STEALTH_PROFILE_SEED` for reproducibility; unset means random per launch (logged at info level). The window is sized to the work area (`width x height-panel`) while CDP `screenWidth/Height` carry the physical dimensions - innerHeight must never exceed availHeight on a paneled desktop. `random.Random(seed)` weighted selection means pool edits change the seed-to-profile mapping (documented in the pool: seeds identify entries only per pool version).
- `performance.now()` uses stock Chromium behavior. The native timing jitter patch (Patch 13) was removed after ablation showed no reproducible difference from stock Chrome on the external timing signal and no internal regression.
- `Error.prepareStackTrace` uses stock V8 behavior; the non-writable property patch was removed after ablation.
- `navigator.mediaDevices.enumerateDevices` is handled natively by the `--stealth-no-media-devices` C++ patch (Patch 11). No JS shim is used.
- GPU / graphics identity is collected by `tests/integration/test_gpu_architecture.py` using CDP `SystemInfo.getInfo` and cross-realm page probes. The native WebGL vendor/renderer spoof (Patch 3) and the stale `--use-gl=swiftshader` flag have been removed; the custom build now exposes the natural ANGLE/GPU identity. In `--headless=new` the GPU process is disabled, but renderer-side WebGL works via SwANGLE (same as stock headless, requires `vk_swiftshader_icd.json` + `libvulkan.so.1` shipped next to `libvk_swiftshader.so`); WebGPU remains unavailable. With a real display WebGL `UNMASKED_VENDOR/RENDERER` match the actual backend, making the graphics stack internally coherent.

## Host environment gotchas

- `/usr/local/sbin/timeout` on the dev host is a symlink to `sysbox`, not GNU coreutils timeout - it mangles arguments and fails with `Failed to launch exec: "<duration>"`. Use `docker exec` timeouts, python-level timeouts, or a explicit coreutils path instead of relying on `timeout` on this host.
- Chromium aborts flakily at startup/attach when zero fonts exist on the system (verified on Chromium 160 in a minimal trixie container: 5/5 devtools-attach failures fontless vs 5/5 success with fonts). The error surface is opaque ("invalid session id ... browser has closed the connection"), never mentioning fonts. INSTALL.md's dependency list includes fontconfig+fonts-liberation2; the official Docker image ships fonts-liberation2/crosextra deliberately. When a minimal-environment install shows devtools attach failures, check `fc-list | wc -l` first.

## External Checks

The `bot-web-challenge` integration tests (`test_bot_challenge.py`) pass with only a `weak` `outer-eq-inner` finding and an `info`-level `runtime-api:integrity` finding for a page-local `console.log` wrapper.

A private Cloudflare Worker fixture backs the controlled managed-challenge tests in `test_api.py` and `test_sites.py`. Its hostname is intentionally not committed; set `CLOUDFLARE_FIXTURE_URL` locally (CI receives it from the Actions secret of the same name). The Worker source is `tests/integration/cloudflare_fixture/worker.js`, and the zone's WAF custom rule applies Managed Challenge only to the configured hostname. `GET /` returns the fixture document, `POST /` returns a real 405, `POST /echo` returns JSON request evidence, and `GET /cookie` sets the `fixture_session` application cookie after clearance. Treat missing `CLOUDFLARE_FIXTURE_URL`, `5xx` target responses, Cloudflare hard blocks, and solve timeouts as environmental skips rather than solver regressions.

These tests hit a live fixture (`smeinecke.github.io/bot-web-challenge`) behind a real Cloudflare challenge and are wave-sensitive in CI: GitHub Actions egress IPs get banned in bursts ("Cloudflare has blocked this request" or 60s solve timeouts, failing whichever bot-challenge test the wave catches - the failing test moves between identical-code runs). Master itself goes red on this job during a wave (observed 2026-12-19). Treat `test_bot_challenge` failures in `Full Integration Tests (custom_chromium)` as environmental unless they reproduce deterministically across reruns of the same commit - do not burn review time on them, and do not mistake them for a regression in the PR under test. Local reproduction is confounded differently: a no-GPU local run adds a medium `webgl:software-renderer` finding that flips the verdict to `bot` regardless of the code under test.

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

## Stealth patch audit

Detailed patch-by-patch justification, ablation status, validation evidence, and
graphics/locale/viewport audit findings live in `STEALTH_PATCH_AUDIT.md`.
`STEALTH_DESIGN.md` is the canonical ownership inventory for stealth mechanisms.

Operational constraints distilled from the audit:

- Do not reintroduce removed patches 1, 3, 13, or 14, nor JS shims for surfaces
  now owned natively.
- Keep `navigator.webdriver` present-but-false on custom Chromium; a completely
  absent property is a patched-binary tell and breaks Cloudflare managed challenges.
- Input timing and input fidelity patches are default-on. Input coalescing,
  storage-quota normalization, network-timing synthesis, and fingerprint noise
  remain opt-in experimental features.
- Fingerprint noise must not become default until a generation-3 design exists
  that only noises content with no universal exactness property; noise on exact-
  rendering content is itself positive proof of manipulation.
- Validate binary-dependent flags against `.stealth-manifest.json` rather than
  assuming the installed custom Chromium supports them.

## Stealth Design

See `STEALTH_DESIGN.md` for the full ownership inventory of every stealth
mechanism (native Chromium vs. launch/CDP configuration vs. JavaScript
compatibility workaround).
