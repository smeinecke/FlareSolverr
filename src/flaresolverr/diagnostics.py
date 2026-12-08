"""Browser consistency diagnostics for the custom Chromium build.

These utilities collect native browser state from the main window, iframes,
dedicated workers and shared workers without modifying page state. They are
intended for development and integration validation, not for runtime stealth.
"""

import json
from typing import Any

from selenium.webdriver.chrome.webdriver import WebDriver

BROWSER_CONSISTENCY_SCRIPT = """
(() => {
  const done = arguments[arguments.length - 1];
  const collectNavigator = (nav) => ({
    webdriver: nav.webdriver,
    typeof_webdriver: typeof nav.webdriver,
    userAgent: nav.userAgent,
    platform: nav.platform,
    language: nav.language,
    languages: Array.isArray(nav.languages) ? [...nav.languages] : nav.languages,
    hardwareConcurrency: nav.hardwareConcurrency,
    userAgentData: nav.userAgentData ? {
      brands: nav.userAgentData.brands,
      mobile: nav.userAgentData.mobile,
      platform: nav.userAgentData.platform,
    } : null,
  });

  const collectWindow = (w) => ({
    outerWidth: w.outerWidth,
    outerHeight: w.outerHeight,
    innerWidth: w.innerWidth,
    innerHeight: w.innerHeight,
    screenX: w.screenX,
    screenY: w.screenY,
    screen: {
      width: w.screen.width,
      height: w.screen.height,
      availWidth: w.screen.availWidth,
      availHeight: w.screen.availHeight,
      availLeft: w.screen.availLeft,
      availTop: w.screen.availTop,
    },
    mediaQueries: {
      deviceWidth: w.matchMedia(`(device-width: ${w.screen.width}px)`).matches,
      deviceHeight: w.matchMedia(`(device-height: ${w.screen.height}px)`).matches,
    },
    visualViewport: w.visualViewport ? {
      width: w.visualViewport.width,
      height: w.visualViewport.height,
      scale: w.visualViewport.scale,
      offsetLeft: w.visualViewport.offsetLeft,
      offsetTop: w.visualViewport.offsetTop,
      pageLeft: w.visualViewport.pageLeft,
      pageTop: w.visualViewport.pageTop,
    } : null,
  });

  const probeAPIs = () => {
    const desc = (obj, name) => {
      const d = Object.getOwnPropertyDescriptor(obj, name);
      if (!d) return null;
      return {
        own: true,
        get: d.get ? d.get.toString().slice(0, 80) : null,
        set: d.set ? d.set.toString().slice(0, 80) : null,
        value: d.value,
        configurable: d.configurable,
        enumerable: d.enumerable,
      };
    };
    const protoDesc = (proto, name) => {
      const d = Object.getOwnPropertyDescriptor(proto, name);
      if (!d) return null;
      return {
        own: false,
        get: d.get ? d.get.toString().slice(0, 80) : null,
        set: d.set ? d.set.toString().slice(0, 80) : null,
        value: d.value,
        configurable: d.configurable,
        enumerable: d.enumerable,
      };
    };

    return {
      Worker: {
        own: desc(window, "Worker"),
        prototype: typeof Worker !== "undefined" ? Worker.toString().slice(0, 80) : null,
      },
      navigator_language: {
        language: protoDesc(Navigator.prototype, "language"),
        languages: protoDesc(Navigator.prototype, "languages"),
      },
      permissions_query: {
        own: desc(navigator.permissions, "query"),
        prototype: protoDesc(Permissions.prototype, "query"),
      },
      enumerateDevices: {
        own: desc(navigator.mediaDevices, "enumerateDevices"),
        prototype: protoDesc(MediaDevices.prototype, "enumerateDevices"),
      },
      webgl_getParameter: typeof WebGLRenderingContext !== "undefined" ? {
        own: desc(WebGLRenderingContext.prototype, "getParameter"),
        native_string: WebGLRenderingContext.prototype.getParameter.toString().slice(0, 80),
      } : null,
      error_prepareStackTrace: {
        own: desc(Error, "prepareStackTrace"),
        value: Error.prepareStackTrace,
      },
    };
  };

  const main = {
    navigator: collectNavigator(navigator),
    window: collectWindow(window),
    apis: probeAPIs(),
  };

  let iframe = null;
  try {
    const iframeEl = document.createElement("iframe");
    iframeEl.style.display = "none";
    document.body.appendChild(iframeEl);
    const iframeWindow = iframeEl.contentWindow;
    iframe = {
      navigator: collectNavigator(iframeWindow.navigator),
      window: collectWindow(iframeWindow),
      apis: (() => {
        const ctx = iframeWindow;
        const desc = (obj, name) => {
          const d = Object.getOwnPropertyDescriptor(obj, name);
          if (!d) return null;
          return {
            own: true,
            get: d.get ? d.get.toString().slice(0, 80) : null,
            set: d.set ? d.set.toString().slice(0, 80) : null,
            value: d.value,
            configurable: d.configurable,
            enumerable: d.enumerable,
          };
        };
        const protoDesc = (proto, name) => {
          const d = Object.getOwnPropertyDescriptor(proto, name);
          if (!d) return null;
          return {
            own: false,
            get: d.get ? d.get.toString().slice(0, 80) : null,
            set: d.set ? d.set.toString().slice(0, 80) : null,
            value: d.value,
            configurable: d.configurable,
            enumerable: d.enumerable,
          };
        };
        return {
          permissions_query: {
            own: ctx.navigator.permissions ? desc(ctx.navigator.permissions, "query") : null,
            prototype: protoDesc(ctx.Permissions.prototype, "query"),
          },
          enumerateDevices: {
            own: ctx.navigator.mediaDevices ? desc(ctx.navigator.mediaDevices, "enumerateDevices") : null,
            prototype: protoDesc(ctx.MediaDevices.prototype, "enumerateDevices"),
          },
          webgl_getParameter: typeof ctx.WebGLRenderingContext !== "undefined" ? {
            own: desc(ctx.WebGLRenderingContext.prototype, "getParameter"),
            native_string: ctx.WebGLRenderingContext.prototype.getParameter.toString().slice(0, 80),
          } : null,
          error_prepareStackTrace: {
            own: desc(ctx.Error, "prepareStackTrace"),
            value: ctx.Error.prepareStackTrace,
          },
        };
      })(),
    };
    document.body.removeChild(iframeEl);
  } catch (e) {
    iframe = { error: e.message };
  }

  const toTrustedScriptURL = (url) => {
    try {
      if (typeof trustedTypes !== "undefined" && trustedTypes.createPolicy) {
        const policy = trustedTypes.createPolicy("fs-diag", {
          createScriptURL: (s) => s,
        });
        return policy.createScriptURL(url);
      }
    } catch (_) {}
    return url;
  };

  const runWorker = (script) => new Promise((resolve) => {
    try {
      const blob = new Blob([script], { type: "application/javascript" });
      const url = toTrustedScriptURL(URL.createObjectURL(blob));
      const w = new Worker(url);
      w.onmessage = (e) => resolve({ ok: e.data });
      w.onerror = (e) => resolve({ error: e.message });
    } catch (e) {
      resolve({ error: e.message });
    }
  });

  const workerScript = `
    (function() {
      const desc = (obj, name) => {
        const d = Object.getOwnPropertyDescriptor(obj, name);
        return d ? { own: true, toString: d.toString ? d.toString() : null } : null;
      };
      const protoDesc = (proto, name) => {
        const d = Object.getOwnPropertyDescriptor(proto, name);
        return d ? { own: false, toString: d.toString ? d.toString() : null } : null;
      };
      const probeAPIs = () => ({
        permissions_query: {
          own: navigator.permissions ? desc(navigator.permissions, "query") : null,
          prototype: typeof navigator.permissions !== "undefined" && Permissions ? protoDesc(Permissions.prototype, "query") : null,
        },
        enumerateDevices: {
          own: navigator.mediaDevices ? desc(navigator.mediaDevices, "enumerateDevices") : null,
          prototype: typeof MediaDevices !== "undefined" ? protoDesc(MediaDevices.prototype, "enumerateDevices") : null,
        },
        webgl_getParameter: typeof WebGLRenderingContext !== "undefined" ? {
          own: desc(WebGLRenderingContext.prototype, "getParameter"),
          native_string: WebGLRenderingContext.prototype.getParameter.toString().slice(0, 80),
        } : null,
        error_prepareStackTrace: {
          own: desc(Error, "prepareStackTrace"),
          value: Error.prepareStackTrace,
        },
      });
      self.postMessage(({
        navigator: {
          webdriver: navigator.webdriver,
          typeof_webdriver: typeof navigator.webdriver,
          userAgent: navigator.userAgent,
          platform: navigator.platform,
          language: navigator.language,
          languages: Array.isArray(navigator.languages) ? [...navigator.languages] : navigator.languages,
          hardwareConcurrency: navigator.hardwareConcurrency,
          userAgentData: navigator.userAgentData ? {
            brands: navigator.userAgentData.brands,
            mobile: navigator.userAgentData.mobile,
            platform: navigator.userAgentData.platform,
          } : null,
        },
        apis: probeAPIs(),
      }));
    })();
  `;

  const sharedWorkerScript = `
    self.onconnect = (e) => {
      const port = e.ports[0];
      (function() {
        const desc = (obj, name) => {
          const d = Object.getOwnPropertyDescriptor(obj, name);
          return d ? { own: true, toString: d.toString ? d.toString() : null } : null;
        };
        const protoDesc = (proto, name) => {
          const d = Object.getOwnPropertyDescriptor(proto, name);
          return d ? { own: false, toString: d.toString ? d.toString() : null } : null;
        };
        const probeAPIs = () => ({
          permissions_query: {
            own: navigator.permissions ? desc(navigator.permissions, "query") : null,
            prototype: typeof navigator.permissions !== "undefined" && Permissions ? protoDesc(Permissions.prototype, "query") : null,
          },
          enumerateDevices: {
            own: navigator.mediaDevices ? desc(navigator.mediaDevices, "enumerateDevices") : null,
            prototype: typeof MediaDevices !== "undefined" ? protoDesc(MediaDevices.prototype, "enumerateDevices") : null,
          },
          webgl_getParameter: typeof WebGLRenderingContext !== "undefined" ? {
            own: desc(WebGLRenderingContext.prototype, "getParameter"),
            native_string: WebGLRenderingContext.prototype.getParameter.toString().slice(0, 80),
          } : null,
          error_prepareStackTrace: {
            own: desc(Error, "prepareStackTrace"),
            value: Error.prepareStackTrace,
          },
        });
        port.postMessage(({
          navigator: {
            webdriver: navigator.webdriver,
            typeof_webdriver: typeof navigator.webdriver,
            userAgent: navigator.userAgent,
            platform: navigator.platform,
            language: navigator.language,
            languages: Array.isArray(navigator.languages) ? [...navigator.languages] : navigator.languages,
            hardwareConcurrency: navigator.hardwareConcurrency,
            userAgentData: navigator.userAgentData ? {
              brands: navigator.userAgentData.brands,
              mobile: navigator.userAgentData.mobile,
              platform: navigator.userAgentData.platform,
            } : null,
          },
          apis: probeAPIs(),
        }));
      })();
    };
  `;

  return new Promise((resolve) => {
    (async () => {
      const worker = await runWorker(workerScript);
      let shared = null;
      try {
        if (typeof SharedWorker !== "undefined") {
          const blob = new Blob([sharedWorkerScript], { type: "application/javascript" });
          const url = toTrustedScriptURL(URL.createObjectURL(blob));
          const sw = new SharedWorker(url);
          shared = await new Promise((r) => {
            sw.port.onmessage = (e) => r({ ok: e.data });
            sw.port.onerror = (e) => r({ error: e.message });
            sw.port.start();
            setTimeout(() => r({ error: "timeout" }), 2000);
          });
        } else {
          shared = { error: "SharedWorker not supported" };
        }
      } catch (e) {
        shared = { error: e.message };
      }

      done({
        main,
        iframe,
        dedicated_worker: worker,
        shared_worker: shared,
      });
    })();
  });
})();
"""


def collect_browser_consistency(driver: WebDriver, page_url: str | None = None) -> dict[str, Any]:
    """Execute the consistency diagnostic and return the parsed result.

    Args:
        driver: A Selenium WebDriver connected to a Chromium instance.
        page_url: Optional URL to load before running the diagnostic. A regular
            http/https origin avoids Trusted Types and origin restrictions that
            can prevent Worker/SharedWorker construction from data: URLs.
    """
    if page_url:
        driver.get(page_url)
    elif not driver.current_url or driver.current_url == "about:blank":
        driver.get("data:text/html,<html><body></body></html>")
    driver.execute_script("return document.body")  # ensure a body exists
    result = driver.execute_async_script(BROWSER_CONSISTENCY_SCRIPT)
    if isinstance(result, str):
        return json.loads(result)
    return result


NOISE_PROBE_SCRIPT = r"""
(async () => {
  const done = arguments[arguments.length - 1];
  const out = {};
  const b64 = (u8) => {
    let s = '';
    const step = 8192;
    for (let i = 0; i < u8.length; i += step) {
      s += String.fromCharCode.apply(null, u8.subarray(i, i + step));
    }
    return btoa(s);
  };
  try {
    // --- Canvas 2D readback ---------------------------------------------
    // Alpha-255 pattern: premultiplied roundtrip is the identity for alpha
    // 1.0, so input bytes survive losslessly and noise positions stand out.
    const W = 64, H = 64;
    const cv = document.createElement('canvas');
    cv.width = W; cv.height = H;
    const ctx = cv.getContext('2d', { willReadFrequently: true });
    const img = ctx.createImageData(W, H);
    for (let y = 0; y < H; y++) {
      for (let x = 0; x < W; x++) {
        const o = (y * W + x) * 4;
        img.data[o] = (x * 3 + 11) & 0xff;
        img.data[o + 1] = (y * 5 + 7) & 0xff;
        img.data[o + 2] = ((x + y) * 2 + 1) & 0xff;
        img.data[o + 3] = 255;
      }
    }
    ctx.putImageData(img, 0, 0);
    out.canvas_input = b64(new Uint8Array(img.data.buffer.slice(0)));
    const read1 = ctx.getImageData(0, 0, W, H);
    out.canvas_read1 = b64(new Uint8Array(read1.data.buffer.slice(0)));
    const read2 = ctx.getImageData(0, 0, W, H);
    out.canvas_read2 = b64(new Uint8Array(read2.data.buffer.slice(0)));
    // Out-of-bounds readback: fully outside the canvas content region.
    const readOob = ctx.getImageData(1000, 1000, W, H);
    out.canvas_oob = b64(new Uint8Array(readOob.data.buffer.slice(0)));
    // Tiny readback below the 8x8 noise gate.
    const tiny = ctx.getImageData(0, 0, 4, 4);
    out.canvas_tiny = b64(new Uint8Array(tiny.data.buffer.slice(0)));
    // Solid-fill exactness probe (v2): uniform content must round-trip
    // bit-exact - real hardware has zero variance there, so any deviation
    // is proof of manipulation to readback-analysis detectors.
    const sv = document.createElement('canvas');
    sv.width = W; sv.height = H;
    const sctx = sv.getContext('2d', { willReadFrequently: true });
    sctx.fillStyle = 'rgb(63,123,200)';
    sctx.fillRect(0, 0, W, H);
    const solid = sctx.getImageData(0, 0, W, H);
    out.canvas_solid = b64(new Uint8Array(solid.data.buffer.slice(0)));

    // --- toDataURL roundtrip --------------------------------------------
    // PNG is lossless: decode the export into a second canvas and read it
    // back. Noise positions are x/y-deterministic, so export noise and
    // readback noise coincide pixel-perfectly when consistent.
    const dataUrl = cv.toDataURL('image/png');
    out.data_url_len = dataUrl.length;
    out.data_url_head = dataUrl.slice(0, 64);
    const im = new Image();
    await new Promise((resolve, reject) => {
      im.onload = resolve;
      im.onerror = reject;
      im.src = dataUrl;
    });
    const cv2 = document.createElement('canvas');
    cv2.width = W; cv2.height = H;
    const ctx2 = cv2.getContext('2d', { willReadFrequently: true });
    ctx2.drawImage(im, 0, 0);
    const roundtrip = ctx2.getImageData(0, 0, W, H);
    out.dataurl_roundtrip = b64(new Uint8Array(roundtrip.data.buffer.slice(0)));

    // --- measureText ------------------------------------------------------
    ctx.font = '16px sans-serif';
    out.measure_text = ctx.measureText('noise probe string').width;
    out.measure_text_2 = ctx.measureText('wwwwwwww').width;

    // --- geometry ---------------------------------------------------------
    const div = document.createElement('div');
    div.style.cssText =
      'position:absolute;left:137px;top:71px;width:200px;height:100px;margin:0;padding:0;border:0';
    document.body.appendChild(div);
    const r = div.getBoundingClientRect();
    out.rect = { x: r.x, y: r.y, width: r.width, height: r.height };
    const rl = div.getClientRects()[0];
    out.rect_list = rl ? { x: rl.x, y: rl.y, width: rl.width, height: rl.height } : null;
    // Fractionally positioned element (v2): positions carrying a natural
    // fractional part are the noise surface; integer positions above must
    // stay exact.
    const fdiv = document.createElement('div');
    fdiv.style.cssText =
      'position:absolute;left:437.5px;top:271.25px;width:200px;height:100px;margin:0;padding:0;border:0';
    document.body.appendChild(fdiv);
    const fr = fdiv.getBoundingClientRect();
    out.rect_frac = { x: fr.x, y: fr.y, width: fr.width, height: fr.height };
    // Detached element: no layout box, must stay exactly zero.
    const detached = document.createElement('div');
    const dr = detached.getBoundingClientRect();
    out.rect_detached = { x: dr.x, y: dr.y, width: dr.width, height: dr.height };
    // Range rects over a text span.
    const span = document.createElement('span');
    span.textContent = 'range probe';
    span.style.cssText = 'position:absolute;left:51px;top:33px;font-size:16px';
    document.body.appendChild(span);
    const range = document.createRange();
    range.selectNodeContents(span);
    const rr = range.getBoundingClientRect();
    out.range_rect = { x: rr.x, y: rr.y, width: rr.width, height: rr.height };
    const rl2 = range.getClientRects();
    out.range_rects_count = rl2.length;
    // Hit testing must be unaffected by readback noise (uses layout, not
    // the noised rects): elementFromPoint at the div center finds the div.
    const hit = document.elementFromPoint(137 + 100, 71 + 50);
    out.hit_test = hit === div;

    // --- offline audio ----------------------------------------------------
    // Silence render at an explicit non-48k rate: checks both the noise
    // series and that the application-requested sample rate is honored.
    const SR = 44100;
    const LEN = 256;
    const actx = new OfflineAudioContext(1, LEN, SR);
    const rendered = await actx.startRendering();
    out.audio_sample_rate = rendered.sampleRate;
    out.audio_length = rendered.length;
    out.audio_channels = rendered.numberOfChannels;
    out.audio_silence = b64(new Uint8Array(rendered.getChannelData(0).buffer.slice(0)));
    // Above-unity signal: 0.8 constant at gain 2.0 renders ~1.6 - the clamp
    // behavior on content exceeding the nominal range is compat-relevant.
    const actx2 = new OfflineAudioContext(1, 64, SR);
    const srcBuf = actx2.createBuffer(1, 64, SR);
    const ch = srcBuf.getChannelData(0);
    for (let i = 0; i < 64; i++) ch[i] = 0.8;
    const src = actx2.createBufferSource();
    src.buffer = srcBuf;
    const gain = actx2.createGain();
    gain.gain.value = 2.0;
    src.connect(gain).connect(actx2.destination);
    src.start();
    const rendered2 = await actx2.startRendering();
    out.audio_hot = b64(new Uint8Array(rendered2.getChannelData(0).buffer.slice(0)));
    // Moderate constant content (v2): nonzero samples must carry noise;
    // constant DC renders exactly on real hardware too, but the v2 spec
    // keeps noise on nonzero content for naive-hash linkability breaking.
    const actx3 = new OfflineAudioContext(1, 64, SR);
    const srcBuf3 = actx3.createBuffer(1, 64, SR);
    const ch3 = srcBuf3.getChannelData(0);
    for (let i = 0; i < 64; i++) ch3[i] = 0.3;
    const src3 = actx3.createBufferSource();
    src3.buffer = srcBuf3;
    src3.connect(actx3.destination);
    src3.start();
    const rendered3 = await actx3.startRendering();
    out.audio_dc = b64(new Uint8Array(rendered3.getChannelData(0).buffer.slice(0)));

    // --- WebGL readPixels ---------------------------------------------------
    const wgl = document.createElement('canvas');
    wgl.width = W; wgl.height = H;
    const gl = wgl.getContext('webgl');
    if (gl) {
      // Two-tone scissored clear (v2): a uniform clear is correctly unnoised
      // under content-aware gating, so the noise validation needs an edge.
      gl.enable(gl.SCISSOR_TEST);
      gl.scissor(0, 0, W / 2, H);
      gl.clearColor(0.2, 0.4, 0.6, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.scissor(W / 2, 0, W / 2, H);
      gl.clearColor(0.8, 0.2, 0.35, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.disable(gl.SCISSOR_TEST);
      const px = new Uint8Array(W * H * 4);
      gl.readPixels(0, 0, W, H, gl.RGBA, gl.UNSIGNED_BYTE, px);
      out.webgl_read = b64(px);
      // Uniform-clear exactness probe: re-clear the whole buffer one color.
      gl.clearColor(0.3, 0.5, 0.7, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      const unif = new Uint8Array(W * H * 4);
      gl.readPixels(0, 0, W, H, gl.RGBA, gl.UNSIGNED_BYTE, unif);
      out.webgl_uniform = b64(unif);
      // restore the two-tone content for the guard-body probe below
      gl.enable(gl.SCISSOR_TEST);
      gl.scissor(0, 0, W / 2, H);
      gl.clearColor(0.2, 0.4, 0.6, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.scissor(W / 2, 0, W / 2, H);
      gl.clearColor(0.8, 0.2, 0.35, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.disable(gl.SCISSOR_TEST);
      // Sentinel test: noise must respect the view offset - bytes before
      // and after the target region carry a sentinel pattern.
      const GUARD = 64;
      const backing = new Uint8Array(GUARD + W * H * 4 + GUARD);
      backing.fill(0xaa);
      const view = new Uint8Array(backing.buffer, GUARD, W * H * 4);
      gl.readPixels(0, 0, W, H, gl.RGBA, gl.UNSIGNED_BYTE, view);
      out.webgl_guard_pre = b64(backing.subarray(0, GUARD).slice());
      out.webgl_guard_post = b64(backing.subarray(GUARD + W * H * 4).slice());
      out.webgl_guard_body = b64(view.slice());
      // Small read below the noise gate.
      const small = new Uint8Array(4 * 4 * 4);
      gl.readPixels(0, 0, 4, 4, gl.RGBA, gl.UNSIGNED_BYTE, small);
      out.webgl_small = b64(small);
    } else {
      out.webgl_read = null;
    }

    // --- storage quota (Patch 17 regression anchor) ------------------------
    if (navigator.storage && navigator.storage.estimate) {
      const est = await navigator.storage.estimate();
      out.quota = est.quota;
    } else {
      out.quota = null;
    }

    done(JSON.stringify(out));
  } catch (e) {
    done(JSON.stringify({ error: String(e && e.message || e), stack: String(e && e.stack || '') }));
  }
})();
"""


def collect_noise_probes(driver: WebDriver, page_url: str | None = None) -> dict[str, Any]:
    """Run the Patch 21 readback-noise probe battery and return raw data.

    Byte buffers are base64-encoded strings; comparison against the python
    reference constructions happens test-side so the probe stays seed-
    agnostic.
    """
    if page_url:
        driver.get(page_url)
    elif not driver.current_url or driver.current_url == "about:blank":
        driver.get("data:text/html,<html><body></body></html>")
    driver.execute_script("return document.body")
    result = driver.execute_async_script(NOISE_PROBE_SCRIPT)
    if isinstance(result, str):
        return json.loads(result)
    return result
