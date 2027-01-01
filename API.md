# FlareSolverr API Documentation

## Quick Start

Send a POST request to `/v1` with a JSON body containing the `cmd` and parameters.

If `API_TOKEN` is configured, every `/v1` route requires `Authorization: Bearer <token>`. Leaving `API_TOKEN` unset preserves the historical unauthenticated API behavior; `/` and `/health` are not protected.

**Bash:**

```bash
curl -L -X POST 'http://localhost:8191/v1' \
-H 'Content-Type: application/json' \
--data-raw '{
  "cmd": "request.get",
  "url": "http://www.google.com/",
  "maxTimeout": 60000
}'
```

**Python:**

```py
import requests

url = "http://localhost:8191/v1"
headers = {"Content-Type": "application/json"}
data = {"cmd": "request.get", "url": "http://www.google.com/", "maxTimeout": 60000}
response = requests.post(url, headers=headers, json=data)
print(response.text)
```

**PowerShell:**

```ps1
$body = @{
    cmd = "request.get"
    url = "http://www.google.com/"
    maxTimeout = 60000
} | ConvertTo-Json

irm -UseBasicParsing 'http://localhost:8191/v1' -Headers @{"Content-Type"="application/json"} -Method Post -Body $body
```

## URL Path Routing

As an alternative to the `cmd` field in the JSON body, you can send the command via the URL path. This is useful for load balancers (e.g., HAProxy) that need to route requests based on URL alone without parsing the request body.

### Generic Path Routing

Replace `POST /v1` with `POST /v1/<group>/<command>`. The URL path is mapped to `cmd = "<group>.<command>"`.

**Example: Creating a session via URL path**

```bash
curl -L -X POST 'http://localhost:8191/v1/sessions/create' \
  -H 'Content-Type: application/json' \
  -d '{}'
```

**Example: Sending a request via URL path**

```bash
curl -L -X POST 'http://localhost:8191/v1/request/get' \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://example.com",
    "session": "local.v1.00000000000000000000000000000000",
    "maxTimeout": 60000
  }'
```

> **Note:** If the JSON body also contains a `cmd` field, the URL path takes precedence.

### REST-Style Endpoints

A subset of commands have dedicated REST-style endpoints with semantic HTTP methods:

| Endpoint | Method | Command | Notes |
|----------|--------|---------|-------|
| `/v1/sessions/create` | `POST` | `sessions.create` | Same as generic path |
| `/v1/sessions/<sessionId>` | `DELETE` | `sessions.destroy` | Session from URL path; body optional |
| `/v1/request/get` | `POST` | `request.get` | Same as generic path |
| `/v1/request/post` | `POST` | `request.post` | Same as generic path |

**Example: Destroying a session via DELETE**

```bash
curl -L -X DELETE 'http://localhost:8191/v1/sessions/local.v1.00000000000000000000000000000000'
```

The session ID is taken from the URL path, so no JSON body is required. You can also send a body if needed:

```bash
curl -L -X DELETE 'http://localhost:8191/v1/sessions/local.v1.00000000000000000000000000000000' \
  -H 'Content-Type: application/json' \
  -d '{}'
```

### All Supported Paths

All commands work via the generic `POST /v1/<group>/<command>` path:

| URL Path | Equivalent `cmd` |
|----------|-----------------|
| `POST /v1/sessions/create` | `sessions.create` |
| `POST /v1/sessions/list` | `sessions.list` |
| `POST /v1/sessions/destroy` | `sessions.destroy` |
| `DELETE /v1/sessions/<sessionId>` | `sessions.destroy` |
| `POST /v1/sessions/cleanup` | `sessions.cleanup` |
| `POST /v1/sessions/get` | `sessions.get` |
| `POST /v1/sessions/eval` | `sessions.eval` |
| `POST /v1/sessions/network` | `sessions.network` |
| `POST /v1/sessions/click` | `sessions.click` |
| `POST /v1/sessions/action` | `sessions.action` |
| `POST /v1/sessions/screenshot` | `sessions.screenshot` |
| `POST /v1/sessions/clear` | `sessions.clear` |
| `POST /v1/sessions/cdp` | `sessions.cdp` |
| `POST /v1/sessions/fetch` | `sessions.fetch` |
| `POST /v1/request/get` | `request.get` |
| `POST /v1/request/post` | `request.post` |

---

## Health Endpoint

`GET /health`

Returns the current health status and operational metrics of the FlareSolverr instance.

### Standard Response

```json
{
  "status": "ok",
  "sessionsCount": 2,
  "activeParallelRequests": 1,
  "maxParallelRequests": 5,
  "maxSessionCount": 10,
  "sessionMaxRuntime": 3600,
  "sessionIdleTimeout": 900,
  "version": "3.6.4",
  "config": {
    "logLevel": "info",
    "logHtml": false,
    "headless": true,
    "disableMedia": false,
    "jsInjectionEnabled": false,
    "disableQuic": true,
    "minimalFingerprint": true,
    "stealthMode": "off",
    "acceptLanguage": "en-US,en",
    "port": 8191,
    "host": "0.0.0.0",
    "prometheusEnabled": false,
    "prometheusPort": 8192,
    "sessionMaxRuntimeSeconds": null,
    "sessionIdleTimeoutSeconds": 900,
    "sessionMaxCount": null,
    "maxParallelRequests": null,
    "chromeDisableOptimizations": false,
    "chromeExtraFlags": []
  }
}
```

### Detailed Response

Add `?details=true` or `?details=1` to include active requests and open session metadata:

```bash
curl 'http://localhost:8191/health?details=true'
```

```json
{
  "status": "ok",
  "sessionsCount": 2,
  "activeParallelRequests": 1,
  "maxParallelRequests": 5,
  "maxSessionCount": 10,
  "sessionMaxRuntime": null,
  "sessionIdleTimeout": 900,
  "version": "3.6.4",
  "config": { ... },
  "activeRequests": [
    {
      "cmd": "request.get",
      "url": "https://example.com",
      "sessionId": "local.v1.00000000000000000000000000000000",
      "runtimeMs": 2345
    }
  ],
  "sessions": [
    {
      "sessionId": "local.v1.00000000000000000000000000000000",
      "lifetimeSeconds": 120,
      "idleTimeSeconds": 5,
      "requestCount": 3,
      "locked": true,
      "stealthMode": "standard",
      "enabledServices": ["cloudflare", "ddos_guard", "powblock", "fcaptcha", "privatecaptcha", "altcha", "careerjet"],
      "hasProxy": true,
      "userAgent": "Mozilla/5.0 ...",
      "maxRuntimeSeconds": null,
      "idleTimeoutSeconds": 900
    }
  ]
}
```

> **Note:** Credentials (proxy URLs, usernames, passwords) are never included in the health response.

---

## Canonical session IDs and strict lifecycle

Persistent session IDs use the canonical format `<owner>.v1.<32 lowercase hex>` and are normally generated by the server during `sessions.create`. Do not use arbitrary client-chosen IDs.

`request.get` and `request.post` with a `session` require that session to already exist; they do not implicitly create it. A missing session returns HTTP 404. Invalid IDs, wrong-owner IDs, or conflicting JSON/header/URL representations return HTTP 400. When a session header is used, it must match the JSON `session` field exactly. See [HAPROXY-API-MIGRATION.md](HAPROXY-API-MIGRATION.md).

## Commands

### + `sessions.create`

This will launch a new browser instance which will retain cookies until you destroy it with `sessions.destroy`.
This comes in handy, so you don't have to keep solving challenges over and over and you won't need to keep sending
cookies for the browser to use.

This also speeds up the requests since it won't have to launch a new browser instance for every request.

| Parameter | Notes |
| --------- | ----- |
| session | Optional controlled canonical ID. Normally omit it so the server performs placement and returns `<owner>.v1.<32 lowercase hex>`. Legacy arbitrary IDs are rejected. |
| proxy | Optional, default disabled. Eg: `"proxy": {"url": "http://127.0.0.1:8888"}`. You must include the proxy schema in the URL: `http://`, `socks4://` or `socks5://`. Authorization (username/password) is supported either as explicit fields (`"username"`, `"password"`) or embedded in the URL (`"url": "http://user:pass@host:port"`) — explicit fields take precedence, and URL credentials are percent-decoded. Proxy can also be changed dynamically when reusing a session via `request.get` / `request.post`. |
| stealth | Optional, default uses `STEALTH_MODE`. Enables/disables stealth patches for this session. |
| stealthMode | Optional enum override: `"off"`, `"standard"`, `"csp-safe"`. Preferred over `stealth` for explicit behavior. |
| userAgent | Optional. Custom browser user agent for the session. |
| acceptLanguage | Optional. Overrides the global `ACCEPT_LANGUAGE` for this session. Example: `"acceptLanguage": "de-DE,de"`. |
| enabledServices | Optional. List of challenge services to enable for this session. Default: `["cloudflare", "ddos_guard", "powblock", "fcaptcha", "privatecaptcha", "altcha", "careerjet"]`. All detected challenges are solved in sequence, not just the first: detection re-runs after each solve, so embedded widgets behind an interstitial gate (e.g. an FCaptcha checkbox on a page that first shows a Cloudflare challenge) are handled in one request. `datadome` is also accepted as a reporting-only option; it is not a solver and is not enabled by default. |
| sessionMaxRuntime | Optional. Per-session maximum lifetime in seconds. |
| sessionIdleTimeout | Optional. Per-session idle timeout in seconds. |

### + `sessions.list`

Returns a list of all the active sessions.

Example response:

```json
{
  "sessions": ["session_id_1", "session_id_2", "session_id_3..."]
}
```

### + `sessions.destroy`

This will properly shutdown a browser instance and remove all files associated with it.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID that you want to be destroyed. |

### + `sessions.cleanup`

Triggers manual cleanup of expired sessions (by idle timeout or max runtime) and returns the list of destroyed session IDs.

No parameters required.

Example response:

```json
{
  "status": "ok",
  "message": "Cleaned up 2 session(s).",
  "sessions": ["session_id_1", "session_id_2"]
}
```

### + `sessions.get`

Retrieves the current state of a session without re-navigating. Returns the current URL, page title, page content,
cookies, and user agent. When the session is sitting on a JSON, plain-text or XML resource that Chrome renders through
one of its built-in viewer pages, `response` contains the underlying document text instead of the viewer markup.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to retrieve info for. |

### + `sessions.eval`

Executes arbitrary JavaScript in the session's browser context.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to execute JS in. |
| script | The JavaScript code to execute. |

### + `sessions.network`

Retrieves Chrome DevTools Protocol performance logs from a session.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to retrieve network logs from. |

### + `sessions.click`

Clicks an element in the session's browser using an XPath selector.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to click in. |
| selector | XPath selector for the element to click. |
| download | Optional, default false. Capture a file downloaded by the click. See [Browser download capture](#browser-download-capture). |

### + `sessions.clear`

Clears the browser context of a session without closing the browser. This removes cookies,
localStorage, sessionStorage, browser cache, IndexedDB, and unregisters service workers,
then navigates to `about:blank`. Useful for resetting a session between requests while
keeping the same browser instance alive.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to clear. |

### + `sessions.action`

Executes a list of browser actions in a session without re-navigating.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to execute actions in. |
| actions | List of action objects. See [Browser Actions](#browser-actions). |
| download | Optional, default false. Capture a file downloaded while the action chain runs. See [Browser download capture](#browser-download-capture). |

Example:

```json
{
  "cmd": "sessions.action",
  "session": "local.v1.00000000000000000000000000000000",
  "actions": [
    {"type": "wait", "seconds": 2},
    {"type": "click", "selector": "//button[contains(.,'Verify')]"},
    {"type": "wait_for", "selector": "//div[@id='results']"}
  ]
}
```

### Browser download capture

`download: true` is supported by `request.get`, `request.post`, `sessions.click`, and `sessions.action`. For requests, capture is armed immediately before the target navigation or form submission and remains active through request actions and `waitInSeconds`. For session commands, it is armed immediately before the click or action chain. This covers attachment navigations, form submissions that return `Content-Disposition: attachment`, JavaScript-initiated downloads, and blob downloads that have no HTTP response to replay.

When one completed file is captured, the response contains:

- `solution.response`: file content. Strictly UTF-8-decodable files whose inferred type is textual are returned as text with `isBinary: false`. Other bytes are base64-encoded with `isBinary: true`.
- `solution.downloadFilename`: browser-chosen basename.
- `solution.headers`: exactly two inferred headers. `Content-Type` is inferred from the filename, defaulting to `application/octet-stream`; `Content-Length` is the original byte count, including `0`.
- `solution.status`: explicit `null`, because a browser-managed download is not a document response with an honest status.
- `solution.url`: the current browser page URL, which can remain the page containing the download link.

Normal cookies, screenshots, HAR data, challenge classification, and `evalResult` values are retained where the command already supports them. A command returns one file. If several completed files are observed in the operation-private download directory, visible partial files are allowed to finish first and the newest completed file is selected.

After the triggering navigation, click, action chain, and configured waits, FlareSolverr checks for file activity immediately and waits up to one second for activity to begin. Waiting is additionally clamped to the operation deadline derived from `maxTimeout` (milliseconds, default `60000`; session commands measure it from acquisition of the session lock). Once activity is observed, cancellation, a stalled partial download, or a read failure is an error. It does not fall back to a second HTTP fetch, preventing replay of a POST or a one-time download URL. If no file appears, requests use the existing direct-download path (`Page.getResourceContent`, in-page fetch, then page source), while session click/action responses keep their ordinary fields and omit `downloadFilename`.

Capture uses a private temporary directory through Chromium's CDP download controls and restores the prior behavior before the browser is reused. It targets the Selenium Chromium backends (custom patched Chromium and stock Chromium through undetected-chromedriver). Playwright and Camoufox do not expose these CDP download controls through the adapter; on those backends requests retain the legacy fallback behavior and session commands omit captured-file fields.

Example for a page whose download starts after a click and a short delay:

```json
{
  "cmd": "sessions.action",
  "session": "my-session",
  "download": true,
  "maxTimeout": 10000,
  "actions": [
    {"type": "click", "selector": "//button[@id='export']"},
    {"type": "wait", "seconds": 2}
  ]
}
```

### + `sessions.screenshot`

Captures a screenshot of the current session page and returns it as a Base64-encoded PNG.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to capture. |

### + `sessions.cdp`

Executes a Chrome DevTools Protocol (CDP) command directly on the session's browser instance.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to target. |
| cdp | Dictionary with `cmd` (CDP command name) and optional `params` (parameters dict). |

Example:

```json
{
  "cmd": "sessions.cdp",
  "session": "local.v1.00000000000000000000000000000000",
  "cdp": {
    "cmd": "Page.addScriptToEvaluateOnNewDocument",
    "params": {
      "source": "console.log('injected')"
    }
  }
}
```

### + `sessions.fetch`

Performs an in-page `fetch()` inside the session's currently loaded page, so the request inherits the page's cookies (`credentials: "include"`), origin, and browser request context. Restricted to **same-origin** URLs — relative URLs are resolved against the current page URL.

| Parameter | Notes |
| --------- | ----- |
| session | The session ID to target. |
| url | Same-origin URL (absolute or relative to the page). |
| method | HTTP method (default `GET`). A body is rejected for `GET`/`HEAD`. |
| body | Optional request body string. |
| headers | Optional dictionary of request headers. |
| timeoutMs | Optional fetch timeout in milliseconds. |
| allowCrossOriginRedirect | Optional (default `false`). When `true`, redirects may leave the page origin — the fetch runs in CORS mode, so the redirect target must permit the cross-origin exchange; the result's `crossOriginRedirect` field reports whether the final URL left the page origin. |

Example:

```json
{
  "cmd": "sessions.fetch",
  "session": "local.v1.00000000000000000000000000000000",
  "url": "/api",
  "method": "POST",
  "headers": {"Content-Type": "application/x-www-form-urlencoded"},
  "body": "action=newemail"
}
```

The response `solution` contains `status`, `statusText`, `headers` (dict), `response` (body text), `url` (final URL), `redirected`, and `challenged` — `true` when the response carries `cf-mitigated: challenge` or `x-vercel-mitigated: challenge`, or its body resembles a WAF challenge page.

By default the same-origin restriction is also enforced **through redirects**: the fetch runs with `mode: 'same-origin'`, so a redirect to another origin fails as a network error before the request — including any body or custom headers — is ever sent there. Set `allowCrossOriginRedirect: true` to let redirects cross origins; the redirect target must then pass CORS checks, and `evalResult.crossOriginRedirect` marks the response. `timeoutMs` bounds the fetch via an in-page `AbortController`; the driver's script timeout is raised to match so larger values actually take effect. Successful fetches count toward the session's request count and refresh its activity timestamp.

**Limitation:** `fetch` receives a challenge response as plain HTML — it cannot execute a returned challenge interstitial. It preserves request context but does not bypass endpoint-level WAF rules.

### + `request.get`

| Parameter | Notes |
| --------- | ----- |
| url | Mandatory |
| session | Optional. Reuse an existing canonical browser session created by `sessions.create`. Missing sessions return HTTP 404 rather than being implicitly created. |
| session_ttl_minutes | Optional. Rotate an existing session browser in place based on TTL in minutes. It cannot resurrect a missing session. |
| sessionMaxRuntime | Optional. Per-session max lifetime in seconds. |
| sessionIdleTimeout | Optional. Per-session idle timeout in seconds. |
| maxTimeout | Optional, default 60000. Max timeout to solve the challenge in milliseconds. |
| cookies | Optional. Will be used by the headless browser. |
| headers | Optional. Custom HTTP headers to send with the request. |
| returnOnlyCookies | Optional, default false. Only returns the cookies. |
| returnScreenshot | Optional, default false. Captures a screenshot as Base64 PNG. |
| download | Optional, default false. Return binary or downloaded content. With action-triggered downloads, the browser download is captured as described in [Browser download capture](#browser-download-capture). `returnOnlyCookies` takes precedence and disables download capture. |
| recordHar | Optional, default false. When `true`, records the network traffic during the request as a HAR 1.2 object and returns it in `solution.har`. |
| proxy | Optional, default disabled. Eg: `"proxy": {"url": "http://127.0.0.1:8888"}`. When a `session` is provided and `proxy` is passed, the session's proxy is updated dynamically without restarting Chrome. Omitting `proxy` on a reused session keeps the previously set proxy sticky. Passing an explicit empty proxy (`{}` or `{"url": ""}`) clears the proxy on that session. |
| waitInSeconds | Optional. Wait after solving the challenge before returning results. |
| disableMedia | Optional, default false. Block images/CSS/fonts to speed up navigation. |
| tabs_till_verify | Optional. Number of Tab presses used as the keyboard fallback for embedded Turnstile. When the checkbox can be located, it is clicked directly instead. |
| actions | Optional. List of browser actions. See [Browser Actions](#browser-actions). |
| captchaSolver | Optional. Overrides the solver for this request. |
| stealth | Optional. Enables/disables stealth patches. |
| stealthMode | Optional enum: `"off"`, `"standard"`, `"csp-safe"`. |
| userAgent | Optional. Custom browser user agent override. |
| acceptLanguage | Optional. Overrides `Accept-Language` for this request. |
| enabledServices | Optional. Replaces challenge services for this request. `datadome` enables reporting-only DataDome response detection; include real solver names explicitly when they are still wanted. |
| scriptInject | Optional. Declarative JS injection. See [JavaScript Injection](#javascript-injection). |

> **Warning**
> If you want to use Cloudflare clearance cookie in your scripts, make sure you use the FlareSolverr User-Agent too.

### + `request.post`

This works like `request.get`, with the addition of the `postData` / `postDataRaw` parameters.

| Parameter | Notes |
| --------- | ----- |
| postData | Optional (unless `postDataRaw` is omitted). Must be a string with `application/x-www-form-urlencoded`. Eg: `a=b&c=d` |
| postDataRaw | Optional (unless `postData` is omitted). Raw body sent without form encoding. Supports JSON, XML, or any custom payload. |
| postDataContentType | Optional. Content-Type header for `postDataRaw` (default: `application/x-www-form-urlencoded`). |
| headers | Optional. Same format as `request.get`. |
| enabledServices | Optional. Same replacement semantics as `request.get`, including the reporting-only `datadome` option. |

> **Note**
> Only one of `postData` or `postDataRaw` can be used in a single request, not both.

### Challenge response reporting

`enabledServices` is a replacement list. Including `datadome` opts `request.get` and `request.post` into passive DataDome response reporting; it does not solve the challenge and does not enable the default services unless they are also listed.

```json
{
  "cmd": "request.get",
  "url": "https://example.com/",
  "enabledServices": ["datadome", "cloudflare", "ddos_guard", "powblock", "fcaptcha", "privatecaptcha", "altcha", "careerjet"]
}
```

When the returned HTML carries an explicit DataDome response marker - the response-page attribute, a `*.captcha-delivery.com` iframe/form target, or the strict interstitial stub - the normal `status: "ok"` envelope is preserved, `solution.challenged` is `true`, and `message` is `Challenge detected.` The real upstream `solution.status` remains as reported (it can also be `null` on backends without document-response evidence), and a challenge response can still have HTTP 200.

```json
{
  "status": "ok",
  "message": "Challenge detected.",
  "solution": {
    "status": 200,
    "challenged": true,
    "response": "<html>...</html>"
  }
}
```

If no explicit marker is found, the existing `challenged` behavior is unchanged and its absence does not prove that the upstream request succeeded. `sessions.fetch` is not affected by `enabledServices`.

> **Session Proxy Reuse**
> You can reuse a session and switch proxies on the fly. This is useful for proxy pools where you want to keep a warm pool of browser instances and rotate proxies per request:
>
> ```json
> {
>   "cmd": "request.get",
>   "session": "local.v1.00000000000000000000000000000000",
>   "url": "https://example.com",
>   "proxy": {"url": "http://proxy-pool:8080"}
> }
> ```
>
> The next request to the same session can use a different proxy (or omit `proxy` to keep the current one):
>
> ```json
> {
>   "cmd": "request.get",
>   "session": "local.v1.00000000000000000000000000000000",
>   "url": "https://example.com",
>   "proxy": {"url": "http://another-proxy:8080"}
> }
> ```

---

## Browser Actions

The `actions` parameter accepts a list of action objects executed sequentially in the live browser after the page has loaded.

All `selector` values must be **XPath** expressions.

| Action type | Parameters | Description |
| ----------- | ---------- | ----------- |
| `fill` | `selector` (XPath), `value` (string) | Focuses the field with a human-like mouse movement, then types the value character-by-character with randomised delays. |
| `click` | `selector` (XPath), `humanLike` (bool, default `false`) | Clicks the element. `humanLike=true` uses timed human-like mouse movement. |
| `wait_for` | `selector` (XPath), `timeout` (ms, optional, default `15000`) | Blocks until the element is visible. |
| `wait` | `seconds` (number) | Sleeps for the given number of seconds. |
| `eval` | `script` (string), `returnResult` (bool, default `true`) | Executes JavaScript and captures the return value in `solution.evalResult`. Set `returnResult: false` to skip capturing. |
| `clear_context` | — | Clears cookies, localStorage, sessionStorage, cache, IndexedDB, and service workers, then navigates to `about:blank`. |

Example - fill and submit a login form:

```json
{
  "cmd": "request.get",
  "url": "https://example.com/login",
  "actions": [
    { "type": "wait",     "seconds": 2 },
    { "type": "fill",     "selector": "//input[@id='email']",    "value": "user@example.com" },
    { "type": "fill",     "selector": "//input[@id='password']", "value": "s3cr3t!" },
    { "type": "click",    "selector": "//button[@type='submit']" },
    { "type": "wait_for", "selector": "//div[@id='dashboard']" }
  ]
}
```

> **Note:** `fill` types one character at a time with random delays (60–180 ms per keystroke). This is intentional - bot-detection interaction trackers flag instant value injection as superhuman behaviour.

---

## JavaScript Injection

FlareSolverr supports declarative JavaScript injection at specific page lifecycle points via the `scriptInject` request parameter. This is **disabled by default** and must be explicitly enabled with the `JS_INJECTION_ENABLED` environment variable.

**Security note:** When disabled (default), `scriptInject` fields in requests are silently ignored.

| Point | When it runs | How it is injected |
| ----- | ------------ | ------------------ |
| `document_start` | Before navigation | CDP `Page.addScriptToEvaluateOnNewDocument` |
| `document_end` | After DOM ready, before challenge detection | `driver.execute_script` |
| `document_idle` | After challenge resolution, before result capture | `driver.execute_script` (default) |

Each entry in `scriptInject`:
- `script` (string, required): JavaScript code to inject
- `point` (string, optional): `document_start`, `document_end`, or `document_idle`. Defaults to `document_idle`.

Multiple injections at the same or different points are supported in a single request:

```json
{
  "cmd": "request.get",
  "url": "https://example.com",
  "scriptInject": [
    {"script": "window.before = 1;", "point": "document_start"},
    {"script": "window.after = 2;", "point": "document_idle"}
  ],
  "actions": [
    {"type": "eval", "script": "return [window.before, window.after]"}
  ]
}
```

`scriptInject` works with both `request.get` and `request.post`.

---

## Response Format

Example response from a `request.get`:

```json
{
  "solution": {
    "url": "https://www.google.com/?gws_rd=ssl",
    "status": 200,
    "headers": {
      "status": "200",
      "date": "Thu, 16 Jul 2020 04:15:49 GMT",
      "expires": "-1",
      "cache-control": "private, max-age=0",
      "content-type": "text/html; charset=UTF-8",
      "strict-transport-security": "max-age=31536000",
      "p3p": "CP=\"This is not a P3P policy! See g.co/p3phelp for more info.\"",
      "content-encoding": "br",
      "server": "gws",
      "content-length": "61587",
      "x-xss-protection": "0",
      "x-frame-options": "SAMEORIGIN"
    },
    "response": "<!DOCTYPE html>...",
    "cookies": [
      {
        "name": "NID",
        "value": "204=QE3Ocq15XalczqjuDy52HeseG3zAZuJzID3R57...",
        "domain": ".google.com",
        "path": "/",
        "expires": 1610684149.307722,
        "size": 178,
        "httpOnly": true,
        "secure": true,
        "session": false,
        "sameSite": "None"
      }
    ],
    "userAgent": "Windows NT 10.0; Win64; x64) AppleWebKit/5...",
    "turnstile_token": "03AGdBq24k3lK7JH2v8uN1T5F...",
    "fcaptcha_token": "eyJhY3Rpb24iOiIiLCJzY29yZSI6MC4yNC...",
    "privatecaptcha_token": "AQABzQUAABAAAAAAAPIdFwAA...",
    "altcha_payload": "eyJjaGFsbGVuZ2UiOnsicGFyYW1ldGVycyI6ey...",
    "title": "Example Domain",
    "screenshot": "iVBORw0KGgoAAAANSUhEUgAA...",
    "evalResult": "Hello from JS",
    "networkLogs": [],
    "har": {
      "log": {
        "version": "1.2",
        "creator": {"name": "FlareSolverr", "version": "3.6.4"},
        "entries": []
      }
    }
  },
  "status": "ok",
  "message": "",
  "startTimestamp": 1594872947467,
  "endTimestamp": 1594872949617,
  "version": "1.0.0"
}
```

> **Note:** Response fields are populated depending on the command and parameters used:
> - `status` / `headers` — the real top-level document response captured from the browser's network log (the `postDataRaw` XHR response for raw POST). `status` is `null` when the document exchange cannot be determined — it is never fabricated. `set-cookie` is excluded from `headers`; cookie values are exposed under `cookies`.
> - `response` — the page body. When the document was served as JSON, plain text or XML/RSS and Chrome wrapped it in a built-in viewer page, the viewer markup is unwrapped and `response` contains the document text itself (subject to DOM serialization normalization for the XML viewer). `text/html` documents always keep their original markup.
> - `title` — present in `sessions.get`, `sessions.screenshot`, and `sessions.action` responses.
> - `screenshot` — present when `returnScreenshot=true` (requests) or from `sessions.screenshot`.
> - `evalResult` — present when an `eval` action is used or from `sessions.eval` / `sessions.action`.
> - `networkLogs` — present in the `sessions.network` response.
> - `har` — present when `recordHar=true` on `request.get` or `request.post`.
>
> **HAR log queue caveat:** The browser maintains a single CDP performance log queue per session. `recordHar` and `sessions.network` both read from this queue, and each read drains the entries produced since the previous read. When both are used on the same session, they observe non-overlapping windows of the same underlying log, not independent copies.
