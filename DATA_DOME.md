# DataDome Challenge Service

Status of DataDome support and proposal for the missing solve step. Reference
site for testing: etsy.com.

## Current state (v3.11.0)

`datadome` in `enabledServices` is a **reporting-only pseudo-service**: it
classifies returned documents (via conservative markers - the
`data-dd-response-page` attribute, `*.captcha-delivery.com` iframe/form
targets, the strict `#cmsg` interstitial stub) and marks them as
`solution.challenged`. It is filtered out of solver dispatch and never solves.

## What DataDome actually serves (observed live, Jan 2027)

Sampled on etsy.com search pages through this fork's stealth Chromium with the
interstitial given 10-12 s to resolve; ~10 captures from different exits:

- Every response is the **"DataDome Device Check" interstitial**: a stub page
  (`#cmsg` fade-in animation, `<title>` = bare hostname) containing
  `ct.captcha-delivery.com/i.js`, a `dd = {...}` JS config object
  (`cid`, `hsh`, `e`, `cookie`, `host: geo.captcha-delivery.com`), and a
  cross-origin sandboxed iframe `geo.captcha-delivery.com/interstitial/?...`
  (sampled as `html_samples/datadome_interstitial_v1.html`).
- The interstitial iframe sandbox has **no `allow-top-navigation`**: the iframe
  cannot redirect the parent itself. The parent page's `i.js` receives the
  verdict via postMessage and performs the redirect back to the original URL
  (with `dd_referrer=` appended). The `datadome` cookie is set in BOTH
  outcomes - it encodes the verdict, so its presence is not pass evidence.
- Failure chain actually observed in automation: interstitial completes within
  ~3 s, parent redirects, the re-request is re-evaluated and the next document
  escalates to `c.js` + `geo.captcha-delivery.com/captcha/?...t=fe` (interactive
  visual puzzle, audio fallback advertised) or straight to "You have been
  blocked" inside the iframe. etsy escalates per-IP within hours under repeated
  automated testing: interstitial -> captcha -> hard block, eventually serving
  the captcha at first contact even to uninstrumented browsers.
- Escalation IS observed in automation (contrary to the first sampling round);
  the never-escalating picture was an artifact of not passing the device check
  at all.

So the problem is not a solvable captcha puzzle - it is that the device check
rejects (or never completes for) our browser fingerprint. The iframe is
cross-origin (`sandbox="allow-scripts allow-same-origin"`), so its inner DOM is
not observable from the top-level document - but it IS observable/automatable
via CDP frame-target attachment (`/json/list` + per-target websocket), the same
mechanism `turnstile_click.py` uses for the Cloudflare iframe.

## Controlled bisection results (Jan 2027, residential dynamic IP, M-net Munich)

Test bed: leboncoin.fr (strict DataDome config, fresh per-site reputation) plus
etsy.com. All arms one browser each, sequential on the same IP; the passing
control was re-run AFTER all failing arms and still passed, so the outcomes are
not IP-state contamination:

| arm | result |
| --- | --- |
| manual Chrome headful in Xvfb, zero automation | PASS - full leboncoin content, no challenge at all, twice |
| manual Chrome `--headless=new`, zero automation | FAIL - captcha at first contact, twice |
| custom stealth Chromium headless (production) | FAIL - captcha |
| custom stealth Chromium headful in Xvfb + chromedriver | FAIL - interstitial, no pass within 20 s |
| stock UC headful in Xvfb + chromedriver | FAIL - captcha |
| etsy: manual uninstrumented Chrome | device check PASSED (redirect chain completed; etsy origin then 429s from its own rate limiter) |
| etsy: all automated arms | device check completes, verdict reject, escalation |

Network-layer measurements (tls.peet.ws):

- Stock `--headless=new` sends **`HeadlessChrome/159.0.0.0` in the HTTP
  User-Agent header** - network-level conviction before any JS runs. JA4,
  peetprint and akamai-h2 fingerprints are byte-identical between headless and
  headful of the same binary; the UA is the network-visible difference.
- The custom build's UA is clean (`Chrome/159.0.0.0`) at JS level; chromedriver
  does not change the TLS/H2 fingerprint (same network stack as manual).

## Device-check probe instrumentation (Jan 2027, updated findings)

Direct in-frame measurement of the DataDome check became possible by rewriting
the captcha-delivery HTML responses at the network layer (`Fetch.enable` on the
browser-level CDP websocket, prepending a hook script that forwards API probes
to the parent page via postMessage - harnesses in /tmp, ephemeral). Neither
`Page.addScriptToEvaluateOnNewDocument` nor per-target CDP injection reaches the
cross-site OOPIF reliably; the Fetch rewrite is robust.

The check measures: plugins/mimeTypes (iterated ~10-26x), hardwareConcurrency
(~10x), userAgentData, webdriver, languages, platform, vendor, deviceMemory,
maxTouchPoints, connection, mediaDevices, permissions.query(microphone),
pdfViewerEnabled; 25 matchMedia queries (color-scheme, forced-colors, contrast,
pointer/hover variants, color-gamut, dynamic-range, display-mode); canvas
emoji/text fingerprinting (7x toDataURL with fillText); WebGL unmasked
vendor/renderer + readPixels; AudioContext; speech voices; Intl timezone; focus
and visibility state; screen geometry; behavioral listeners (pointer/mouse/
touch/key on INPUT/BUTTON/document); a blob worker. No telemetry egress was
observed before user interaction.

Corrected diagnosis of the wire-level signals (httpbin echo comparison,
custom Chromium 160.0.8195.60):

- The full-version UA (`Chrome/160.0.8195.60`) observed earlier was
  **self-inflicted by the FlareSolverr runtime, not the binary**: the legacy
  `--user-agent` fallback built the full version explicitly, and
  `_maybe_normalize_user_agent`/`get_user_agent` regex-unreduced the correct
  `X.0.0.0` UA. Fixed in commit 4df50d3; the patched binary's native UA was
  correctly reduced all along.
- FIXED: `sec-ch-ua`/`userAgentData` brand list lacked "Google Chrome"
  (Chromium-only identity). Upstream gates the branded brand entry behind
  `#if !BUILDFLAG(CHROMIUM_BRANDING)`; patch 23 (`google-brand` in apply.py)
  forces `brand = "Google Chrome"` behind `--stealth-google-brand`, passed by
  the runtime whenever stealth is active and the binary manifest carries the
  patch. Because the upstream grease generation, escaped-char selection and
  shuffle ordering are seeded purely by the major version and identical across
  build brandings, the patched output is byte-identical to branded Chrome of
  the same major - verified against the algorithm prediction validated on real
  branded Chrome 159 (`orders[major % 6]` permutation + grease rotation match),
  covering the wire `sec-ch-ua` header, `userAgentData.brands` and the
  high-entropy `fullVersionList` from one patch point (A/B-verified live on
  the dev build: 2-brand vanilla shape without the switch, 3-brand branded
  shape with it).
- Remaining genuine anomalies vs stock Google Chrome: `Accept-Language` defaults
  to `en-US` (mismatch vs German IP; configurable via `ACCEPT_LANGUAGE`),
  SwiftShader WebGL renderer (stock Chrome disables software WebGL entirely
  on GPU-less hosts - absent vs software-visible is a headless-server shape),
  `document.hasFocus()` false (manual browser: true), hardwareConcurrency
  capped by affinity. Which of these actually convicts is unproven: leboncoin
  and etsy both escalated this host's IP to captcha-at-first-contact during
  the test day; burned state recovers within hours, and a router reconnect resets it immediately (dynamic PPPoE).
- IMPORTANT measurement correction: the earlier bisection used the stale
  repo-local Chromium 159 binary; the registry `:latest` was already
  160.0.8195.60. Dev-tree binary has been refreshed; both key anomalies
  (wire UA, brands) reproduce identically across 159/160 because they were
  runtime/brand-level, not version-level.

Verdict test after the UA + brand fixes (2027-01-01, same host IP):

- SEQUENCE: control (fresh-profile stock Chrome 159, zero automation): PASS,
  transparent full content. Then automated run 1 (production runtime,
  STEALTH_MODE=standard, custom backend, 19-patch Chromium 160 with reduced
  wire UA + branded sec-ch-ua): **PASS_CONTENT** - full leboncoin content,
  datadome cookie, no captcha-delivery iframe at final state. This is the
  first automated pass ever observed on leboncoin; every automated arm in the
  earlier matrix failed even when sandwiched between passing manual controls.
- Automated runs 2+3 within minutes: CAPTCHA - and afterwards the manual
  fresh-profile control ALSO failed. Repeated automated contact burns the
  per-IP reputation fast and indiscriminately (manual clients included).
  The passing user browser at the time kept working because cookie-bearing
  browsers are not re-challenged; fresh clients are.
- INTERPRETATION LIMIT: run 1's pass may have been a transparent pass (no
  device check served at all, pure IP/network decision) or a fingerprint
  verdict pass - the harness did not capture whether captcha-delivery was
  contacted. The distinction matters: the earlier matrix never produced an
  automated pass even on warm IPs, but "no challenge served" vs "challenge
  passed" are very different claims about the fingerprint surface.
- BURN DYNAMICS (measured): one automated pass is possible on a clean IP,
  but repeated automated contact convicts the IP within minutes and
  indiscriminately - afterwards even uninstrumented fresh-profile manual
  Chrome gets captcha at first contact. Cookie-bearing browsers (the user's
  daily browser) keep passing throughout because the datadome cookie is not
  re-challenged; burn affects fresh clients only. Burned state recovers
  within hours (exact half-life unmeasured).
- ITERATION PROTOCOL: one automated run per cooling period or per fresh IP,
  maximally instrumented. The one-shot harness (/tmp/ddverdict/oneshot.py,
  ephemeral - rebuild from this description if lost) uses the pure production
  runtime with zero added instrumentation (no Fetch rewriting - the probe
  surface is already catalogued) and captures: the full captcha-delivery
  request/response flow from the performance log (was the check served at
  all? which endpoints? statuses?), document response statuses, a multi-point
  state timeline catching the transient interstitial, and the final outcome
  classification. Verdict reading: no captcha-delivery contact + content =
  transparent IP-level pass; captcha-delivery contact + content = device
  check passed by fingerprint (the real win); contact + captcha = fingerprint
  verdict failed.
- The host has a dynamic PPPoE IP: a router reconnect yields a fresh egress
  IP and resets per-IP reputation entirely - the fastest iteration unlock.

Conclusions:

- `headless=new` convicts by itself even with zero automation.
- chromedriver automation convicts even in headful mode - measured BEFORE
  the UA reduction + google-brand fixes. After those fixes the first-ever
  automated pass happened (see verdict test above), so at least part of the
  conviction was the wire-level shape. Whether residual automation artifacts
  (CDP/chromedriver runtime evidence, deeper incoherence) still convict when
  the device check actually runs is exactly what the next one-shot must
  determine.
- Passive behavioral absence (no mouse movement) does NOT convict by itself:
  the passing manual Xvfb browser never moved a mouse.
- First-contact challenge decisions are network-only by construction (no JS has
  run yet); everything after that is JS fingerprint telemetry plus per-IP
  scoring.

## Exit IPs

DataDome must be used with **local IPs only (no proxy)**: the rotating proxy
pool's exit IPs are flagged by DataDome regardless of browser. The test host's
residential dynamic IP passes the device check with a clean manual browser, so
local IP reputation is achievable - the blocker is purely the browser shape.
Caution: repeated automated attempts burn per-IP reputation within hours
(etsy served captcha at first contact after one afternoon of testing), so
bisection experiments need passing controls re-run afterwards.

## Proposal: make `datadome` a real ChallengeService

Implemented as a comeso-space plugin (`abcrawler/fs-plugins` submodule,
bugtracker.vpn.comeso.org/comeso/fs-plugins: `datadome_solver.py`),
loaded via `FLARESOLVERR_PLUGINS_DIR` and self-registering with
`SERVICE_MANAGER` at startup; without the plugin, `datadome` stays
reporting-only. Frame access requires the selenium backend (OOPIF
`switch_to.frame`); other backends degrade to a manual-captcha error. Whisper
endpoint via `DATADOME_WHISPER_URL`.

Detection: reuse the existing passive markers (iframe/form to
`*.captcha-delivery.com`, `#cmsg` stub) as `detect()`.

Resolution, in order:

1. **Device-check pass-through:** load the page, wait for the interstitial's own
   JS to redirect (staleness wait on `<html>`, bounded). Today this is exactly
   where we fail - see below.
2. **Fingerprint triage (the actual work):** identify which signal the device
   check trips on for our profile (canvas/WebGL/audio readbacks, UA-CH
   consistency, `navigator` surface, WebRTC given proxy mode). The diagnostics
   harness already collects most of these; diff a passing reference browser
   against ours and gate the differing signals behind the service.
3. **Escalation case (observed repeatedly):** DataDome serves the interactive
   captcha widget inside the same captcha-delivery iframe when the device-check
   verdict fails or the IP is burned (`/captcha/` document + widget assets from
   `dd.prod.captcha-delivery.com`). Audio-puzzle mechanics: audio button ->
   wav (or base64 mp3) -> transcription via the existing whisper.cpp API server
   (same service and call pattern the Bing solver uses: POST `/inference`,
   `verbose_json`, temperature 0) -> digits typed into per-character inputs.
   The speech backend should be pluggable (HTTP whisper endpoint preferred;
   degrade gracefully when unreachable). Visual tile/click puzzles get a
   distinct "manual captcha" error so callers can rotate, mirroring
   `DDoSGuardManualCaptchaError`.

Error taxonomy:

- `DataDomeBlockedError` - explicit hard block; fatal per browser/IP, caller
  should rotate the exit (do not retry in-session).
- `DataDomeDeviceCheckFailed` - interstitial present but no redirect within the
  timeout (the common case today); currently indistinguishable from slow JS.
- Manual-captcha error for puzzle types we do not solve.

## Acceptance criteria

- `request.get` on a DataDome-protected URL with `enabledServices:["datadome"]`
  returns the real application page (not the interstitial) at a materially higher
  rate than the current fingerprint baseline, or the service reports precisely
  which signal blocks it.
- Blocked exits fail fast with the service-specific error instead of burning the
  full `maxTimeout`.
- No regressions for existing services; `datadome` keeps its reporting-only
  behavior when the solver is not enabled.
