# GPU Fingerprinting: Detection Surface and Native Patch Strategy

Measured evidence of how anti-bot systems fingerprint the graphics stack, what
our custom Chromium currently exposes, and where in the Chromium source the
exposed values originate. Reference issue: #230 (software WebGL/WebGPU
enablement). Observed Feb 2026 against `debug.challenges.cloudflare.com` and
the live production challenge at `scrapingcourse.com/cloudflare-challenge`.

## Why this matters

Issue #230 enabled `--enable-unsafe-swiftshader` + `--enable-unsafe-webgpu` in
headless mode: a desktop-UA browser with zero WebGL is a hard automation
signal, and real browsers on broken-driver systems genuinely render through
SwiftShader, so software rendering was judged a *weak* tell. That reasoning
still holds for the *string* surface - but the same flag now exposes SwiftShader
through **WebGPU adapter info**, a surface Cloudflare's production sensor
already probes, and one the original analysis predates.

## Measured evidence

### Cloudflare troubleshooter page (advisory surface)

`debug.challenges.cloudflare.com` serves its detector logic inline, not
obfuscated. Served byte-identical to curl and to the real stealth browser (no
TLS-fingerprint content splitting on this page). The complete WebGL check:

- `canvas.getContext('webgl')` -> `WEBGL_debug_renderer_info` ->
  `UNMASKED_VENDOR_WEBGL` + `UNMASKED_RENDERER_WEBGL`
- blocklist substrings: `Mesa`, `llvmpipe`, `SwiftShader`, `Microsoft Basic`,
  `spoofed`, `fake`, `blocked`, `Software`
- flags "too generic" renderers (`length < 10`, `WebGL`, `GPU`), excepting
  exactly `Apple Inc.`/`Apple GPU`
- missing WebGL context -> `detected: false` (passes this advisory)

Pure string matching - but this is only the self-diagnostic page, not the
production sensor.

### Production challenge (runtime-hooked probe)

Method: `Page.addScriptToEvaluateOnNewDocument` wraps every graphics-measurement
entry point (WebGL `getContext`/`getParameter`/`getExtension`/
`getShaderPrecisionFormat`/`readPixels`, canvas `toDataURL`/`getImageData`,
WebGPU `requestAdapter`/`requestDevice`/shader/pipeline/buffer/pass/dispatch/
submit/`mapAsync`, plus `GPUAdapter.prototype` getters for `info`/`features`/
`limits` and a Worker-constructor prelude). Events stream through
`console.debug` so they survive navigation, frames and workers.

Result on the live Cloudflare challenge (custom Chromium, headless,
STEALTH_MODE=standard), full event set:

```
webgpu.requestAdapter        args {}
webgpu.adapter ok
(webgpu.adapter.info/features/limits READ - all stacks resolve to the
 probe's own capture block, i.e. reads by injected code, not page code)
```

**Cloudflare's production sensor calls `navigator.gpu.requestAdapter()` once
and reads nothing else observable.** No WebGL touch, no shader compilation, no
canvas sampling, no device request. Context-tagged events attribute the call to
the **top-page context** (`page:https://www.scrapingcourse.com/...`) - i.e. it
lives in Cloudflare's canonical `/cdn-cgi/challenge-platform/` orchestration
code, the same implementation served on every CF-protected site. It is not
site-injected, and it is not run inside a Turnstile iframe or worker on this
path - one patch covers all of Cloudflare.

Prevalence beyond Cloudflare (July 2026 sweep, liarjs.dev): WebGPU probing is
routine across the ecosystem - Iphey and FingerprintJS Pro read `adapter.limits`
item-by-item (~71 fields) plus `adapter.info`; CreepJS hashes adapter info
cross-context; BrowserScan, the Vastel family and BotRefund's
software-adapter check all look for SwiftShader/llvmpipe markers. The string
tell therefore isn't a one-vendor problem - it is the current industry-standard
GPU signal.

On this challenge path the check is a presence/shape probe: does this
desktop-UA browser resolve an adapter, how fast, does it reject. Caveat: our
clean browser passes quickly; deeper measurement (limits reads, compute
shaders) may engage only under elevated suspicion - the probe harness exists to
re-run against a flagged IP or a heavier fixture.

### What the custom build currently leaks

Same host, `HEADLESS=true`, default flags:

| Surface | Value exposed | Verdict |
|---|---|---|
| WebGL `UNMASKED_VENDOR_WEBGL` | `Google Inc. (Google)` | generic-plausible |
| WebGL `UNMASKED_RENDERER_WEBGL` | `ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver)` | **triple blocklist hit** (`SwiftShader` x2, `Software`-adjacent) |
| `adapter.info.vendor` | `google` | suspicious for desktop UA |
| `adapter.info.architecture` | `swiftshader` | **direct tell, no extension needed** |
| `adapter.info.device`/`.description` | `""` (empty) | Dawn privacy-shaped, but combined with arch=swiftshader the shape is distinct |
| `adapter.features` | 21 entries incl. `texture-compression-etc2`, `texture-compression-astc`, `subgroup-size-control`, 2x `chromium-experimental-*` | incoherent SET: a claimed desktop iGPU supporting mobile-only texture formats is its own fingerprint |
| `adapter.limits` | `maxComputeInvocationsPerWorkgroup: 256`, `maxTextureDimension2D: 8192`, `maxBindGroups: 4` | below typical desktop dGPU/iGPU profiles (1024+ / 16384) |

`adapter.info` requires **no extension, no context, no user gesture** -
`await navigator.gpu.requestAdapter(); adapter.info.architecture` is three
tokens of sensor code returning `"swiftshader"`. This is the cheapest strong
GPU tell available to any fingerprinting library, and it currently fires on
every FlareSolverr default launch.

## Why JS-level patching cannot fix this

`stealth_fallback.js` already demonstrates the approach (wrap
`getParameter`, return canned strings) - and `stealth.js` documents why the
custom build refuses it. The detectability is intrinsic to patching page-visible
objects, regardless of *when* the patch lands:

- `WebGLRenderingContext.prototype.getParameter.toString()` returns the
  spoofed source, not `[native code]`
- `Object.getOwnPropertyDescriptor(GPUAdapter.prototype, 'info').get` exposes
  a replaced getter object
- error stacks through hooked functions show artifact frames - our own probe
  demonstrably leaves `GPUAdapter.get [as info] (<anonymous>:123:75)` in stack
  traces, visible to any sensor that compares stack shapes
- `Function.prototype.toString`, `desc.get.name/.length`, identity vs
  prototype - each individually patchable, collectively an arms race the
  defender loses because every countermeasure is itself introspectable

### Preload-JS in the custom binary: what it buys, what it doesn't

A compiled-in preload (evaluate a bundled script on every new V8 context via
`content/renderer/render_frame_impl.cc` `DidCreateScriptContext`, plus worker
contexts via `DedicatedWorker`/`WorkerThread` init hooks) is feasible - it is
how Electron preload scripts and fork-browsers (Camoufox-class) work. Compared
to the current CDP `addScriptToEvaluateOnNewDocument` path it buys:

- coverage of dedicated-worker contexts (CDP NESD does not reach them; the
  current Worker-wrapper shim is itself a page-visible patch)
- no dependency on the debugger session for the injection itself
- strictly-earlier execution (context creation vs document creation)

What it does **not** fix: it is still JavaScript patching page-visible
objects. Every introspection tell above survives. CDP injection already runs
before page script in the main world, so even the timing advantage is marginal.
**For the GPU surface specifically, JS patching at any layer is the wrong tool.**

## Native patch strategy

The correct layer is the one where the values are *born*, not where they are
*read*. Verified against the actual build tree
(`runner:/data/chromium/src`, Chromium 160): every exposed GPU identity
value descends from **one header**:

```
third_party/swiftshader/src/Vulkan/VkConfig.hpp
        |   SWIFTSHADER_DEVICE_NAME  "SwiftShader Device"
        |   SWIFTSHADER_UUID         "SwiftShaderUUID"
        |   VENDOR_ID  0x1AE0  (Google, Inc. - real PCI ID, deliberate)
        |   DEVICE_ID  0xC0DE  (SwiftShader placeholder, literally visible
        |                       in the ANGLE renderer string)
        |   DRIVER_VERSION  VK_MAKE_VERSION(major, minor, patch)
        |
        +--> VkPhysicalDevice.cpp::getProperties()
        |      VkPhysicalDeviceProperties: deviceName = "%s (%s)" %
        |      (DEVICE_NAME, Reactor backend "Subzero"),
        |      deviceType = VK_PHYSICAL_DEVICE_TYPE_CPU   <-- extra tell
        |
        +--> ANGLE Vulkan backend  -> GL_RENDERER
        |    "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)
        |     (0x0000C0DE)), SwiftShader driver)"
        |
        +--> Dawn Vulkan physical device -> GPUAdapterInfo
        |    dawn/common/GPUInfo.cpp looks up (vendorID, deviceID) in
        |    dawn/gpu_info.json - which literally maps
        |    0x1AE0/0xC0DE -> vendor "google", arch "Swiftshader".
        |    THIS is where adapter.info.architecture "swiftshader"
        |    is produced.
        |
        +--> GPU process gpu::GPUInfo (internal/feature gating)
```

The elegance of patching at `VkConfig.hpp`: give SwiftShader the PCI vendor/
device IDs of a real GPU (e.g. NVIDIA `0x10DE`/`0x2487` RTX 3060-class) plus a
matching `deviceName` and driver version, and **every downstream layer emits
whatever a real browser on that GPU emits** - ANGLE composes the NVIDIA
renderer string from its own tables, and Dawn's curated `gpu_info.json`
resolves `0x10DE/0x2487` to `vendor "nvidia"`, `architecture "ampere"`. We are
not forging strings; we are giving SwiftShader a plausible PCI identity and
letting Chrome's genuine lookup machinery do the describing.

### Patch tiers

1. **Identity fields** (highest value, lowest risk - all in `VkConfig.hpp` +
   one constant in `VkPhysicalDevice.cpp`): `VENDOR_ID`, `DEVICE_ID`,
   `SWIFTSHADER_DEVICE_NAME`, `DRIVER_VERSION`, plus
   `VK_PHYSICAL_DEVICE_TYPE_CPU` -> `_DISCRETE_GPU`/`_INTEGRATED_GPU` (the
   CPU type is itself a tell to any sensor reading
   `VkPhysicalDeviceProperties.deviceType` through WebGPU limits or driver
   descriptions). `SWIFTSHADER_UUID`/`pipelineCacheUUID` should rotate too -
   a UUID containing the literal string "SwiftShaderUUID" survives
   `VkPhysicalDeviceIDProperties` enumeration. Suggested profile: NVIDIA
   discrete GPU on Linux-plausible Vulkan driver - avoids the
   `Mesa`/`llvmpipe`/`SoftPipe` tokens entirely (note: real Mesa-backed
   Linux browsers legitimately trip CF's blocklist - mimicking Mesa is
   self-defeating) and is coherent with a desktop Linux UA. Must stay
   OS-coherent with whatever UA the build emits: a Windows D3D11-style
   renderer under a Linux UA is worse than honest SwiftShader.

2. **Limits/features coherence** (medium risk): `VkPhysicalDeviceLimits`
   (`maxImageDimension2D`, `maxComputeWorkGroupInvocations`, etc. - the
   `getLimits()` table in the same `VkPhysicalDevice.cpp`) and the
   advertised feature bits. Dawn/ANGLE clamp to min(vulkan, own caps), so
   values can only be raised where SwiftShader genuinely has headroom -
   most numeric limits are just advertised numbers and nothing in normal
   fingerprint workloads approaches them, but inflating beyond physical
   capability risks breakage on real rendering. Feature-set pruning (drop
   mobile-only `texture-compression-etc2/astc` from a desktop profile) is
   safer than addition - the current "supports everything" shape is itself
   a fingerprint.

3. **Memory/queue topology** (low value, defer): heap sizes, queue families -
   only visible to sensors enumerating WebGPU device limits deeply.

### What can never be patched

- **Throughput/timing**: SwiftShader computes on CPU, ~1-2 orders slower than
  real silicon. A sensor that measures shader-execution wall time catches us
  regardless of strings. Mitigation is only noise/countermeasure layers
  (existing Patch 21 class), not identity.
- **Actual capability**: shaders requiring features SwiftShader lacks will
  fail identically to a lying real driver - the patched identity must claim
  only capabilities SwiftShader can execute.
- **Worker-frame coverage**: fixed by the native patch layer automatically,
  since the values are born native in every context.

## Open questions

- Does CF's `requestAdapter` probe read `info` under elevated suspicion, or
  measure promise-resolution timing? Re-run the probe from a flagged IP /
  heavier fixture to find out.
- Do other vendors (DataDome, Kasada, hCaptcha-class) read the same surface?
  The probe harness is reusable.
- Camoufox-side equivalent: `webgl.force-enabled` + `LIBGL_ALWAYS_SOFTWARE`
  gives llvmpipe, which lands on the same blocklist - the WebGPU side there
  (Firefox's wgpu adapter) is unexplored.

## Patch implementation notes

Implemented as **Patch 24 (`gpu-identity`)** in
`chromium-patches/patches/apply.py` - 9 verified replacements, all dry-run
matched against the actual build tree (`runner:/data/chromium/src`,
Chromium 160). Note the SwiftShader sources are **tab-indented** - patch
strings must match tabs, not spaces.

What it changes, all in `third_party/swiftshader/src/Vulkan/`:

`VkConfig.hpp`:
- `SWIFTSHADER_DEVICE_NAME` -> `"NVIDIA GeForce RTX 3060"`
- `SWIFTSHADER_UUID` -> opaque binary bytes (was the literal ASCII
  `"SwiftShaderUUID"`, readable via `VkPhysicalDeviceIDProperties`)
- `API_VERSION` -> `VK_MAKE_API_VERSION(0, 1, 3, 260)` (real NVIDIA capture:
  "Vulkan 1.3.260")
- `DRIVER_VERSION` -> NVIDIA bit-packed `(545<<22)|(29<<14)|(6<<6)|0` -
  ANGLE decodes vendor-specific fields with `ANGLE_VK_VERSION_*_NVIDIA`
  macros, so the encoding MUST match the claimed vendor or the decoded
  version string is garbage
- `VENDOR_ID` -> `0x10DE` (NVIDIA), `DEVICE_ID` -> `0x2503` (RTX 3060 GA106;
  Dawn masks to `0x2500` -> `gpu_info.json` -> architecture "Ampere")

`VkPhysicalDevice.cpp`:
- `deviceType`: `VK_PHYSICAL_DEVICE_TYPE_CPU` -> `_DISCRETE_GPU` (feeds
  Dawn's `wgpu::AdapterType::CPU` classification)
- `deviceName`: drops the `" (Subzero)"` Reactor JIT suffix
- `getDriverProperties`: `driverID` -> `VK_DRIVER_ID_NVIDIA_PROPRIETARY_KHR`,
  `driverName` -> `"NVIDIA"`, `driverInfo` -> `"545.29.06"`,
  `conformanceVersion` -> `{1,3,7,1}` - this struct is the source of the
  literal "SwiftShader driver" tail in the ANGLE renderer string and feeds
  `mDriverDescription` in Dawn

Resulting surfaces (predicted; verify with the probe harness post-build):
- WebGL `UNMASKED_RENDERER_WEBGL`:
  `ANGLE (NVIDIA, Vulkan 1.3.260 (NVIDIA NVIDIA GeForce RTX 3060 (0x00002503)), NVIDIA-545.29.6.0)`
  - the doubled "NVIDIA NVIDIA" is the REAL quirk: ANGLE prepends the vendor
  name when vendorID is NVIDIA even though deviceName already contains it
- `adapter.info`: `vendor: "nvidia"`, `architecture: "ampere"`,
  `AdapterType::DiscreteGPU` internally, no longer classified as Dawn's
  fallback adapter (`IsGoogleSwiftshader` keys on vendorID+deviceID)
- `GPUInfo::UsesSwiftShader()` (string match on `gl_renderer`) goes false -
  Chrome's own blocklist/safety paths treat the stack as hardware

Deliberately NOT patched (deferred, see "Patch tiers"):
- `VkPhysicalDeviceLimits`/`MAX_*` constants: WebGPU `adapter.limits` are
  Dawn-normalized to its own defaults already (observed 256/8192 match real
  Chrome); WebGL numeric params pass through ANGLE caps - compare against a
  real-GPU capture before touching
- Dawn's feature set (21 entries incl. mobile-only `texture-compression-etc2`/
  `astc`): needs `PhysicalDeviceVk::InitializeSupportedFeaturesImpl` pruning -
  the "supports everything" shape stays incoherent for now
- memory heaps / queue families / extension list: not web-visible

The `gpu-identity` PATCH_ID is registered in `PATCH_IDS` for manifest
gating, same convention as the rest of the patch family.
