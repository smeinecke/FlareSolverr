// Background service worker to manage Chrome proxy settings dynamically.
// Supports both authenticated and unauthenticated proxies via chrome.proxy API.

var FLARESOLVERR_PROXY_KEY = "flaresolverrProxy";
var currentAuth = null;

// WebRTC UDP leak protection. Chromium ICE traffic bypasses HTTP and SOCKS5
// proxies entirely (measured: STUN binding requests egress direct even when
// all other traffic transits the proxy), exposing the real host egress in
// srflx candidates. When a proxy is active we therefore disable non-proxied
// UDP, which is the only coherent state - chromium never routes ICE UDP
// through any proxy type. The python launcher rewrites this flag to false
// in the per-launch extension copy when protection is opted out.
var FLARESOLVERR_WEBRTC_PROTECTION = true;

/**
 * Align the WebRTC IP handling policy with the proxy state.
 * Proxied (fixed_servers): disable non-proxied UDP. Direct: restore default.
 * Fail-closed: a policy failure is reported as an overall failure so the
 * caller never proceeds silently unprotected.
 */
function applyWebRtcProtection(proxyConfig, done) {
    if (!FLARESOLVERR_WEBRTC_PROTECTION) {
        done({ success: true });
        return;
    }
    if (!chrome.privacy || !chrome.privacy.network || !chrome.privacy.network.webRTCIPHandlingPolicy) {
        done({ success: false, error: "chrome.privacy.network.webRTCIPHandlingPolicy unavailable" });
        return;
    }
    var policy = (proxyConfig && proxyConfig.mode === "fixed_servers") ? "disable_non_proxied_udp" : "default";
    chrome.privacy.network.webRTCIPHandlingPolicy.set({ value: policy }, function() {
        if (chrome.runtime.lastError) {
            done({ success: false, error: "webRTCIPHandlingPolicy: " + chrome.runtime.lastError.message });
        } else {
            done({ success: true });
        }
    });
}

/**
 * Apply proxy settings to Chrome.
 * @param {Object} proxyConfig - The proxy configuration object.
 */
function applyProxyConfig(proxyConfig, callback) {
    // Protection is pinned BEFORE the proxy is applied. With the reverse
    // order the direct->proxied transition passes through the exact leak
    // state (proxied HTTP + live UDP bypass) until the policy write lands,
    // and a policy failure would leave the new proxy active but unprotected
    // while the caller aborts - driver/session state desync. Protection-first
    // means no intermediate state ever matches the leak configuration: the
    // worst window is dead UDP without a proxy yet, which is harmless.
    applyWebRtcProtection(proxyConfig, function(protectionResult) {
        if (!protectionResult.success) {
            callback({ success: false, error: "WebRTC protection failed: " + protectionResult.error });
            return;
        }
        chrome.proxy.settings.set(
            { value: proxyConfig, scope: "regular" },
            function() {
                if (chrome.runtime.lastError) {
                    callback({ success: false, error: chrome.runtime.lastError.message });
                    return;
                }
                callback({ success: true });
            }
        );
    });
}

/**
 * Restore proxy config from storage on startup.
 */
function restoreProxyFromStorage() {
    chrome.storage.local.get([FLARESOLVERR_PROXY_KEY, "flaresolverrProxyAuth"], function(result) {
        var config = result[FLARESOLVERR_PROXY_KEY];
        currentAuth = result.flaresolverrProxyAuth || null;
        if (config) {
            applyProxyConfig(config, function() {});
        } else {
            // Default to direct (no proxy)
            applyProxyConfig({ mode: "direct" }, function() {});
        }
    });
}

// Restore on startup
restoreProxyFromStorage();

// Handle messages from content script or extension pages
chrome.runtime.onMessage.addListener(function(request, sender, sendResponse) {
    if (!request || !request.mode) {
        sendResponse({ success: false, error: "Missing mode" });
        return false;
    }

    try {
        if (request.mode === "direct") {
            applyProxyConfig({ mode: "direct" }, function(result) {
                if (result.success) {
                    currentAuth = null;
                    chrome.storage.local.remove([FLARESOLVERR_PROXY_KEY]);
                    chrome.storage.local.remove(["flaresolverrProxyAuth"]);
                }
                sendResponse(result);
            });
        } else if (request.mode === "fixed_servers") {
            var proxyConfig = {
                mode: "fixed_servers",
                rules: request.rules
            };
            var newAuth = (request.auth && request.auth.username) ? request.auth : null;
            applyProxyConfig(proxyConfig, function(result) {
                if (result.success) {
                    currentAuth = newAuth;
                    chrome.storage.local.set({ [FLARESOLVERR_PROXY_KEY]: proxyConfig });
                    if (currentAuth) {
                        chrome.storage.local.set({ flaresolverrProxyAuth: currentAuth });
                    } else {
                        chrome.storage.local.remove(["flaresolverrProxyAuth"]);
                    }
                }
                sendResponse(result);
            });
        } else {
            sendResponse({ success: false, error: "Unknown mode: " + request.mode });
        }
    } catch (err) {
        sendResponse({ success: false, error: err.message });
    }
    return true;
});

// Handle proxy authentication
chrome.webRequest.onAuthRequired.addListener(
    function(details, callbackFn) {
        // currentAuth is updated synchronously in onMessage so there is never
        // a race between ACK and the first onAuthRequired event.
        if (currentAuth && currentAuth.username) {
            callbackFn({
                authCredentials: {
                    username: currentAuth.username,
                    password: currentAuth.password || ""
                }
            });
            return;
        }
        // Fallback to storage (e.g. service worker restart).
        chrome.storage.local.get(["flaresolverrProxyAuth"], function(result) {
            var auth = result.flaresolverrProxyAuth;
            if (auth && auth.username) {
                currentAuth = auth;
                callbackFn({
                    authCredentials: {
                        username: auth.username,
                        password: auth.password || ""
                    }
                });
            } else {
                callbackFn();
            }
        });
    },
    { urls: ["<all_urls>"] },
    ["asyncBlocking"]
);
