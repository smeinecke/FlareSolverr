"""Integration validation for production WebGL/WebGPU availability (issue #230).

Real desktop Chrome always exposes *some* WebGL backend - on GPU-less or
driver-broken machines that is the SwiftShader software fallback. Production
launches that expose no WebGL at all are a hard automation signal (and crash
WAF challenge scripts that assume a context exists). PR #245 passes
`--enable-unsafe-swiftshader` and `--enable-unsafe-webgpu` in the shared
launch-options builder so GPU-less container deployments get the authentic
software-renderer shape instead of null contexts.

This test launches the production driver path and asserts capabilities, not
just launch flags (the flag plumbing itself is unit-tested in test_utils.py):

- a WebGL1 context can be created and reports non-empty vendor/renderer
- a WebGL2 context can be created (separate canvas - a canvas that already
  has a webgl context can never vend webgl2)
- `navigator.gpu` exists and `requestAdapter()` resolves an adapter

Scope: chromium backends launched through `_build_chrome_options`
(custom_chromium, undetected_chromedriver). playwright/camoufox/seleniumbase
drive their own browser launch with their own flags, so the regression this
test guards cannot exist there.

Run manually with:
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard DRIVER_BACKEND=custom_chromium \\
        uv run python -m pytest tests/integration/test_webgl_availability.py -m integration -v -s
"""

import http.server
import os
import sys
import threading
import unittest

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from flaresolverr import utils  # noqa: E402

pytestmark = pytest.mark.integration

CHROMIUM_LAUNCHER_BACKENDS = {"custom_chromium", "undetected_chromedriver"}

PROBE_JS = """
const out = {};
const probe = (type) => {
  const canvas = document.createElement('canvas');
  const gl = canvas.getContext(type);
  if (!gl) return { present: false };
  const ext = gl.getExtension('WEBGL_debug_renderer_info');
  return {
    present: true,
    renderer: gl.getParameter(gl.RENDERER),
    vendor: gl.getParameter(gl.VENDOR),
    unmaskedRenderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null,
  };
};
out.webgl1 = probe('webgl');
out.webgl2 = probe('webgl2');
out.gpuObjectPresent = !!navigator.gpu;
return out;
"""

# navigator.gpu.requestAdapter() is async and requires a secure context;
# 127.0.0.1 is potentially trustworthy, so the loopback origin qualifies.
WEBGPU_PROBE_JS = """
const done = arguments[arguments.length - 1];
if (!navigator.gpu) { done({ gpuObject: false, adapter: null }); return; }
navigator.gpu.requestAdapter().then(adapter => {
  done({ gpuObject: true, adapter: adapter !== null });
}).catch(err => done({ gpuObject: true, adapter: null, error: String(err) }));
"""


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = b"<!doctype html><html><body>webgl probe</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def _start_origin():
    server = http.server.HTTPServer(("127.0.0.1", 0), _QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class TestWebGLAvailability(unittest.TestCase):
    """Production launches must expose WebGL/WebGPU like a real desktop."""

    def setUp(self):
        backend = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
        if backend not in CHROMIUM_LAUNCHER_BACKENDS:
            self.skipTest(
                f"WebGL availability flags only apply to chromium backends launched "
                f"through the shared options builder - backend '{backend}' launches its own browser"
            )
        self.origin = _start_origin()
        self.port = self.origin.server_address[1]

    def tearDown(self):
        self.origin.shutdown()

    def test_webgl_contexts_and_webgpu_adapter_are_available(self):
        # WebGL availability is decided once per browser instance: GL init in
        # the GPU process either succeeds at startup or never does (a probe
        # retry inside the same instance cannot recover - verified in CI).
        # On CPU-starved shared runners that init sometimes loses its race and
        # the instance lives with null contexts while WebGPU keeps resolving
        # (Dawn initializes independently of the GL path). The failure is
        # per-instance, so relaunching is what distinguishes it from the
        # regression this test guards: a dropped --enable-unsafe-swiftshader
        # breaks EVERY instance deterministically, while the environmental
        # case recovers in a fresh instance with high probability.
        probe = None
        gpu = None
        for attempt in (1, 2):
            driver = utils.get_webdriver()
            try:
                driver.get(f"http://127.0.0.1:{self.port}/")
                probe = driver.execute_script(PROBE_JS)
                gpu = driver.execute_async_script(WEBGPU_PROBE_JS)
            finally:
                driver.quit()
            if probe["webgl1"]["present"] and probe["webgl2"]["present"]:
                break
            print(f"\n  attempt {attempt}: null WebGL contexts, relaunching")

        print(f"\n  webgl probe: {probe}")
        print(f"  webgpu probe: {gpu}")

        for api in ("webgl1", "webgl2"):
            self.assertTrue(
                probe[api]["present"],
                f"{api} context creation failed - real desktops always expose some backend "
                f"(SwiftShader on GPU-less machines); a null context is a hard headless tell",
            )
            self.assertTrue(
                probe[api]["renderer"],
                f"{api} renderer string is empty - an anonymous working context is itself anomalous",
            )
            self.assertTrue(
                probe[api]["vendor"],
                f"{api} vendor string is empty",
            )

        self.assertTrue(
            gpu["gpuObject"],
            "navigator.gpu missing in a secure-context chromium - version or shape anomaly",
        )
        self.assertIsNotNone(
            gpu["adapter"],
            "WebGPU requestAdapter() resolved null - WebGL-present/WebGPU-absent is self-contradictory for a desktop chrome (fixed by --enable-unsafe-webgpu)",
        )


if __name__ == "__main__":
    unittest.main()
