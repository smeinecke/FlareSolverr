# FlareSolverr

[![Latest release](https://img.shields.io/github/v/release/smeinecke/FlareSolverr)](https://github.com/smeinecke/FlareSolverr/releases)
[![GitHub issues](https://img.shields.io/github/issues/smeinecke/FlareSolverr)](https://github.com/smeinecke/FlareSolverr/issues)
[![GitHub pull requests](https://img.shields.io/github/issues-pr/smeinecke/FlareSolverr)](https://github.com/smeinecke/FlareSolverr/pulls)
[![GitHub Repo stars](https://img.shields.io/github/stars/smeinecke/FlareSolverr)](https://github.com/smeinecke/FlareSolverr)

> **Note:** This is a fork of the original [FlareSolverr/FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) repository with additional features and fixes.

FlareSolverr is a proxy server to bypass Cloudflare, DDoS-GUARD and POWBlock (proof-of-work) protection.

## How it works

FlareSolverr starts a proxy server, and it waits for user requests in an idle state using few resources.
When some request arrives, it uses a browser automation backend to create a web browser (Chrome/Chromium),
open the URL with user parameters, and wait until the Cloudflare challenge is solved (or timeout).
The HTML code and the cookies are sent back to the user, and those cookies can be used to
bypass Cloudflare using other HTTP clients.

By default FlareSolverr uses [Selenium](https://www.selenium.dev) with the
[undetected-chromedriver](https://github.com/ultrafunkamsterdam/undetected-chromedriver),
but alternative backends such as [Playwright](https://playwright.dev/python/),
[Camoufox](https://camoufox.com/), and [SeleniumBase](https://github.com/mdmintz/SeleniumBase)
are supported. Select a backend with the `DRIVER_BACKEND` environment variable.
See [BACKENDS.md](./BACKENDS.md) for details.

**NOTE**: Web browsers consume a lot of memory. If you are running FlareSolverr on a machine with few RAM, do not make
many requests at once and/or limit the parallel sessions with the `MAX_SESSIONS` environment variable. With each request a new browser is launched.

It is also possible to use a permanent session. Sessions support dynamic proxy switching, so you can keep a pool of pre-warmed browser instances and rotate proxies per request without restarting Chrome. If you use sessions, you should make sure to close them as soon as you are done using them.

## Installation

See [INSTALL.md](./INSTALL.md) for detailed installation instructions.

## Usage

Example Bash request:

```bash
curl -L -X POST 'http://localhost:8191/v1' \
-H 'Content-Type: application/json' \
--data-raw '{
  "cmd": "request.get",
  "url": "http://www.google.com/",
  "maxTimeout": 60000
}'
```

Example Python request:

```py
import requests

url = "http://localhost:8191/v1"
headers = {"Content-Type": "application/json"}
data = {"cmd": "request.get", "url": "http://www.google.com/", "maxTimeout": 60000}
response = requests.post(url, headers=headers, json=data)
print(response.text)
```

Example PowerShell request:

```ps1
$body = @{
    cmd = "request.get"
    url = "http://www.google.com/"
    maxTimeout = 60000
} | ConvertTo-Json

irm -UseBasicParsing 'http://localhost:8191/v1' -Headers @{"Content-Type"="application/json"} -Method Post -Body $body
```

For the complete API reference - all commands, parameters, browser actions, JavaScript injection, and response format - see [API.md](./API.md).

## Debugging

For troubleshooting challenging requests, `request.get` and `request.post` support optional debugging outputs:

- `returnScreenshot: true` — captures the final page as a Base64 PNG (`solution.screenshot`).
- `recordHar: true` — records the browser's network traffic during the request as a HAR 1.2 object (`solution.har`).

Both options are disabled by default and only add data to the response when requested.

`enabledServices` may also include the reporting-only `datadome` option on `request.get`, `request.post`, or `sessions.create`. It does not solve DataDome challenges; it marks recognizable challenge or denial documents as `solution.challenged: true` and returns `Challenge detected.` while preserving the returned status and body. The list replaces the defaults, so include the normal solver services explicitly when they are still wanted.

## Monitoring

The `GET /health` endpoint returns the service status along with runtime metrics (session counts, active parallel requests, configured limits, and current config). Add `?details=true` to also see in-flight requests and open session metadata. This is useful for load-balancer health checks and operational monitoring.

## Environment variables

| Name               | Default                | Notes                                                                                                                                    |
| ------------------ | ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| LOG_LEVEL          | info                   | Verbosity of the logging. Use `LOG_LEVEL=debug` for more information.                                                                    |
| DRIVER_BACKEND     | undetected_chromedriver | Browser automation backend. Valid values: `undetected_chromedriver`, `custom_chromium`, `playwright`, `camoufox`, `seleniumbase`. See [BACKENDS.md](./BACKENDS.md). |
| LOG_FILE           | none                   | Path to capture log to file. Example: `/config/flaresolverr.log`.                                                                         |
| LOG_HTML           | false                  | Only for debugging. If `true` all HTML that passes through the proxy will be logged to the console in `debug` level.                     |
| PROXY_URL          | none                   | URL for proxy. Will be overwritten by `request` or `sessions` proxy, if used. Example: `http://127.0.0.1:8080`. May embed credentials (`http://user:pass@host:port`) — percent-encoded userinfo is decoded; explicit `PROXY_USERNAME`/`PROXY_PASSWORD` take precedence. |
| PROXY_USERNAME     | none                   | Username for proxy. Will be overwritten by `request` or `sessions` proxy, if used. Example: `testuser`.                                  |
| PROXY_PASSWORD     | none                   | Password for proxy. Will be overwritten by `request` or `sessions` proxy, if used. Example: `testpass`.                                  |
| CAPTCHA_SOLVER     | default                | Captcha solving method. It is used when a captcha is encountered. See the Captcha Solvers section.                                       |
| ACCEPT_LANGUAGE    | en-US,en               | Default `Accept-Language` header sent by the browser. Can be overridden per-request or per-session via the `acceptLanguage` parameter. Example: `ACCEPT_LANGUAGE=de-DE,de`. |
| HEADLESS           | true                   | Only for debugging. To run the web browser in headless mode or visible.                                                                  |
| HIDE_WINDOW        | true                   | Windows only. When running head-full (`HEADLESS=false`), hide the browser window at process creation. The browser is still a fully-rendered non-headless Chrome - interaction goes through the automation interface, not the OS input queue - so challenge solving is unaffected. Set to `false` to see the window. |
| CHROME_HEADFUL_XVFB | true                  | Linux/FreeBSD stock Chromium only. With `HEADLESS=true`, run a head-full browser inside the Xvfb virtual display instead of passing `--headless=new`; the window remains invisible while avoiding the headless browser identity. Set to `false` to restore the old stock `--headless=new` behavior. Custom patched Chromium is unaffected. |
| DISABLE_MEDIA      | false                  | To disable loading images, CSS, and other media in the web browser to save network bandwidth.                                            |
| BROWSER_WAIT_TIMEOUT | 1                    | Seconds to wait for the web browser to reach an expected page state on each attempt. Increase it on slow hosts or slow websites.         |
| CHALLENGE_PROBE_GRACE | 12                  | Seconds after challenge detection before the resolver starts probing the challenge DOM or attempting verify clicks. Automatic Turnstile verification needs an undisturbed window — probing it too early can stall the challenge. |
| JS_INJECTION_ENABLED | false                | Master switch for the `scriptInject` request parameter. Must be explicitly set to `true` to allow declarative JavaScript injection at page lifecycle points. Disabled by default for security. |
| DISABLE_QUIC       | true                   | Disables QUIC/HTTP3 in Chrome (`--disable-quic --disable-http3`) to avoid challenge transport instability on some networks/environments. |
| MINIMAL_FINGERPRINT | true                  | If `true`, avoids extra anti-detection Chrome flags (`--disable-blink-features=AutomationControlled` and site-isolation-disabling flags) to keep browser behavior closer to stock Chrome. |
| STEALTH_MODE       | off                    | Global stealth mode. Supported values: `off`, `standard`, `csp-safe` (also accepts legacy `true/false`). `standard` does **not** enable blob-worker bypass by default. Custom C++-patched Chromium hardening is only available on **amd64**; other architectures use CDP-based JS patches only. |
| STEALTH_OMIT_FLAGS | none                   | Comma-separated list of `--stealth-*` switch names to omit at launch (without dashes), for runtime ablation of switch-gated native patches. Example: `STEALTH_OMIT_FLAGS=stealth-viewport-size,stealth-no-media-devices`. |
| STEALTH_PROFILE_SEED | random per browser launch | Master seed of the coherent hardware/OS identity profile (issue #196, custom Chromium). Each browser launch deterministically draws one weighted hardware profile (screen geometry, desktop panel height, CPU core count, memory class, mouse polling rate) from this seed and applies it coherently: window/screen geometry, `navigator.hardwareConcurrency` (via CPU affinity), `screen.availWidth/availHeight` and `navigator.deviceMemory` (Patch 18), the seed-derived `--stealth-storage-quota` default (Patch 17), and `--stealth-mouse-poll-rate` (Patch 22 when enabled) all agree. Pin an integer seed (uint64; the reference wrapper's five-digit range works) for reproducible identities, or leave unset for per-launch fleet diversity - the chosen seed is logged at startup. |
| STEALTH_INPUT_COALESCING | false | Opt-in Patch 22 input virtualization (custom Chromium). When set to `1`, CDP pointermoves expose stateful hardware-shaped `getCoalescedEvents()` batches on the profile's 125/250/500/1000Hz polling grid plus Kalman-predicted `getPredictedEvents()` entries instead of stock CDP's singleton lists. Experimental; requires `--stealth-profile-seed` and the `input-coalescing` manifest patch. |
| STEALTH_WEBRTC_UDP_PROTECTION | true          | When a proxy is configured, disable non-proxied UDP via `chrome.privacy` (WebRTC IP handling policy `disable_non_proxied_udp`). Chromium ICE traffic bypasses HTTP/SOCKS5 proxies entirely (measured on stock and custom builds), so a proxied browser otherwise exposes the real host egress in srflx candidates while HTTP transits the proxy. Protection means zero ICE candidates and no WebRTC connectivity on proxied sessions - the authentic shape of browsers behind UDP-less proxies. Direct sessions are unaffected. Backends without the proxy-manager extension (seleniumbase, playwright, camoufox) refuse proxied drivers while this is on. Set to `0` to accept the leak. |
| UC_HEADLESS_AUTO_UA_OVERRIDE | false      | Controls undetected_chromedriver automatic headless UA override. Default `false` means no automatic UA replacement. |
| PORT               | 8191                   | Listening port. You don't need to change this if you are running on Docker.                                                              |
| HOST               | 0.0.0.0                | Listening interface. You don't need to change this if you are running on Docker.                                                         |
| API_TOKEN          | none                   | Optional bearer token for all `/v1` command routes. When set, clients must send `Authorization: Bearer <token>`; `/` and `/health` remain unauthenticated. |
| PROMETHEUS_ENABLED | false                  | Enable Prometheus exporter. See the Prometheus section below.                                                                            |
| PROMETHEUS_PORT    | 8192                   | Listening port for Prometheus exporter. See the Prometheus section below.                                                                |
| SESSION_MAX_RUNTIME | none                  | Maximum lifetime of a session in seconds. When set, sessions older than this are automatically destroyed. Overrides per-session `sessionMaxRuntime`. |
| SESSION_IDLE_TIMEOUT | 900                 | Maximum idle time of a session in seconds (default: 15 minutes). Sessions idle longer than this are automatically destroyed. Overrides per-session `sessionIdleTimeout`. Always active. |
| SESSION_MAX_COUNT    | none                  | Maximum number of concurrent persistent sessions. New session creation above this limit is rejected with HTTP 429. |
| SESSION_AUTO_PARK    | false                 | Navigate persistent sessions to `about:blank` after each request so the solved page stops consuming resources while idle. |
| MAX_PARALLEL_REQUESTS | none                  | Maximum number of parallel requests processed at the same time. When exceeded, new requests receive HTTP 429 so clients can retry later. The web server keeps 4 headroom threads beyond this limit so `/health` and `/metrics` stay responsive while all solver workers are busy. |
| FLARESOLVERR_INSTANCE_ID | local          | Stable lowercase owner identifier embedded in generated canonical session IDs. Must be unique for each independently addressable instance in a cluster. |
| FLARESOLVERR_REQUIRE_SESSION_HEADER | false   | When true, session IDs supplied in a JSON body or DELETE path must also be sent identically in `X-FlareSolverr-Session`. Enable on clustered backends. |
| AGENT_CHECK_PORT   | none                   | Port for the HAProxy agent-check TCP listener. When set, FlareSolverr starts a raw TCP socket that HAProxy can poll for load-state (`ready`/`drain`). The state reflects session saturation (`SESSION_MAX_COUNT`). |
| AGENT_CHECK_HOST   | 127.0.0.1              | Bind address for the HAProxy agent-check TCP listener. Use `127.0.0.1` if HAProxy is co-located (host network). Use `0.0.0.0` if HAProxy reaches the container from the outside. |
| XVFB_WIDTH         | profile width       | Width of the Xvfb virtual display in pixels. Only used in headless mode on Linux. Defaults to the resolved stealth profile width (1920 without a pinned seed in most pool draws).                                                       |
| XVFB_HEIGHT        | profile height      | Height of the Xvfb virtual display in pixels. Only used in headless mode on Linux. Defaults to the resolved stealth profile height. |
| XVFB_COLORDEPTH    | 24                     | Color depth (bits per pixel) of the Xvfb virtual display. Common values: 8, 16, 24, 32. Only used in headless mode on Linux.          |
| CHROME_DISABLE_OPTIMIZATIONS | false        | If `true`, skips all built-in Chrome optimization flags (e.g. `--renderer-process-limit=1`, `--disable-breakpad`, `--in-process-gpu`, `--disable-background-networking`, etc.) to use stock Chrome behavior. |
| CHROME_EXTRA_FLAGS | none                   | Extra Chrome CLI flags to append. Comma-separated is the legacy form (`--single-process,--disable-gpu`); commas inside a switch value such as `--enable-features=A,B` are preserved. Whitespace-separated shell-style quoting is also accepted. |
| CHROME_ENABLE_ZYGOTE | false                | If `true`, drops the default `--no-zygote` flag so Chrome keeps its zygote process. Renderer processes then fork from the zygote and share memory pages copy-on-write instead of being spawned fresh, reducing per-renderer memory in multi-session containers. |
| ENABLE_CORE_DUMPS  | false                  | Keep the inherited `RLIMIT_CORE` limit so the server and Chromium can write core dumps. Default `false` disables core dumps process-wide on POSIX at startup - Chromium crashes can otherwise write multi-GB core files and exhaust the container volume (upstream issue #825). Set to `true` only for debugging. |

Environment variables are set differently depending on the operating system. Some examples:

- Docker: Take a look at the Docker section in this document. Environment variables can be set in the `docker-compose.yml` file or in the Docker CLI command.
- Linux: Run `export LOG_LEVEL=debug` and then run `flaresolverr` in the same shell.
- Windows: Open `cmd.exe`, run `set LOG_LEVEL=debug` and then run `flaresolverr.exe` in the same shell.

### Optional hardware WebGL on Linux

Headless Chromium normally falls back to SwiftShader/SwANGLE WebGL. On Linux hosts with a working Vulkan driver, `CHROME_EXTRA_FLAGS=--use-angle=vulkan` is an experimental opt-in that can make both custom and stock Chromium use the real Vulkan GPU. Do not enable it blindly: the real GPU model and driver version are stable cross-session fingerprint bits and may be more linkable than the software fallback.

Docker containers need the GPU render device and a matching Vulkan driver/ICD visible inside the container. Mesa/Intel/AMD setups typically pass `/dev/dri` (for example the host's `/dev/dri/renderD128` render node) with correct render-group or ACL permissions; NVIDIA setups usually need the NVIDIA Container Toolkit or equivalent `/dev/nvidia*` and driver mounts. Validate the result with `tests/integration/test_gpu_architecture.py` rather than assuming that device passthrough worked.

## Prometheus exporter

The Prometheus exporter for FlareSolverr is disabled by default. It can be enabled with the environment variable `PROMETHEUS_ENABLED`. If you are using Docker make sure you expose the `PROMETHEUS_PORT`.

Example metrics:

```shell
# HELP flaresolverr_request_total Total requests with result
# TYPE flaresolverr_request_total counter
flaresolverr_request_total{domain="nowsecure.nl",result="solved"} 1.0
# HELP flaresolverr_request_created Total requests with result
# TYPE flaresolverr_request_created gauge
flaresolverr_request_created{domain="nowsecure.nl",result="solved"} 1.690141657157109e+09
# HELP flaresolverr_request_duration Request duration in seconds
# TYPE flaresolverr_request_duration histogram
flaresolverr_request_duration_bucket{domain="nowsecure.nl",le="0.0"} 0.0
flaresolverr_request_duration_bucket{domain="nowsecure.nl",le="10.0"} 1.0
flaresolverr_request_duration_bucket{domain="nowsecure.nl",le="25.0"} 1.0
flaresolverr_request_duration_bucket{domain="nowsecure.nl",le="50.0"} 1.0
flaresolverr_request_duration_bucket{domain="nowsecure.nl",le="+Inf"} 1.0
flaresolverr_request_duration_count{domain="nowsecure.nl"} 1.0
flaresolverr_request_duration_sum{domain="nowsecure.nl"} 5.858
# HELP flaresolverr_request_duration_created Request duration in seconds
# TYPE flaresolverr_request_duration_created gauge
flaresolverr_request_duration_created{domain="nowsecure.nl"} 1.6901416571570296e+09
```

## Captcha Solvers

FlareSolverr includes a pluggable captcha solver interface. The built-in `default` solver handles Cloudflare challenges automatically.

The `CAPTCHA_SOLVER` environment variable selects the active solver (default: `"default"`). Custom solvers can be added by subclassing `CaptchaSolver` and registering them with `SOLVER_MANAGER.register_solver()`.

For details on the solver API, see [CAPTCHA_SOLVERS.md](./CAPTCHA_SOLVERS.md).

## Pluggable Backends

FlareSolverr supports multiple browser automation backends:

- **undetected_chromedriver** (default) - Full CDP support, custom Chromium stealth patches
- **playwright** - Lightweight Playwright Chromium, fast startup
- **camoufox** - Advanced anti-fingerprinting via Camoufox
- **seleniumbase** - SeleniumBase Driver with UC mode

Select a backend with the `DRIVER_BACKEND` environment variable. Each backend has different trade-offs in terms of feature completeness, memory usage, and anti-detection capabilities.

For detailed backend documentation, installation instructions, and a feature matrix, see [BACKENDS.md](./BACKENDS.md).

## Python Client Library

FlareSolverr includes a Python client library for easy integration. It is installed automatically with the package.

```python
from flaresolverr.client import FlareSolverrClient, ActionQueue

client = FlareSolverrClient("http://localhost:8191")

# Simple GET request
response = client.request.get("https://example.com")
print(response.solution.response)

# With browser actions (form filling, clicking, etc.)
actions = ActionQueue().fill("//input[@id='email']", "user@example.com").fill("//input[@id='password']", "secret").click("//button[@type='submit']").build()
response = client.request.get("https://example.com/login", actions=actions)
```

For detailed documentation, see [src/flaresolverr/client/README.md](./src/flaresolverr/client/README.md).

## Clustering with HAProxy

FlareSolverr sessions are stored in local memory. Clustered deployments use canonical owner-encoded session IDs and deterministic HAProxy owner-map routing rather than stick tables. Clients create sessions without choosing an ID, use the canonical ID returned by the server, and send it identically in `X-FlareSolverr-Session` and the JSON body.

Key properties:

- new creates are placed according to agent-check capacity;
- established sessions route directly to their owning backend;
- wrong-owner or malformed requests fail explicitly instead of creating empty replacement browsers;
- backend failure does not silently migrate browser state;
- no stick-table expiry, peers or reload state is involved.

See [HAPROXY.md](./HAPROXY.md) for the complete configuration and [HAPROXY-API-MIGRATION.md](./HAPROXY-API-MIGRATION.md) for client migration guidance.

## Related projects

- C# implementation => <https://github.com/FlareSolverr/FlareSolverrSharp>
