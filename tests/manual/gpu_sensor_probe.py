"""Runtime GPU-measurement probe for anti-bot sensor analysis.

Hooks every graphics-measurement API surface (WebGL getParameter/getExtension/
getShaderPrecisionFormat/readPixels, canvas readback, WebGPU adapter/device/
shader/pipeline/buffer/dispatch/readback, GPUAdapter info/features/limits
getters) in the page, all frames, and workers via a constructor-injected
prelude. Events stream through console.debug -> chromedriver browser log, so
they survive challenge navigations.

Usage (from repo root):
    PYTHONDONTWRITEBYTECODE=1 STEALTH_MODE=standard HEADLESS=true \
        uv run python tests/manual/gpu_sensor_probe.py [url] [outfile] [wait_s]

Used to produce the measurements in GPU_FINGERPRINTING.md.
"""
import sys, time, json, re, os
sys.path.insert(0, "src")
os.environ.setdefault("STEALTH_MODE", "standard")
os.environ.setdefault("HEADLESS", "true")
from flaresolverr import utils

target = sys.argv[1] if len(sys.argv) > 1 else "https://www.scrapingcourse.com/cloudflare-challenge"
outfile = sys.argv[2] if len(sys.argv) > 2 else "/tmp/gpu_probe.json"
wait = int(sys.argv[3]) if len(sys.argv) > 3 else 35

PAGE_PROBE = r"""// Deep WebGPU measurement-surface hooks - shared by page and worker preludes.
// Expects rec()/short() helpers already defined by the host prelude.
function __glprobeHookWebGPU(rec, short) {
    if (typeof navigator === 'undefined' || !navigator.gpu) return;
    try { __glprobeHookAdapterGetters(rec, short); } catch(e) { rec({t:'webgpu.getterhook ERR', err:String(e&&e.message||e)}); }
    const origRA = navigator.gpu.requestAdapter.bind(navigator.gpu);
    navigator.gpu.requestAdapter = function() {
        rec({t: 'webgpu.requestAdapter', args: short(JSON.stringify(arguments[0]||{}))});
        return origRA.apply(null, arguments).then(function(adapter) {
            if (!adapter) { rec({t: 'webgpu.adapter null'}); return adapter; }
            rec({t: 'webgpu.adapter ok'});
            try {
                // static fingerprint surface: info + features + limits
                if (adapter.info) {
                    rec({t: 'webgpu.adapter.info', r: short(JSON.stringify({vendor: adapter.info.vendor, architecture: adapter.info.architecture, device: adapter.info.device, description: adapter.info.description}), 300)});
                }
                if (adapter.requestAdapterInfo) {
                    adapter.requestAdapterInfo().then(function(info) {
                        rec({t: 'webgpu.adapterInfo()', r: short(JSON.stringify(info), 300)});
                    }).catch(function(){});
                }
                if (adapter.features) {
                    rec({t: 'webgpu.adapter.features', count: adapter.features.size, r: short(Array.from(adapter.features).join(' '), 400)});
                }
                if (adapter.limits) {
                    const lim = {};
                    for (const k of ['maxTextureDimension2D','maxComputeWorkgroupSizeX','maxComputeInvocationsPerWorkgroup','maxBufferSize','maxStorageBuffersPerShaderStage','maxBindGroups']) {
                        try { lim[k] = adapter.limits[k]; } catch(e) {}
                    }
                    rec({t: 'webgpu.adapter.limits', r: short(JSON.stringify(lim), 300)});
                }
                const origRD = adapter.requestDevice.bind(adapter);
                adapter.requestDevice = function() {
                    rec({t: 'webgpu.requestDevice', args: short(JSON.stringify(arguments[0]||{}), 200)});
                    return origRD.apply(null, arguments).then(function(device) {
                        __glprobeHookDevice(device, rec, short);
                        return device;
                    });
                };
            } catch(e) { rec({t: 'webgpu.capture ERROR', err: String(e && e.message || e)}); }
            return adapter;
        });
    };
}

function __glprobeHookDevice(device, rec, short) {
    if (!device || device.__glprobeHooked) return;
    try { device.__glprobeHooked = true; } catch(e) { return; }
    const wrap = function(obj, fn, logger) {
        const orig = obj[fn];
        if (!orig) return;
        obj[fn] = function() {
            const r = orig.apply(this, arguments);
            try { logger(arguments, r); } catch(e) {}
            return r;
        };
    };
    wrap(device, 'createShaderModule', function(args) {
        const code = args[0] && args[0].code ? args[0].code : '';
        rec({t: 'webgpu.createShaderModule', len: code.length, src: short(code, 350)});
    });
    wrap(device, 'createComputePipeline', function(args) { rec({t: 'webgpu.createComputePipeline'}); });
    wrap(device, 'createComputePipelineAsync', function(args) { rec({t: 'webgpu.createComputePipelineAsync'}); });
    wrap(device, 'createRenderPipeline', function(args) { rec({t: 'webgpu.createRenderPipeline'}); });
    wrap(device, 'createRenderPipelineAsync', function(args) { rec({t: 'webgpu.createRenderPipelineAsync'}); });
    wrap(device, 'createBuffer', function(args) {
        rec({t: 'webgpu.createBuffer', size: args[0] && args[0].size, usage: args[0] && args[0].usage});
    });
    wrap(device, 'createCommandEncoder', function() { rec({t: 'webgpu.createCommandEncoder'}); });
    wrap(device, 'createTexture', function(args) {
        rec({t: 'webgpu.createTexture', fmt: args[0] && args[0].format, w: args[0] && args[0].size && (args[0].size.width || args[0].size[0])});
    });
    if (device.queue) {
        wrap(device.queue, 'submit', function(args) { rec({t: 'webgpu.queue.submit', count: args[0] && args[0].length}); });
        wrap(device.queue, 'writeBuffer', function(args) { rec({t: 'webgpu.queue.writeBuffer'}); });
    }
    // pass-level: dispatch/draw + readback copies
    const origBegin = typeof GPUCommandEncoder !== 'undefined' ? GPUCommandEncoder.prototype.beginComputePass : null;
    if (origBegin && typeof GPUCommandEncoder !== 'undefined' && !GPUCommandEncoder.prototype.__glprobeComputeHooked) {
        GPUCommandEncoder.prototype.__glprobeComputeHooked = true;
        GPUCommandEncoder.prototype.beginComputePass = function() {
            rec({t: 'webgpu.beginComputePass'});
            const pass = origBegin.apply(this, arguments);
            if (pass && !pass.__glprobeHooked) {
                pass.__glprobeHooked = true;
                const od = pass.dispatchWorkgroups;
                if (od) pass.dispatchWorkgroups = function() { rec({t: 'webgpu.dispatch', x: arguments[0], y: arguments[1], z: arguments[2]}); return od.apply(this, arguments); };
            }
            return pass;
        };
    }
    const origMap = typeof GPUBuffer !== 'undefined' ? GPUBuffer.prototype.mapAsync : null;
    if (origMap && typeof GPUBuffer !== 'undefined' && !GPUBuffer.prototype.__glprobeMapHooked) {
        GPUBuffer.prototype.__glprobeMapHooked = true;
        GPUBuffer.prototype.mapAsync = function() {
            rec({t: 'webgpu.buffer.mapAsync - READBACK', mode: arguments[0]});
            return origMap.apply(this, arguments);
        };
    }
    const origCopy = typeof GPUCommandEncoder !== 'undefined' ? GPUCommandEncoder.prototype.copyBufferToBuffer : null;
    if (origCopy && typeof GPUCommandEncoder !== 'undefined' && !GPUCommandEncoder.prototype.__glprobeCopyHooked) {
        GPUCommandEncoder.prototype.__glprobeCopyHooked = true;
        GPUCommandEncoder.prototype.copyBufferToBuffer = function() {
            rec({t: 'webgpu.copyBufferToBuffer', size: arguments[4]});
            return origCopy.apply(this, arguments);
        };
    }
}

// Getter-level hooks: property reads (adapter.info/features/limits) do not
// flow through method hooks - instrument the prototype getters directly so
// ANY read by page code is recorded with a stack trace attribution.
function __glprobeHookAdapterGetters(rec, short) {
    if (typeof GPUAdapter === 'undefined' || GPUAdapter.prototype.__glprobeGettersHooked) return;
    try { GPUAdapter.prototype.__glprobeGettersHooked = true; } catch(e) {}
    for (const prop of ['info', 'features', 'limits']) {
        const desc = Object.getOwnPropertyDescriptor(GPUAdapter.prototype, prop);
        if (!desc || !desc.get) { rec({t: 'webgpu.getter ' + prop + ' MISSING'}); continue; }
        const origGet = desc.get;
        Object.defineProperty(GPUAdapter.prototype, prop, {
            configurable: true, enumerable: desc.enumerable,
            get: function() {
                rec({t: 'webgpu.adapter.' + prop + ' READ', stack: short((new Error()).stack, 200)});
                return origGet.call(this);
            }
        });
    }
}

(function() {
    if (window.__glProbeInstalled) return;
    window.__glProbeInstalled = true;
    const log = [];
    const MAX = 20000;
    function rec(entry) {
        if (log.length < MAX) log.push(entry);
        try { console.debug('GLPROBE|' + JSON.stringify(entry).slice(0, 400)); } catch(e) {}
    }
    window.__glProbeDump = function() { return JSON.stringify(log); };
    window.__glProbeCount = function() { return log.length; };

    // GL constant names worth decoding (the fingerprint-relevant ones)
    const GL_PARAMS = {
        0x1F00: 'VENDOR', 0x1F01: 'RENDERER', 0x1F02: 'VERSION',
        0x9245: 'UNMASKED_VENDOR_WEBGL', 0x9246: 'UNMASKED_RENDERER_WEBGL',
        0xD33: 'MAX_TEXTURE_SIZE', 0x84E: 'MAX_CUBE_MAP_TEXTURE_SIZE',
        0x8869: 'MAX_VERTEX_ATTRIBS', 0x8B4D: 'MAX_VERTEX_UNIFORM_VECTORS',
        0x8B4C: 'MAX_FRAGMENT_UNIFORM_VECTORS', 0x8872: 'MAX_VARYING_VECTORS',
        0x8DFB: 'MAX_VERTEX_TEXTURE_IMAGE_UNITS', 0x8871: 'MAX_TEXTURE_IMAGE_UNITS',
        0x9125: 'MAX_SAMPLES', 0x846E: 'ALIASED_LINE_WIDTH_RANGE',
        0x846D: 'ALIASED_POINT_SIZE_RANGE', 0xC0C: 'MAX_VIEWPORT_DIMS',
        0xB34: 'MAX_RENDERBUFFER_SIZE', 0x8A3A: 'SHADING_LANGUAGE_VERSION',
        0x84FF: 'MAX_TEXTURE_MAX_ANISOTROPY', 0x8CFA: 'MAX_DRAW_BUFFERS',
        0x9122: 'MAX_3D_TEXTURE_SIZE', 0x8073: 'MAX_ARRAY_TEXTURE_LAYERS'
    };
    function pname(p) { return GL_PARAMS[p] ? GL_PARAMS[p] : '0x' + p.toString(16); }

    function short(v, n) {
        try {
            let s = typeof v === 'string' ? v : (Array.isArray(v) || ArrayBuffer.isView(v)) ? Array.from(v).join(',') : String(v);
            return s.length > (n||120) ? s.slice(0, (n||120)) + '…' : s;
        } catch(e) { return '?'; }
    }

    function hookGlProto(proto, label) {
        if (!proto) return;
        const simple = ['getParameter','getExtension','getShaderPrecisionFormat','getContextAttributes','getSupportedExtensions'];
        simple.forEach(function(fn) {
            const orig = proto[fn];
            if (!orig) return;
            proto[fn] = function() {
                const r = orig.apply(this, arguments);
                try {
                    if (fn === 'getParameter') rec({t: label+'.getParameter', p: pname(arguments[0]), r: short(r, 150)});
                    else if (fn === 'getExtension') rec({t: label+'.getExtension', name: arguments[0], ok: !!r});
                    else if (fn === 'getShaderPrecisionFormat') rec({t: label+'.precision', st: arguments[0], pt: arguments[1], r: r ? (r.rangeMin+','+r.rangeMax+','+r.precision) : 'null'});
                    else if (fn === 'getContextAttributes') rec({t: label+'.contextAttrs', r: short(JSON.stringify(r))});
                    else if (fn === 'getSupportedExtensions') rec({t: label+'.supportedExts', count: r ? r.length : 0, r: short(r ? r.join(' ') : '', 400)});
                } catch(e) {}
                return r;
            };
        });
        // shader pipeline: compile/link/draw/readback - the shader-fingerprint surface
        const pipe = ['createShader','shaderSource','compileShader','createProgram','attachShader','linkProgram','useProgram','drawArrays','drawElements','readPixels','getShaderInfoLog','getProgramInfoLog','bindTexture','texImage2D'];
        pipe.forEach(function(fn) {
            const orig = proto[fn];
            if (!orig) return;
            proto[fn] = function() {
                const r = orig.apply(this, arguments);
                try {
                    if (fn === 'shaderSource') rec({t: label+'.shaderSource', len: arguments[1] ? arguments[1].length : 0, src: short(arguments[1], 300)});
                    else if (fn === 'readPixels') rec({t: label+'.readPixels', w: arguments[2], h: arguments[3], fmt: arguments[4]});
                    else if (fn === 'drawArrays' || fn === 'drawElements') rec({t: label+'.'+fn, mode: arguments[0], count: arguments[fn==='drawArrays'?2:1]});
                    else if (fn === 'compileShader' || fn === 'linkProgram' || fn === 'useProgram') rec({t: label+'.'+fn});
                    else if (fn === 'getShaderInfoLog' || fn === 'getProgramInfoLog') rec({t: label+'.'+fn, r: short(r, 200)});
                } catch(e) {}
                return r;
            };
        });
    }

    // canvas context requests
    const origGetContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function(type) {
        const ctx = origGetContext.apply(this, arguments);
        rec({t: 'canvas.getContext', type: type, ok: !!ctx});
        return ctx;
    };

    hookGlProto(window.WebGLRenderingContext && window.WebGLRenderingContext.prototype, 'webgl1');
    hookGlProto(window.WebGL2RenderingContext && window.WebGL2RenderingContext.prototype, 'webgl2');

    // readback paths
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function() {
        rec({t: 'canvas.toDataURL'});
        return origToDataURL.apply(this, arguments);
    };
    if (window.OffscreenCanvas) {
        const origOff = OffscreenCanvas.prototype.getContext;
        OffscreenCanvas.prototype.getContext = function(type) {
            const ctx = origOff.apply(this, arguments);
            rec({t: 'offscreen.getContext', type: type, ok: !!ctx});
            return ctx;
        };
    }

    try { __glprobeHookWebGPU(rec, short); } catch(e) {}
    console.log('[glprobe] installed');
})();
"""

WORKER_PRELUDE = r"""// Deep WebGPU measurement-surface hooks - shared by page and worker preludes.
// Expects rec()/short() helpers already defined by the host prelude.
function __glprobeHookWebGPU(rec, short) {
    if (typeof navigator === 'undefined' || !navigator.gpu) return;
    try { __glprobeHookAdapterGetters(rec, short); } catch(e) { rec({t:'webgpu.getterhook ERR', err:String(e&&e.message||e)}); }
    const origRA = navigator.gpu.requestAdapter.bind(navigator.gpu);
    navigator.gpu.requestAdapter = function() {
        rec({t: 'webgpu.requestAdapter', args: short(JSON.stringify(arguments[0]||{}))});
        return origRA.apply(null, arguments).then(function(adapter) {
            if (!adapter) { rec({t: 'webgpu.adapter null'}); return adapter; }
            rec({t: 'webgpu.adapter ok'});
            try {
                // static fingerprint surface: info + features + limits
                if (adapter.info) {
                    rec({t: 'webgpu.adapter.info', r: short(JSON.stringify({vendor: adapter.info.vendor, architecture: adapter.info.architecture, device: adapter.info.device, description: adapter.info.description}), 300)});
                }
                if (adapter.requestAdapterInfo) {
                    adapter.requestAdapterInfo().then(function(info) {
                        rec({t: 'webgpu.adapterInfo()', r: short(JSON.stringify(info), 300)});
                    }).catch(function(){});
                }
                if (adapter.features) {
                    rec({t: 'webgpu.adapter.features', count: adapter.features.size, r: short(Array.from(adapter.features).join(' '), 400)});
                }
                if (adapter.limits) {
                    const lim = {};
                    for (const k of ['maxTextureDimension2D','maxComputeWorkgroupSizeX','maxComputeInvocationsPerWorkgroup','maxBufferSize','maxStorageBuffersPerShaderStage','maxBindGroups']) {
                        try { lim[k] = adapter.limits[k]; } catch(e) {}
                    }
                    rec({t: 'webgpu.adapter.limits', r: short(JSON.stringify(lim), 300)});
                }
                const origRD = adapter.requestDevice.bind(adapter);
                adapter.requestDevice = function() {
                    rec({t: 'webgpu.requestDevice', args: short(JSON.stringify(arguments[0]||{}), 200)});
                    return origRD.apply(null, arguments).then(function(device) {
                        __glprobeHookDevice(device, rec, short);
                        return device;
                    });
                };
            } catch(e) { rec({t: 'webgpu.capture ERROR', err: String(e && e.message || e)}); }
            return adapter;
        });
    };
}

function __glprobeHookDevice(device, rec, short) {
    if (!device || device.__glprobeHooked) return;
    try { device.__glprobeHooked = true; } catch(e) { return; }
    const wrap = function(obj, fn, logger) {
        const orig = obj[fn];
        if (!orig) return;
        obj[fn] = function() {
            const r = orig.apply(this, arguments);
            try { logger(arguments, r); } catch(e) {}
            return r;
        };
    };
    wrap(device, 'createShaderModule', function(args) {
        const code = args[0] && args[0].code ? args[0].code : '';
        rec({t: 'webgpu.createShaderModule', len: code.length, src: short(code, 350)});
    });
    wrap(device, 'createComputePipeline', function(args) { rec({t: 'webgpu.createComputePipeline'}); });
    wrap(device, 'createComputePipelineAsync', function(args) { rec({t: 'webgpu.createComputePipelineAsync'}); });
    wrap(device, 'createRenderPipeline', function(args) { rec({t: 'webgpu.createRenderPipeline'}); });
    wrap(device, 'createRenderPipelineAsync', function(args) { rec({t: 'webgpu.createRenderPipelineAsync'}); });
    wrap(device, 'createBuffer', function(args) {
        rec({t: 'webgpu.createBuffer', size: args[0] && args[0].size, usage: args[0] && args[0].usage});
    });
    wrap(device, 'createCommandEncoder', function() { rec({t: 'webgpu.createCommandEncoder'}); });
    wrap(device, 'createTexture', function(args) {
        rec({t: 'webgpu.createTexture', fmt: args[0] && args[0].format, w: args[0] && args[0].size && (args[0].size.width || args[0].size[0])});
    });
    if (device.queue) {
        wrap(device.queue, 'submit', function(args) { rec({t: 'webgpu.queue.submit', count: args[0] && args[0].length}); });
        wrap(device.queue, 'writeBuffer', function(args) { rec({t: 'webgpu.queue.writeBuffer'}); });
    }
    // pass-level: dispatch/draw + readback copies
    const origBegin = typeof GPUCommandEncoder !== 'undefined' ? GPUCommandEncoder.prototype.beginComputePass : null;
    if (origBegin && typeof GPUCommandEncoder !== 'undefined' && !GPUCommandEncoder.prototype.__glprobeComputeHooked) {
        GPUCommandEncoder.prototype.__glprobeComputeHooked = true;
        GPUCommandEncoder.prototype.beginComputePass = function() {
            rec({t: 'webgpu.beginComputePass'});
            const pass = origBegin.apply(this, arguments);
            if (pass && !pass.__glprobeHooked) {
                pass.__glprobeHooked = true;
                const od = pass.dispatchWorkgroups;
                if (od) pass.dispatchWorkgroups = function() { rec({t: 'webgpu.dispatch', x: arguments[0], y: arguments[1], z: arguments[2]}); return od.apply(this, arguments); };
            }
            return pass;
        };
    }
    const origMap = typeof GPUBuffer !== 'undefined' ? GPUBuffer.prototype.mapAsync : null;
    if (origMap && typeof GPUBuffer !== 'undefined' && !GPUBuffer.prototype.__glprobeMapHooked) {
        GPUBuffer.prototype.__glprobeMapHooked = true;
        GPUBuffer.prototype.mapAsync = function() {
            rec({t: 'webgpu.buffer.mapAsync - READBACK', mode: arguments[0]});
            return origMap.apply(this, arguments);
        };
    }
    const origCopy = typeof GPUCommandEncoder !== 'undefined' ? GPUCommandEncoder.prototype.copyBufferToBuffer : null;
    if (origCopy && typeof GPUCommandEncoder !== 'undefined' && !GPUCommandEncoder.prototype.__glprobeCopyHooked) {
        GPUCommandEncoder.prototype.__glprobeCopyHooked = true;
        GPUCommandEncoder.prototype.copyBufferToBuffer = function() {
            rec({t: 'webgpu.copyBufferToBuffer', size: arguments[4]});
            return origCopy.apply(this, arguments);
        };
    }
}

// Getter-level hooks: property reads (adapter.info/features/limits) do not
// flow through method hooks - instrument the prototype getters directly so
// ANY read by page code is recorded with a stack trace attribution.
function __glprobeHookAdapterGetters(rec, short) {
    if (typeof GPUAdapter === 'undefined' || GPUAdapter.prototype.__glprobeGettersHooked) return;
    try { GPUAdapter.prototype.__glprobeGettersHooked = true; } catch(e) {}
    for (const prop of ['info', 'features', 'limits']) {
        const desc = Object.getOwnPropertyDescriptor(GPUAdapter.prototype, prop);
        if (!desc || !desc.get) { rec({t: 'webgpu.getter ' + prop + ' MISSING'}); continue; }
        const origGet = desc.get;
        Object.defineProperty(GPUAdapter.prototype, prop, {
            configurable: true, enumerable: desc.enumerable,
            get: function() {
                rec({t: 'webgpu.adapter.' + prop + ' READ', stack: short((new Error()).stack, 200)});
                return origGet.call(this);
            }
        });
    }
}

(function() {
    if (self.__glProbeInstalled) return;
    self.__glProbeInstalled = true;
    const log = [];
    const MAX = 20000;
    function rec(entry) {
        if (log.length < MAX) log.push(entry);
        try { console.debug('GLPROBE|' + JSON.stringify(entry).slice(0, 400)); } catch(e) {}
    }
    self.__glProbeDump = function() { return JSON.stringify(log); };
    self.__glProbeCount = function() { return log.length; };
    const GL_PARAMS = {
        0x1F00: 'VENDOR', 0x1F01: 'RENDERER', 0x1F02: 'VERSION',
        0x9245: 'UNMASKED_VENDOR_WEBGL', 0x9246: 'UNMASKED_RENDERER_WEBGL',
        0xD33: 'MAX_TEXTURE_SIZE', 0x8869: 'MAX_VERTEX_ATTRIBS',
        0x8B4D: 'MAX_VERTEX_UNIFORM_VECTORS', 0x8B4C: 'MAX_FRAGMENT_UNIFORM_VECTORS',
        0x8872: 'MAX_VARYING_VECTORS', 0x9125: 'MAX_SAMPLES',
        0x846E: 'ALIASED_LINE_WIDTH_RANGE', 0x846D: 'ALIASED_POINT_SIZE_RANGE',
        0x84FF: 'MAX_TEXTURE_MAX_ANISOTROPY', 0x8A3A: 'SHADING_LANGUAGE_VERSION'
    };
    function pname(p) { return GL_PARAMS[p] ? GL_PARAMS[p] : '0x' + p.toString(16); }
    function short(v, n) {
        try {
            let s = typeof v === 'string' ? v : (Array.isArray(v) || ArrayBuffer.isView(v)) ? Array.from(v).join(',') : String(v);
            return s.length > (n||120) ? s.slice(0, (n||120)) + '…' : s;
        } catch(e) { return '?'; }
    }
    function hookGlProto(proto, label) {
        if (!proto) return;
        ['getParameter','getExtension','getShaderPrecisionFormat','getContextAttributes','getSupportedExtensions'].forEach(function(fn) {
            const orig = proto[fn];
            if (!orig) return;
            proto[fn] = function() {
                const r = orig.apply(this, arguments);
                try {
                    if (fn === 'getParameter') rec({t: label+'.getParameter', p: pname(arguments[0]), r: short(r, 150)});
                    else if (fn === 'getExtension') rec({t: label+'.getExtension', name: arguments[0], ok: !!r});
                    else if (fn === 'getShaderPrecisionFormat') rec({t: label+'.precision', st: arguments[0], pt: arguments[1], r: r ? (r.rangeMin+','+r.rangeMax+','+r.precision) : 'null'});
                    else if (fn === 'getContextAttributes') rec({t: label+'.contextAttrs', r: short(JSON.stringify(r))});
                    else if (fn === 'getSupportedExtensions') rec({t: label+'.supportedExts', count: r ? r.length : 0, r: short(r ? r.join(' ') : '', 400)});
                } catch(e) {}
                return r;
            };
        });
        ['shaderSource','compileShader','linkProgram','useProgram','drawArrays','drawElements','readPixels'].forEach(function(fn) {
            const orig = proto[fn];
            if (!orig) return;
            proto[fn] = function() {
                const r = orig.apply(this, arguments);
                try {
                    if (fn === 'shaderSource') rec({t: label+'.shaderSource', len: arguments[1] ? arguments[1].length : 0, src: short(arguments[1], 300)});
                    else if (fn === 'readPixels') rec({t: label+'.readPixels', w: arguments[2], h: arguments[3]});
                    else if (fn === 'drawArrays' || fn === 'drawElements') rec({t: label+'.'+fn});
                    else rec({t: label+'.'+fn});
                } catch(e) {}
                return r;
            };
        });
    }
    if (typeof WebGLRenderingContext !== 'undefined') hookGlProto(WebGLRenderingContext.prototype, 'webgl1');
    if (typeof WebGL2RenderingContext !== 'undefined') hookGlProto(WebGL2RenderingContext.prototype, 'webgl2');
    if (typeof OffscreenCanvas !== 'undefined') {
        const origOff = OffscreenCanvas.prototype.getContext;
        OffscreenCanvas.prototype.getContext = function(type) {
            const ctx = origOff.apply(this, arguments);
            rec({t: 'offscreen.getContext', type: type, ok: !!ctx});
            return ctx;
        };
    }
    try { __glprobeHookWebGPU(rec, short); } catch(e) {}
})();
"""

WORKER_WRAP = r"""// Page-side worker interception: instruments every worker at birth.
(function() {
    if (window.__glProbeWorkerHookInstalled) return;
    window.__glProbeWorkerHookInstalled = true;
    window.__glProbeWorkers = [];
    window.__glProbeWorkerLogs = {};


    // capture blob sources at construction
    const blobSources = new WeakMap();
    const OrigBlob = window.Blob;
    window.Blob = function(parts, opts) {
        const b = new OrigBlob(parts, opts);
        try {
            if (parts && parts.length && typeof parts[0] === 'string') {
                blobSources.set(b, parts.join(''));
            }
        } catch(e) {}
        return b;
    };
    window.Blob.prototype = OrigBlob.prototype;

    // map object URLs to their blob sources
    const urlSources = new Map();
    const origCreate = URL.createObjectURL;
    URL.createObjectURL = function(obj) {
        const url = origCreate.apply(this, arguments);
        try {
            if (obj instanceof OrigBlob && blobSources.has(obj)) {
                urlSources.set(url, blobSources.get(obj));
            }
        } catch(e) {}
        return url;
    };

    // wrap Worker: instrument blob-sourced workers
    const OrigWorker = window.Worker;
    const workerPrelude = window.__GLPROBE_WORKER_PRELUDE || '';
    window.Worker = function(url, opts) {
        try {
            if (typeof url === 'string' && urlSources.has(url)) {
                const src = urlSources.get(url);
                const instrumented = workerPrelude + '\n;\n' + src;
                const newBlob = new OrigBlob([instrumented], {type: 'application/javascript'});
                const newUrl = origCreate(newBlob);
                const w = new OrigWorker(newUrl, opts);
                (function(idx) {
                    w.addEventListener('message', function(e) {
                        try {
                            if (e.data && e.data.__glprobe_dump) window.__glProbeWorkerLogs['w' + idx] = e.data.__glprobe_dump;
                        } catch(err) {}
                    });
                })(window.__glProbeWorkers.length);
                window.__glProbeWorkers.push(w);
                return w;
            }
        } catch(e) {}
        const w = new OrigWorker(url, opts);
        window.__glProbeWorkers.push(w);
        return w;
    };
    window.Worker.prototype = OrigWorker.prototype;
})();
"""

combined = (
    PAGE_PROBE
    + "\nwindow.__GLPROBE_WORKER_PRELUDE = " + json.dumps(WORKER_PRELUDE) + ";\n"
    + WORKER_WRAP
)

driver = utils.get_webdriver(logging_prefs={"browser": "ALL"})
try:
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": combined})
    driver.execute_cdp_cmd("Page.enable", {})
    print(f"navigating to {target}")
    driver.get(target)
    events = []
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            for entry in driver.get_log("browser"):
                m = re.search(r"GLPROBE\|(\{.*)", entry.get("message", ""))
                if m:
                    try:
                        payload = m.group(1).replace('\\"', '"').rstrip('"')
                        events.append(json.loads(payload))
                    except (json.JSONDecodeError, ValueError):
                        pass
        except Exception:
            pass
        time.sleep(2)
    print(f"streamed {len(events)} events")
    with open(outfile, "w") as f:
        json.dump(events, f)
    print(f"written to {outfile}; final url: {driver.current_url[:70]}")
finally:
    driver.quit()
