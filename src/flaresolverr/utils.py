import functools
import glob
import hashlib
import json
import logging
import math

logger = logging.getLogger(__name__)
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from flaresolverr.backends.browser_context import BrowserContext

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

try:
    import pefile  # pyright: ignore[reportMissingImports]
except ModuleNotFoundError:
    pefile = None  # type: ignore[misc]

try:
    import resource  # pyright: ignore[reportMissingImports]
except ImportError:
    resource = None  # type: ignore[assignment]

try:
    from xvfbwrapper import Xvfb  # pyright: ignore[reportMissingImports]
except ModuleNotFoundError:
    Xvfb = None  # type: ignore[misc,assignment]

from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chrome.webdriver import WebDriver

from flaresolverr import undetected_chromedriver as uc  # type: ignore[import-untyped]
from flaresolverr.stealth_profile import (
    BROWSER_UI_HEIGHT_PX,
    DEFAULT_PROFILE,
    StealthProfile,
    resolve_stealth_profile,
)

FLARESOLVERR_VERSION: str | None = None
PLATFORM_VERSION: str | None = None
CHROME_EXE_PATH: str | None = os.environ.get("CHROME_EXE_PATH") or None
CHROME_MAJOR_VERSION: str | None = None
CHROME_FULL_VERSION: str | None = None
USER_AGENT: str | None = None
XVFB_DISPLAY = None
PATCHED_DRIVER_PATH: str | None = None
_STEALTH_SCRIPT: str | None = None
_STEALTH_FALLBACK_SCRIPT: str | None = None
_CUSTOM_CHROMIUM: bool | None = None

STEALTH_MODE_OFF = "off"
STEALTH_MODE_STANDARD = "standard"
STEALTH_MODE_CSP_SAFE = "csp-safe"
VALID_STEALTH_MODES = {STEALTH_MODE_OFF, STEALTH_MODE_STANDARD, STEALTH_MODE_CSP_SAFE}

_TEXT_CONTENT_PREFIXES = (
    "text/",
    "application/json",
    "application/javascript",
    "application/xml",
    "application/xhtml+xml",
    "application/ld+json",
)


def is_binary_content_type(content_type: str | None) -> bool:
    """Return True if the content-type indicates binary data."""
    if not content_type:
        return True
    ct = content_type.lower()
    return not ct.startswith(_TEXT_CONTENT_PREFIXES)


def _load_stealth_script(fallback: bool = False) -> str:
    global _STEALTH_SCRIPT, _STEALTH_FALLBACK_SCRIPT
    if fallback:
        if _STEALTH_FALLBACK_SCRIPT is None:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stealth_fallback.js")
            with open(path) as f:
                _STEALTH_FALLBACK_SCRIPT = f.read()
        return _STEALTH_FALLBACK_SCRIPT
    if _STEALTH_SCRIPT is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stealth.js")
        with open(path) as f:
            _STEALTH_SCRIPT = f.read()
    return _STEALTH_SCRIPT


def _binary_directories(path: str | None) -> list[str]:
    """Return the direct and resolved directories for a binary path."""
    if not path:
        return []
    directories = []
    for binary_path in (os.path.abspath(path), os.path.realpath(path)):
        directory = os.path.dirname(binary_path)
        if directory not in directories:
            directories.append(directory)
    return directories


def _is_custom_chromium() -> bool:
    global _CUSTOM_CHROMIUM

    env_override = os.environ.get("FLARESOLVERR_CUSTOM_CHROMIUM", "").lower()
    if env_override in ("1", "true"):
        return True
    if env_override in ("0", "false"):
        return False

    if _CUSTOM_CHROMIUM is not None:
        return _CUSTOM_CHROMIUM

    machine = platform.machine().lower()
    if machine not in ("x86_64", "amd64", "aarch64", "arm64"):
        _CUSTOM_CHROMIUM = False
        return False

    # The chromium-patches Dockerfile writes this sentinel to /opt/chromium/
    # and the main Dockerfile copies it alongside the binary to /usr/bin/.
    # Checking for it avoids spawning a Chrome subprocess and is reliable.
    # Accept a sentinel next to the browser binary actually being launched.
    chrome_dirs = _binary_directories(get_chrome_exe_path())
    _CUSTOM_CHROMIUM = any(os.path.exists(os.path.join(chrome_dir, ".stealth-patched")) for chrome_dir in chrome_dirs)
    return bool(_CUSTOM_CHROMIUM)


_CUSTOM_CHROMIUM_MANIFEST: dict[str, Any] | None = None


def _get_custom_chromium_manifest() -> dict[str, Any]:
    """Read the .stealth-manifest.json shipped next to the custom binary.

    The self-hosted build writes this file recording the Chromium revision,
    patch IDs, GN args and binary hashes. Returns {} when absent (older builds
    or non-custom binaries). Result is cached.
    """
    global _CUSTOM_CHROMIUM_MANIFEST
    if _CUSTOM_CHROMIUM_MANIFEST is not None:
        return _CUSTOM_CHROMIUM_MANIFEST
    _CUSTOM_CHROMIUM_MANIFEST = {}
    # Prefer the manifest adjacent to the binary actually being launched;
    # a stale /opt/chromium copy must not gate flags for a different binary.
    candidates = [os.path.join(chrome_dir, ".stealth-manifest.json") for chrome_dir in _binary_directories(get_chrome_exe_path())]
    for path in candidates:
        try:
            with open(path) as f:
                manifest = json.load(f)
            if isinstance(manifest, dict):
                _CUSTOM_CHROMIUM_MANIFEST = manifest
                break
        except (OSError, json.JSONDecodeError):
            continue
    return _CUSTOM_CHROMIUM_MANIFEST


def _custom_chromium_has_patch(patch_id: str) -> bool:
    """True when the custom binary's build manifest lists the given patch."""
    if not _is_custom_chromium():
        return False
    patches = _get_custom_chromium_manifest().get("patches")
    return isinstance(patches, list) and patch_id in patches


def configure_core_dump_limit() -> None:
    """Disable core dumps for this process and all children it spawns.

    Chromium crashes can write multi-GB core files that exhaust container
    volumes (upstream issue #825). The soft RLIMIT_CORE limit is dropped to
    zero while the hard limit is preserved; the setting is inherited by every
    child process including the browser. No-op on non-POSIX platforms. Set
    ENABLE_CORE_DUMPS=true to keep the inherited limit for debugging.
    """
    if os.environ.get("ENABLE_CORE_DUMPS", "false").lower() in ("1", "true"):
        logger.info("Core dumps enabled via ENABLE_CORE_DUMPS; inherited RLIMIT_CORE kept.")
        return
    if resource is None:
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
        if soft == 0:
            return
        resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
        logger.info(f"Core dumps disabled (RLIMIT_CORE soft limit set to 0, hard limit {hard}).")
    except (OSError, ValueError) as e:
        logger.warning(f"Could not disable core dumps: {e}")


def get_config_log_html() -> bool:
    return os.environ.get("LOG_HTML", "false").lower() == "true"


def get_config_headless() -> bool:
    return os.environ.get("HEADLESS", "true").lower() == "true"


def get_config_hide_window() -> bool:
    """HIDE_WINDOW (Windows only): hide the browser window when running
    head-full (HEADLESS=false). The window is hidden via SW_HIDE at process
    creation, which is independent of the --headless switch: the browser is
    still a normal fully-rendered Chrome, so challenge solving is unaffected -
    interaction goes through the automation interface, not the OS input queue.
    Defaults to true because FlareSolverr typically runs as a background
    service where a popping-up window is pure disruption."""
    return os.environ.get("HIDE_WINDOW", "true").lower() == "true"


def get_config_disable_media() -> bool:
    return os.environ.get("DISABLE_MEDIA", "false").lower() == "true"


def get_config_browser_wait_timeout() -> int:
    return int(os.environ.get("BROWSER_WAIT_TIMEOUT", "1"))


def get_config_challenge_probe_grace() -> float:
    """Seconds before the Cloudflare resolver starts probing/clicking.

    The probe forces layout and walks the challenge DOM, which measurably
    stalls Turnstile auto-verification. Auto-verifying challenges pass in
    ~4s undisturbed, so probing starts only after this grace window.
    """
    return float(os.environ.get("CHALLENGE_PROBE_GRACE", "12"))


def get_config_stealth_omit_flags() -> set[str]:
    """Parse STEALTH_OMIT_FLAGS: comma-separated --stealth-* switch names to omit.

    Runtime ablation hook for the switch-gated native patches (e.g.
    "stealth-viewport-size,stealth-no-media-devices"). Names are compared
    without leading dashes.
    """
    raw = os.environ.get("STEALTH_OMIT_FLAGS", "")
    return {token.strip().lstrip("-") for token in raw.split(",") if token.strip()}


def get_config_js_injection_enabled() -> bool:
    """Master switch for JavaScript injection features (issue #38).

    Disabled by default for security. Must be explicitly enabled via the
    JS_INJECTION_ENABLED environment variable.
    """
    return os.environ.get("JS_INJECTION_ENABLED", "false").lower() == "true"


def get_config_disable_quic() -> bool:
    return os.environ.get("DISABLE_QUIC", "true").lower() == "true"


def get_config_webrtc_udp_protection() -> bool:
    """WebRTC UDP leak protection for proxied sessions (issue #198).

    On by default: chromium ICE traffic bypasses HTTP and SOCKS5 proxies
    entirely, so a proxied browser otherwise exposes the real host egress in
    srflx candidates while HTTP transits the proxy. Protection disables
    non-proxied UDP via chrome.privacy once a proxy is active - WebRTC
    connectivity is lost (zero candidates), matching real browsers behind
    UDP-less proxies. Set STEALTH_WEBRTC_UDP_PROTECTION=0 to opt out and
    accept the leak.
    """
    return os.environ.get("STEALTH_WEBRTC_UDP_PROTECTION", "true").lower() not in ("0", "false", "no")


def get_config_minimal_fingerprint() -> bool:
    return os.environ.get("MINIMAL_FINGERPRINT", "true").lower() == "true"


def get_config_session_max_runtime() -> timedelta | None:
    raw = os.environ.get("SESSION_MAX_RUNTIME", "").strip()
    if raw == "":
        return None
    try:
        return timedelta(minutes=int(raw))
    except ValueError:
        return None


def get_config_session_idle_timeout() -> timedelta:
    raw = os.environ.get("SESSION_IDLE_TIMEOUT", "15").strip()
    if raw == "":
        return timedelta(minutes=15)
    try:
        return timedelta(minutes=int(raw))
    except ValueError:
        return timedelta(minutes=15)


def get_config_session_max_count() -> int | None:
    raw = os.environ.get("SESSION_MAX_COUNT", "").strip()
    if raw == "":
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def get_config_max_parallel_requests() -> int | None:
    raw = os.environ.get("MAX_PARALLEL_REQUESTS", "").strip()
    if raw == "":
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def get_config_session_auto_park() -> bool:
    """Navigate persistent sessions to about:blank after each request so the
    solved page stops consuming CPU/memory while idle."""
    return os.environ.get("SESSION_AUTO_PARK", "false").lower() == "true"


def get_config_chrome_disable_optimizations() -> bool:
    return os.environ.get("CHROME_DISABLE_OPTIMIZATIONS", "false").lower() == "true"


def get_config_chrome_enable_zygote() -> bool:
    """CHROME_ENABLE_ZYGOTE=true drops --no-zygote so Chrome keeps its zygote
    process. Renderers then fork from the zygote and share memory pages
    copy-on-write with the browser process instead of being spawned fresh,
    which matters in memory-constrained containers running many sessions."""
    return os.environ.get("CHROME_ENABLE_ZYGOTE", "false").lower() == "true"


def get_config_chrome_extra_flags() -> list[str]:
    raw = os.environ.get("CHROME_EXTRA_FLAGS", "").strip()
    if not raw:
        return []
    return [flag.strip() for flag in raw.split(",") if flag.strip()]


def get_config_agent_check_port() -> int | None:
    raw = os.environ.get("AGENT_CHECK_PORT", "").strip()
    if raw == "":
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def get_config_agent_check_host() -> str:
    return os.environ.get("AGENT_CHECK_HOST", "127.0.0.1").strip() or "127.0.0.1"


def normalize_stealth_mode(value: str | bool | None) -> str:
    """Normalize boolean/legacy values to a stealth mode enum value."""
    if value is None:
        return STEALTH_MODE_OFF
    if isinstance(value, bool):
        return STEALTH_MODE_STANDARD if value else STEALTH_MODE_OFF
    raw = str(value).strip().lower()
    if raw in {"true", "1", "yes", "on"}:
        return STEALTH_MODE_STANDARD
    if raw in {"false", "0", "no", "off"}:
        return STEALTH_MODE_OFF
    if raw in VALID_STEALTH_MODES:
        return raw
    raise ValueError(f"Invalid stealth mode: {value!r}. Valid values: {sorted(VALID_STEALTH_MODES)}")


def get_config_stealth_mode() -> str:
    return normalize_stealth_mode(os.environ.get("STEALTH_MODE", STEALTH_MODE_OFF))


def get_config_accept_language() -> str:
    return os.environ.get("ACCEPT_LANGUAGE", "en-US,en")


def _apply_stealth_patches(driver: WebDriver, stealth_mode: str) -> None:
    # standard mode: enable WebGL spoofing - the worker wrapper also patches workers
    # so main/worker WebGL values stay consistent.
    # csp-safe mode: disable WebGL spoofing - blob: worker injection is skipped
    # (BLOB_BYPASS=true), so the worker would see real renderer values and a
    # main-thread spoof would create a detectable inconsistency.
    patch_webgl = stealth_mode == STEALTH_MODE_STANDARD
    patch_blob_bypass = stealth_mode == STEALTH_MODE_CSP_SAFE
    prelude = (
        f"window.__FS_STEALTH_PATCH_WEBGL = {'true' if patch_webgl else 'false'};\n"
        f"window.__FS_STEALTH_BLOB_BYPASS = {'true' if patch_blob_bypass else 'false'};\n"
    )
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": prelude + _load_stealth_script(fallback=True)})


def apply_user_agent_override(driver: WebDriver | BrowserContext, user_agent: str, accept_language: str | None = None) -> None:
    """Apply a custom user agent string at the CDP level with full metadata.

    Uses Emulation.setUserAgentOverride with userAgentMetadata to ensure
    navigator.userAgentData is consistent with navigator.userAgent.

    For custom Chromium builds *without* the native-ua patch we intentionally
    do not set userAgentMetadata: the --user-agent command-line switch already
    gives all contexts (main, workers, shared workers) a coherent UA, and CDP
    metadata would be suppressed by it anyway. With the native-ua patch
    (--stealth-native-ua instead of --user-agent) we DO set metadata, since
    nothing else overrides it and userAgentData must match the requested UA.

    Known limitation: SharedWorkers do not receive the CDP override on any
    path, so a session-level UA override is not fully coherent there.
    """
    accept_lang = accept_language if accept_language is not None else get_config_accept_language()
    params: dict[str, Any] = {
        "userAgent": user_agent,
        "acceptLanguage": accept_lang,
    }

    if not _is_custom_chromium() or _custom_chromium_has_patch("native-ua"):
        # Parse UA to extract platform and Chrome version
        # e.g., "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
        platform_match = re.search(r"\(([^)]+)\)", user_agent)
        platform_str = platform_match.group(1) if platform_match else "Windows NT 10.0; Win64; x64"

        # Determine platform and architecture from UA
        if "Linux" in platform_str:
            platform = "Linux"
            platform_version = ""
            architecture = "x64" if "x86_64" in platform_str or "x64" in platform_str else "x86"
        elif "Mac" in platform_str or "Darwin" in platform_str:
            platform = "macOS"
            platform_version = "14.0.0"  # Generic macOS version
            architecture = "arm" if "arm" in user_agent.lower() else "x64"
        elif "Win" in platform_str:
            platform = "Windows"
            platform_version = "10.0.0"
            architecture = "x64" if "Win64" in platform_str or "x64" in platform_str else "x86"
        else:
            platform = "Windows"
            platform_version = "10.0.0"
            architecture = "x64"

        # Extract Chrome version
        chrome_match = re.search(r"Chrome/(\d+)\.", user_agent)
        chrome_major = chrome_match.group(1) if chrome_match else "130"
        chrome_full = get_chrome_full_version()
        if not chrome_full:
            chrome_full = f"{chrome_major}.0.0.0"

        # Build brands array (Chrome's GREASEd brand format)
        brands = [
            {"brand": "Chromium", "version": chrome_major},
            {"brand": "Google Chrome", "version": chrome_major},
            {"brand": "Not.A/Brand", "version": "24"},
        ]

        params["userAgentMetadata"] = {
            "platform": platform,
            "platformVersion": platform_version,
            "architecture": architecture,
            "model": "",
            "mobile": False,
            "brands": brands,
            "fullVersionList": [
                {"brand": "Chromium", "version": chrome_full},
                {"brand": "Google Chrome", "version": chrome_full},
                {"brand": "Not.A/Brand", "version": "24.0.0.0"},
            ],
        }

    driver.execute_cdp_cmd("Emulation.setUserAgentOverride", params)


def sanitize_user_agent(user_agent: str) -> str:
    """Normalize default headless UA tokens to regular Chrome tokens."""
    return user_agent.replace("HeadlessChrome/", "Chrome/")


def get_flaresolverr_version() -> str:
    global FLARESOLVERR_VERSION
    if FLARESOLVERR_VERSION is not None:
        return FLARESOLVERR_VERSION

    # Prefer installed package metadata (works in Docker and after pip install).
    try:
        FLARESOLVERR_VERSION = version("flaresolverr")
        return FLARESOLVERR_VERSION
    except (PackageNotFoundError, ValueError) as e:
        logger.debug("Could not read installed version: %s", e)

    # Fall back to pyproject.toml for in-tree development runs.
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, os.pardir, "pyproject.toml"),  # src/pyproject.toml
        os.path.join(here, os.pardir, os.pardir, "pyproject.toml"),  # repo root
    ]
    for pyproject_path in candidates:
        if os.path.isfile(pyproject_path):
            with open(pyproject_path, "rb") as f:
                data = tomllib.load(f)
                FLARESOLVERR_VERSION = data["project"]["version"]
                assert FLARESOLVERR_VERSION is not None
                return FLARESOLVERR_VERSION

    raise RuntimeError("Could not determine FlareSolverr version")


def get_current_platform() -> str:
    global PLATFORM_VERSION
    if PLATFORM_VERSION is not None:
        return PLATFORM_VERSION
    PLATFORM_VERSION = os.name
    return PLATFORM_VERSION


def _get_proxy_extension_dir() -> str:
    """Return the path to the static proxy-manager Chrome extension."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy_extension")


def _compute_extension_id(extension_path: str) -> str:
    """Compute the Chrome extension ID for an unpacked extension.

    Chrome derives the extension ID from the SHA-256 of the absolute path.
    The first 16 bytes of the digest are encoded with alphabet a-p.
    """
    normalized = extension_path.replace("\\", "/").encode("utf-8")
    digest = hashlib.sha256(normalized).digest()[:16]
    alphabet = "abcdefghijklmnop"
    return "".join(alphabet[b >> 4] + alphabet[b & 0x0F] for b in digest)


def _build_stealth_extension_dir() -> tuple[str, str]:
    """Create a temporary copy of the proxy extension.

    Returns (temp_extension_dir, extension_id) so the caller can
    navigate to the extension's proxy.html page directly.
    """
    static_dir = _get_proxy_extension_dir()
    temp_dir = tempfile.mkdtemp(prefix="fspe-")

    for fname in os.listdir(static_dir):
        src = os.path.join(static_dir, fname)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(temp_dir, fname)
        shutil.copy2(src, dst)

    if not get_config_webrtc_udp_protection():
        bg_path = os.path.join(temp_dir, "background.js")
        with open(bg_path, encoding="utf-8") as f:
            bg = f.read()
        flag_on = "var FLARESOLVERR_WEBRTC_PROTECTION = true;"
        if flag_on not in bg:
            raise RuntimeError("protection flag line missing in proxy extension background.js - extension source changed?")
        with open(bg_path, "w", encoding="utf-8") as f:
            f.write(bg.replace(flag_on, "var FLARESOLVERR_WEBRTC_PROTECTION = false;"))

    ext_id = _compute_extension_id(temp_dir)
    return temp_dir, ext_id


def _limit_cpu_affinity(cores: int = 16) -> None:
    """Restrict the Chrome process to the profile's CPU core count.

    navigator.hardwareConcurrency reflects the number of online CPUs visible
    to the renderer process. By setting the child process affinity to the
    first `cores` logical CPUs of the already-allowed set we keep the
    reported value at the coherent profile value on servers with many cores
    (32, 64, ...) without patching the browser binary. This is a
    process-level, native configuration that propagates to Web Workers and
    SharedWorkers because they inherit the renderer's affinity mask. Hosts
    or containers with fewer CPUs than the profile keep their real lower
    count - the profile cannot add cores the machine does not have.
    """
    try:
        allowed = sorted(os.sched_getaffinity(0))
        if len(allowed) > cores:
            os.sched_setaffinity(0, set(allowed[:cores]))
    except (OSError, AttributeError):
        pass


def _input_stack_switches() -> list[str]:
    """Input-stack switch selection (Patches 15/16/22).

    Extracted from the launch-args builder both for readability and to keep
    that function under the xenon complexity budget.

    Patch 15 is default-on: it reshapes CDP input-event timestamps toward
    OS-level input shapes. Stock CDP input arrives with machine-precision
    aging that behavioral collectors classify from a handful of events.
    STEALTH_INPUT_TIMING=0 ablates (mirrors the reference binary's levers);
    STEALTH_OMIT_FLAGS is the secondary kill switch. Manifest-gated so older
    binaries deploy safely.

    Patch 16 is default-on for the same reasons: input construction fidelity
    fixes (mouse pressure NaN, DOM code synthesis, renderer kFromDebugger
    strip). These reproduce shapes real hardware always produces - stock
    CDP's exact-zero pressure and empty key codes are shapes real hardware
    never produces. STEALTH_INPUT_FIDELITY=0 ablates.

    Patch 22 is opt-in experimental (issue #195 Layer 3): fabricated
    coalesced-event batches are injected into pages and therefore the
    riskiest input surface - a construction bug breaks application behavior
    in ways readback noise never could. Stock CDP input yields
    getCoalescedEvents().length == 1 on every move while real hardware at
    125-1000Hz polling always coalesces several per frame, so the singleton
    batch is a hard automation signal; the reference binary fabricates
    batches natively. STEALTH_INPUT_COALESCING=1 enables; unset/off leaves
    the stock singleton shape. Requires the master profile seed (batch
    derivation is seed-keyed); without one the renderer keeps fabrication
    off on its own.
    """
    switches = []
    timing_env = os.environ.get("STEALTH_INPUT_TIMING", "").strip().lower()
    if timing_env not in ("0", "false", "off") and _custom_chromium_has_patch("input-timing"):
        switches.append("--stealth-input-timing")
    fidelity_env = os.environ.get("STEALTH_INPUT_FIDELITY", "").strip().lower()
    if fidelity_env not in ("0", "false", "off") and _custom_chromium_has_patch("input-fidelity"):
        switches.append("--stealth-input-fidelity")
    coalescing_env = os.environ.get("STEALTH_INPUT_COALESCING", "").strip().lower()
    if coalescing_env in ("1", "true", "on") and _custom_chromium_has_patch("input-coalescing"):
        switches.append("--stealth-input-coalescing")
    return switches


def _custom_chromium_launch_args(
    effective_stealth_mode: str,
    profile: StealthProfile | None = None,
    seed: int | None = None,
) -> list[str]:
    """Launch args for the stealth-patched Chromium build.

    Shared between the UC ChromeOptions path and backends that take raw
    args (SeleniumBase's ``chromium_arg``). Returns [] for stock Chromium.
    """
    if not _is_custom_chromium():
        return []

    omit_flags = get_config_stealth_omit_flags()

    # --stealth-native-ua is only useful when the binary carries Patch 6b
    # (advertised via the build manifest) and stealth is active. When it is
    # NOT active, fall back to the legacy --user-agent switch so headless mode
    # never exposes a HeadlessChrome UA.
    native_ua_active = effective_stealth_mode != STEALTH_MODE_OFF and "stealth-native-ua" not in omit_flags and _custom_chromium_has_patch("native-ua")

    args: list[str] = []
    if not native_ua_active:
        # Legacy fallback for binaries without Patch 6b: --user-agent sets a
        # normalized UA for *all* browsing contexts (main, workers, shared
        # workers) so UA stays coherent — at the cost of suppressing
        # high-entropy UA client hints (GetUserAgentMetadata early-return).
        full_version = get_chrome_full_version()
        if not full_version:
            full_version = f"{get_chrome_major_version()}.0.0.0"
        machine = platform.machine()
        user_agent = f"Mozilla/5.0 (X11; Linux {machine}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{full_version} Safari/537.36"
        args.append(f"--user-agent={user_agent}")
    # Native accept-language for HTTP headers; navigator.languages is still
    # handled by --stealth-navigator-languages at the binary level.
    args.append(f"--accept-lang={get_config_accept_language()}")
    # The --lang switch sets the ICU default locale in renderer processes
    # (Patch 10 in apply.py), keeping Intl.* defaults aligned with
    # navigator.language across all execution contexts.
    args.append(f"--lang={get_config_accept_language().split(',')[0]}")

    if effective_stealth_mode != STEALTH_MODE_OFF:
        # C++ flags; no JavaScript replacement needed.
        # --enable-trusted-synthetic-events was removed: synthetic events must
        # not be reported as trusted globally.
        # The WebGL vendor/renderer spoof (Patch 3) has been removed as an
        # ablation; the natural ANGLE/GPU identity is exposed instead.
        # The value of this switch is the underlying navigator.languages state
        # consumed by all execution contexts. The C++ patch in apply.py parses
        # the comma-separated list so Window/Worker/SharedWorker stay coherent.
        stealth_switches = [
            f"--stealth-navigator-languages={get_config_accept_language()}",
            "--stealth-viewport-size",
            "--stealth-no-media-devices",
        ]
        if native_ua_active:
            stealth_switches.append("--stealth-native-ua")
        stealth_switches.extend(_input_stack_switches())
        # Patch 17 is opt-in experimental like the input patches. The value
        # is parameterized: a positive integer is passed through as MiB,
        # "1"/"true" passes the bare switch so the binary applies its
        # seed-derived in-range default.
        quota_env = os.environ.get("STEALTH_STORAGE_QUOTA", "").strip()
        if quota_env and _custom_chromium_has_patch("storage-quota"):
            if quota_env.lower() in ("1", "true"):
                stealth_switches.append("--stealth-storage-quota")
            elif quota_env.isdigit() and int(quota_env) > 0:
                stealth_switches.append(f"--stealth-storage-quota={int(quota_env)}")
        # The master profile seed (issue #196). Binaries without a consuming
        # patch ignore it harmlessly; renderer forwarding only exists once
        # the binary carries the forwarding entry, so the switch is inert on
        # older builds either way. Passed whenever a seed was resolved so
        # seed-derived native surfaces (Patch 17 quota default, later noise
        # patches) stay reproducible from the logged seed.
        if seed is not None:
            stealth_switches.append(f"--stealth-profile-seed={seed}")
        # Patch 18: screen.availWidth/availHeight work-area override. This is
        # the one geometry surface with no config channel (the CDP metrics
        # override has no avail parameters). Manifest-gated so the runtime
        # deploys safely before the rebuilt binary exists. deviceMemory is
        # carried in the same patch: Chromium exposes the host's real memory
        # (power-of-two quantized, not capped at 8), contradicting low-core
        # laptop profiles on big hosts, so the coherent profile RAM class is
        # passed verbatim.
        if profile is not None and _custom_chromium_has_patch("screen-avail"):
            stealth_switches.append(f"--stealth-screen-avail-size={profile.avail_width},{profile.avail_height}")
            stealth_switches.append(f"--stealth-device-memory={profile.ram_gb}")
        # Patch 20: physical screen dimensions and work-area origin. Only
        # native overrides cover every target uniformly - the per-target CDP
        # override leaves popups exposing the fictional headless 800x600
        # screen against the process-global avail values (issue #200 audit).
        if profile is not None and _custom_chromium_has_patch("screen-geometry"):
            stealth_switches.append(f"--stealth-screen-size={profile.width},{profile.height}")
            stealth_switches.append(f"--stealth-screen-avail-pos={profile.avail_left},{profile.avail_top}")
        # Patch 19 is opt-in experimental like the input patches: per-host
        # deterministic DNS timing synthesis for entries whose connection
        # carried no DNS phase (the proxied shape).
        if os.environ.get("STEALTH_NET_TIMING", "").lower() in ("1", "true") and _custom_chromium_has_patch("net-timing"):
            stealth_switches.append("--stealth-net-timing")
        # Patch 21 is default-on with the content-aware v2 construction
        # (issue #204): deterministic seeded noise on canvas, measureText,
        # geometry, offline-audio and WebGL readbacks. Invariant content
        # (solid fills, digital silence, integer geometry) round-trips
        # bit-exactly, so readback-analysis detectors cannot fire -
        # validated zero-finding against bot-web-challenge with noise
        # enabled. STEALTH_NOISE=0 ablates; STEALTH_OMIT_FLAGS works as a
        # secondary kill switch. Manifest-gated so older binaries deploy
        # safely; without a seed the native side keeps noise off on its own.
        noise_env = os.environ.get("STEALTH_NOISE", "").strip().lower()
        # Default-on keys on the v2 construction marker, not the base patch:
        # Readback-analysis exactness probes (solid fills, constant DC,
        # width-determined sibling offsets) catch every noise generation so
        # far - including v2 content-aware noise - because exact-rendering
        # content must not deviate on a stock browser. Noise is therefore
        # opt-in only, for threat models that do not face this detector class.
        # Development frozen 2026-12-08 - no generation-3 redesign is pursued;
        # the surface is retained unchanged for compatibility.
        noise_supported = _custom_chromium_has_patch("fingerprint-noise")
        noise_on = noise_env in ("1", "true", "on")
        if noise_on and noise_supported:
            stealth_switches.append("--stealth-noise")
        for switch in stealth_switches:
            name = switch.lstrip("-").split("=", 1)[0]
            if name not in omit_flags:
                args.append(switch)
            else:
                logger.debug("STEALTH_OMIT_FLAGS: omitting %s", switch)
        logger.debug("Applied custom Chromium stealth flags.")

    return args


def _build_chrome_options(
    effective_stealth_mode: str,
    load_extension: bool = False,
    profile: StealthProfile | None = None,
    seed: int | None = None,
) -> ChromeOptions:
    """Build and configure ChromeOptions based on settings.

    `load_extension` controls whether the DisableLoadExtensionCommandLineSwitch
    feature is disabled (required for --load-extension to work on newer Chrome).
    """
    if profile is None:
        profile = DEFAULT_PROFILE
    options = ChromeOptions()
    options.set_capability("unhandledPromptBehavior", "accept")
    options.add_argument("--no-sandbox")
    # The window is sized to the profile's work area, not the full screen:
    # a maximized real browser never overlaps the desktop panel, so
    # inner/outer height must not exceed screen.availHeight.
    options.add_argument(f"--window-size={profile.avail_width},{profile.avail_height}")
    options.add_argument("--disable-search-engine-choice-screen")
    options.add_argument("--disable-setuid-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    if not get_config_chrome_enable_zygote():
        options.add_argument("--no-zygote")
    options.add_argument("--disk-cache-size=1")
    options.add_argument("--media-cache-size=1")
    custom = _is_custom_chromium()

    # Chrome treats repeated --disable-features switches as replace-not-merge:
    # only the last occurrence takes effect. Collect every intended feature in
    # one list and emit a single switch at the end.
    disabled_features: list[str] = []

    if not get_config_chrome_disable_optimizations():
        options.add_argument("--renderer-process-limit=1")
        options.add_argument("--disable-breakpad")
        options.add_argument("--disable-background-networking")
        options.add_argument("--enable-features=NetworkServiceInProcess")
        options.add_argument("--disable-component-update")
        options.add_argument("--metrics-recording-only")
        options.add_argument("--no-pings")
        disabled_features += [
            "MediaRouter",
            "GlobalMediaControls",
            "AutofillServerCommunication",
            "OptimizationHints",
            "Translate",
        ]

    for extra_flag in get_config_chrome_extra_flags():
        options.add_argument(extra_flag)

    minimal_fingerprint = get_config_minimal_fingerprint()

    if get_config_disable_quic():
        options.add_argument("--disable-quic")
        options.add_argument("--disable-http3")

    if not minimal_fingerprint:
        disabled_features += ["StrictOriginIsolation", "IsolateOrigins"]
        options.add_argument("--disable-site-isolation-trials")

    if os.environ.get("DISABLE_WEB_SECURITY", "false").lower() == "true":
        options.add_argument("--disable-web-security")
        disabled_features.append("BlockInsecurePrivateNetworkRequests")

    if platform.machine().startswith(("arm", "aarch")):
        options.add_argument("--disable-gpu-sandbox")

    # In --headless=new / ozone-platform=headless there is no display GPU, so
    # without an explicit opt-in chromium exposes no WebGL at all (upstream
    # gated software WebGL behind this flag for its attack surface). A desktop
    # browser identity with zero WebGL is a hard automation signal - real
    # desktop Chrome always has some backend, and users with blocklisted or
    # broken GPU drivers genuinely render through the same SwiftShader
    # fallback, so its renderer string is a weak tell where absence is a hard
    # one (issue #230). Only the enable flag is passed: --use-angle=swiftshader
    # would force software rendering even where a real GPU exists, and the
    # stale --use-gl=swiftshader is omitted as before. STEALTH_SOFTWARE_WEBGL=0
    # opts out for security-first deployments that accept the WebGL-absent
    # signal; unknown on chromium builds old enough to predate the gate, where
    # it is ignored harmlessly.
    if os.environ.get("STEALTH_SOFTWARE_WEBGL", "1").strip().lower() not in (
        "0",
        "false",
        "off",
    ):
        options.add_argument("--enable-unsafe-swiftshader")
        # Same coherence class for WebGPU: navigator.gpu exists everywhere but
        # requestAdapter() resolves null without a backend, and a desktop
        # browser with WebGL but no WebGPU adapter contradicts itself - the
        # SwiftShader Vulkan path already serving WebGL can serve both.
        options.add_argument("--enable-unsafe-webgpu")

    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--ignore-ssl-errors")
    disabled_features.append("LocalNetworkAccessChecks")

    # Disable on-device AI model downloads and related AI features.
    disabled_features += [
        "OptimizationGuideOnDeviceModel",
        "GlicActor",
        "GlicActorUi",
        "PromptAPIForGeminiNano",
        "PromptAPIX",
        "PromptAPINoTranslation",
        "SummarizationAPIForGeminiNano",
        "WriterAPIForGeminiNano",
        "TranslationAPI",
        "LanguageDetectionAPI",
        "AIPromptAPI",
        "AIRewriteAPI",
        "AIWritingAssistant",
        "AIGenerativeSuggestions",
        "AIGeneratedFlags",
        "AICompositionFeature",
        "HistoryAI",
        "TabOrganizer",
        "SmartSuggestion",
    ]

    if load_extension:
        # DisableLoadExtensionCommandLineSwitch is enabled by default on newer
        # Chrome; disabling it keeps --load-extension working.
        disabled_features.append("DisableLoadExtensionCommandLineSwitch")

    # Disable the AutomationControlled blink feature so navigator.webdriver is
    # absent (undefined) rather than true. Needed for stock Chromium and for
    # custom binaries built with the webdriver-idl ablation variant — the
    # default webdriver-false build keeps the property present, so the flag
    # must NOT be passed there.
    if (custom or not minimal_fingerprint) and not _custom_chromium_has_patch("webdriver-false"):
        options.add_argument("--disable-blink-features=AutomationControlled")

    for arg in _custom_chromium_launch_args(effective_stealth_mode, profile=profile, seed=seed):
        options.add_argument(arg)

    if disabled_features:
        options.add_argument("--disable-features=" + ",".join(disabled_features))

    return options


def _redact_url_credentials(url: str) -> str:
    """Replace URL userinfo (scheme://user:pass@host) with a redacted marker."""
    return re.sub(r"(://)[^/@]+@", r"\1***:***@", url)


def _check_proxy_reachable(proxy_url: str) -> None:
    """Raise RuntimeError if the proxy host:port is not reachable.

    Chrome silently falls back to direct when a proxy is unreachable - its
    internal background requests (telemetry, safe browsing) fail first,
    poisoning the bad-proxy cache, so the user's actual requests use DIRECT
    without any visible error.  Checking upfront gives a fast, clear failure
    instead of a silent privacy bypass.
    """
    parsed = urllib.parse.urlparse(proxy_url)
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        raise RuntimeError(f"Invalid proxy URL (cannot parse host/port): {_redact_url_credentials(proxy_url)!r}")
    try:
        with socket.create_connection((host, port), timeout=5):
            pass
    except OSError as e:
        raise RuntimeError(f"Proxy {host}:{port} is not reachable: {e}") from e


def _is_proxy_empty(proxy: dict[str, Any] | None) -> bool:
    """Return True if the proxy dict represents an explicit clear/empty proxy."""
    if proxy is None:
        return False
    url = proxy.get("url", "")
    return url == ""


def _is_proxy_valid(proxy: dict[str, Any] | None) -> bool:
    """Return True if the proxy dict contains a valid proxy URL."""
    if proxy is None:
        return False
    url = proxy.get("url", "")
    return bool(url) and "://" in url


def apply_proxy_to_session(driver: WebDriver, proxy: dict[str, Any] | None) -> None:
    """Dynamically update proxy on a running Chrome session via the proxy-manager extension.

    Navigates to the extension's proxy.html page and calls chrome.runtime.sendMessage
    directly to the background service worker, which updates chrome.proxy.settings.set.
    Waits for an acknowledgement from the extension and raises on failure/timeout.
    """
    if proxy is None:
        return

    # Determine whether this is a clear or set operation
    if _is_proxy_empty(proxy):
        payload = {"mode": "direct"}
        logger.debug("Clearing proxy on session via extension")
    elif not _is_proxy_valid(proxy):
        safe_proxy = {k: ("***" if k == "password" else _redact_url_credentials(v) if k == "url" and isinstance(v, str) else v) for k, v in proxy.items()}
        raise RuntimeError(f"Invalid proxy config (schema required, e.g. http:// or socks5://): {safe_proxy!r}")
    else:
        proxy_url = proxy["url"]
        _check_proxy_reachable(proxy_url)
        parsed = urllib.parse.urlparse(proxy_url)
        scheme = parsed.scheme
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            raise RuntimeError(f"Invalid proxy URL (cannot parse host/port): {_redact_url_credentials(proxy_url)!r}")
        payload = {
            "mode": "fixed_servers",
            "rules": {
                "singleProxy": {
                    "scheme": scheme,
                    "host": host,
                    "port": port,
                },
                "bypassList": ["localhost"],
            },
        }
        username = proxy.get("username")
        password = proxy.get("password")
        # Credentials embedded in the URL (scheme://user:pass@host:port) apply
        # when no explicit username/password fields are set. urlparse returns
        # them percent-encoded, so decode before sending to the extension.
        if not username and parsed.username:
            username = urllib.parse.unquote(parsed.username)
            password = urllib.parse.unquote(parsed.password or "")
        if username:
            # lgtm[py/clear-text-storage-sensitive-data] Proxy credentials are passed to the Chrome proxy-manager extension via runtime messaging; they are not persisted to disk.
            payload["auth"] = {"username": username, "password": password or ""}
        logger.debug("Applying proxy to session via extension: %s:%d", host, port)

    # Navigate to the extension's proxy.html page so we have a stable
    # extension context where chrome.runtime.sendMessage is available.
    ext_id = getattr(driver, "_proxy_ext_id", None)
    if not ext_id:
        raise RuntimeError("Extension ID not available on driver; cannot apply proxy")
    driver.get(f"chrome-extension://{ext_id}/proxy.html")

    # Smoke check: verify we are on a live extension page by reading chrome.runtime.id
    actual_ext_id = driver.execute_script("return chrome.runtime.id")
    if actual_ext_id != ext_id:
        raise RuntimeError(
            f"Extension ID mismatch: expected {ext_id!r}, got {actual_ext_id!r}. The computed extension ID does not match Chrome's actual extension ID."
        )

    # Directly call chrome.runtime.sendMessage from the extension page
    script = f"""
        (function() {{
            window.__FS_PROXY_RESULT = null;
            chrome.runtime.sendMessage({json.dumps(payload)}, function(response) {{
                window.__FS_PROXY_RESULT = response || {{success: false, error: "no response"}};
            }});
        }})();
    """
    driver.execute_script(script)

    # Poll for acknowledgement (max 5 seconds)
    deadline = time.time() + 5
    while time.time() < deadline:
        result = driver.execute_script("return window.__FS_PROXY_RESULT")
        if result is not None:
            if result.get("success"):
                return
            raise RuntimeError(f"Proxy extension failed to apply proxy: {result.get('error', 'unknown')}")
        time.sleep(0.05)

    raise RuntimeError("Proxy extension did not acknowledge within timeout")


def _resolve_driver_paths() -> tuple[str | None, str | None]:
    """Return (driver_exe_path, version_main) tuple."""
    if os.path.exists("/app/chromedriver"):
        return "/app/chromedriver", None

    # Local dev: custom chromedriver sits next to the custom chrome binary.
    if _is_custom_chromium():
        chrome_path = get_chrome_exe_path()
        if chrome_path:
            local_cd = os.path.join(os.path.dirname(chrome_path), "chromedriver")
            if os.path.exists(local_cd):
                return local_cd, None

    version_main = get_chrome_major_version()
    driver_exe_path = PATCHED_DRIVER_PATH if PATCHED_DRIVER_PATH is not None else None
    return driver_exe_path, version_main


def _configure_headless(options: "uc.ChromeOptions | None" = None) -> bool:
    """Configure headless mode and return windows_headless flag."""
    if os.name == "nt":
        # windows_headless only affects process creation on Windows (SW_HIDE).
        # In head-full mode it hides the browser window without any of the
        # --headless detection cost (issue #268); in headless mode there is no
        # window either way, so hiding is always safe.
        if not get_config_headless():
            return get_config_hide_window()
        return True

    if not get_config_headless():
        return False

    # Custom Chromium is launched with --headless=new below, which needs no
    # display at all. Only the undetected-chromedriver path runs a headed
    # browser inside the virtual display, so Xvfb is not a hard dependency
    # for custom builds (issue #255).
    if not _is_custom_chromium():
        start_xvfb_display()
    return False


def _maybe_normalize_user_agent(driver: WebDriver, effective_stealth_mode: str) -> None:
    """Normalize user agent by removing HeadlessChrome token and applying consistent UA metadata."""
    # Custom Chromium handles the UA natively: builds with Patch 6b use
    # --stealth-native-ua (no Headless token, full high-entropy client hints),
    # older builds fall back to --user-agent for cross-context coherence.
    # Either way no runtime override is needed for custom builds.
    if _is_custom_chromium():
        return

    try:
        default_ua = driver.execute_script("return navigator.userAgent")
        if not isinstance(default_ua, str):
            return

        normalized_ua = sanitize_user_agent(default_ua)
        ua_changed = normalized_ua != default_ua

        # Replace reduced version (e.g. Chrome/148.0.0.0) with the full binary version
        full_version = get_chrome_full_version()
        if full_version:
            reduced_pattern = re.compile(r"Chrome/(\d+)\.0\.0\.0")
            if reduced_pattern.search(normalized_ua):
                normalized_ua = reduced_pattern.sub(f"Chrome/{full_version}", normalized_ua)
                ua_changed = True

        if ua_changed or effective_stealth_mode != STEALTH_MODE_OFF:
            apply_user_agent_override(driver, normalized_ua, get_config_accept_language())
            if ua_changed:
                logger.info("Normalized default user-agent by removing HeadlessChrome token.")
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed normalizing default user-agent: %s", e)


def _apply_screen_size_override(driver: WebDriver) -> None:
    """Size the layout viewport (and for unpatched builds the screen) via CDP.

    The viewport must match what a real maximized browser renders: the work
    area minus the browser UI (tab strip + toolbar). The issue #200 audit
    measured that deduction at exactly 87px on stock Chrome (both maximized
    and ordinary windows), while the pipeline previously forced innerHeight
    == availHeight - a shape no real browser exposes. The correction is only
    coherent on binaries carrying the screen-geometry patch (outer/screen/
    position correct natively); older binaries keep the legacy behavior.
    """
    profile = getattr(driver, "_flaresolverr_profile", None) or DEFAULT_PROFILE
    try:
        sw = driver.execute_script("return screen.width")
        sh = driver.execute_script("return screen.height")
        native_geometry = _is_custom_chromium() and _custom_chromium_has_patch("screen-geometry")
        # Legacy detection: unpatched headless reports the fictional 800x600
        # screen. Patch-20 builds report the physical screen instead, so the
        # headless case is detected from configuration there. Headed mode is
        # never overridden - the real window manager owns the geometry.
        if native_geometry:
            if not get_config_headless():
                return
            viewport_height = profile.avail_height - BROWSER_UI_HEIGHT_PX
        elif sw == 800 and sh == 600:
            viewport_height = profile.avail_height
        else:
            return
        driver.execute_cdp_cmd(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": profile.avail_width,
                "height": viewport_height,
                "deviceScaleFactor": 1,
                "mobile": False,
                "screenWidth": profile.width,
                "screenHeight": profile.height,
            },
        )
        logger.info(
            "Applied screen size override: viewport %dx%d (screen %dx%d, was %dx%d).",
            profile.avail_width,
            viewport_height,
            profile.width,
            profile.height,
            sw,
            sh,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("Screen size override skipped: %s", e)


def _maybe_apply_stealth(driver: WebDriver, effective_stealth_mode: str) -> None:
    """Apply stealth patches based on mode and Chromium type."""
    # navigator.webdriver is handled natively via Patch 2:
    # [RuntimeEnabled=AutomationControlled] IDL gating + --disable-blink-features=AutomationControlled
    # flag in get_webdriver() makes navigator.webdriver === undefined (property absent).
    # No JS override needed here.

    if effective_stealth_mode == STEALTH_MODE_OFF:
        return

    _apply_screen_size_override(driver)

    try:
        if _is_custom_chromium():
            # Native Chromium handles WebGL, languages, identity and timing signals.
            # No JavaScript injection is used for the custom build; the empty
            # stealth.js was removed from the CDP injection path.
            logger.info("Custom Chromium stealth flags active (mode=%s).", effective_stealth_mode)
        else:
            _apply_stealth_patches(driver, effective_stealth_mode)
            logger.info("Applied CDP stealth patches (fallback mode=%s).", effective_stealth_mode)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed applying stealth patches: %s", e)


def _save_patched_driver(driver: WebDriver, driver_exe_path: str | None) -> None:
    """Save patched driver path to avoid re-downloads."""
    global PATCHED_DRIVER_PATH

    if driver_exe_path is not None:
        return

    patcher = getattr(driver, "patcher", None)
    if patcher is None:
        return

    PATCHED_DRIVER_PATH = os.path.join(patcher.data_path, patcher.exe_name)
    assert PATCHED_DRIVER_PATH is not None

    if PATCHED_DRIVER_PATH != patcher.executable_path:
        shutil.copy(patcher.executable_path, PATCHED_DRIVER_PATH)


def _build_chrome_env() -> dict[str, str]:
    """Build an environment for external Chrome/Chromium processes.

    Accept-Language is controlled via CDP Emulation.setUserAgentOverride
    (acceptLanguage parameter), so no locale manipulation is needed here.

    PyInstaller rewrites LD_LIBRARY_PATH so the frozen application prefers its
    bundled libraries. That is correct for FlareSolverr itself, but external
    executables such as Chrome and chromedriver must not inherit it: they can
    otherwise load incompatible bundled NSS libraries. Restore the original
    search path when the bootloader preserved one, otherwise remove the override.
    """
    environment = os.environ.copy()
    if not (sys.platform.startswith("linux") and getattr(sys, "frozen", False)):
        return environment

    original_library_path = environment.get("LD_LIBRARY_PATH_ORIG")
    if original_library_path is None:
        environment.pop("LD_LIBRARY_PATH", None)
    else:
        environment["LD_LIBRARY_PATH"] = original_library_path
    return environment


def _find_free_port() -> int:
    """Find an available TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_debug_port(port: int, timeout: int = 30) -> None:
    """Poll until Chrome's remote-debugging port is accepting connections."""
    start = time.time()
    deadline = start + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                elapsed = time.time() - start
                logger.debug("Chrome debug port %d ready after %.1fs", port, elapsed)
                return
        except (ConnectionRefusedError, OSError):
            time.sleep(0.2)
    elapsed = time.time() - start
    raise RuntimeError(f"Chrome debug port {port} did not become ready within {elapsed:.1f}s")


_LAST_CLEANUP_TIME = 0.0
_CLEANUP_LOCK = threading.Lock()


def check_disk_space() -> None:
    """Warn when the temp directory is running low on free space.

    Chrome writes large temporary profiles to the system temp directory. When
    the partition is full Chrome crashes with a cryptic "disconnected: unable
    to receive message from renderer" error that gives no hint about the real
    cause.
    """
    tmp_dir = tempfile.gettempdir()
    try:
        usage = shutil.disk_usage(tmp_dir)
        free_mb = usage.free / (1024 * 1024)
        total_mb = usage.total / (1024 * 1024)
        pct_used = 100 * (usage.used / usage.total)
        logger.debug("Temp directory '%s': %.0f MB free of %.0f MB total (%.0f%% used)", tmp_dir, free_mb, total_mb, pct_used)
        if usage.free == 0:
            logger.error(
                "Temp directory '%s' is completely full (%.0f MB used of %.0f MB). "
                "Chrome cannot start. Free up space or set TMPDIR to a partition "
                "with sufficient free space.",
                tmp_dir,
                usage.used / (1024 * 1024),
                total_mb,
            )
        elif free_mb < 500:
            logger.warning(
                "Temp directory '%s' has only %.0f MB free. Chrome may fail to start or crash. Consider freeing space or setting TMPDIR to another partition.",
                tmp_dir,
                free_mb,
            )
    except Exception as e:  # noqa: BLE001
        logger.debug("Could not check temp directory disk space: %s", e)


def _cleanup_orphaned_temp_dirs() -> None:
    """Remove leftover Chrome profile and extension temp directories.

    This is safe to call repeatedly (e.g. on every session destroy). It skips
    directories that still have a SingletonLock (Chrome is still running) and
    only removes directories older than a short cutoff to avoid interfering with
    active sessions.  Rate-limited to at most once per minute.
    """
    global _LAST_CLEANUP_TIME
    now = time.time()
    with _CLEANUP_LOCK:
        if now - _LAST_CLEANUP_TIME < 60:
            return
        _LAST_CLEANUP_TIME = now

    tmpdir = tempfile.gettempdir()
    patterns = ["flaresolverr-chrome-*", "fspe-*", "uc-chrome-*"]
    cutoff = now - 300  # 5 minutes old

    for pattern in patterns:
        for path in glob.glob(os.path.join(tmpdir, pattern)):
            try:
                if not os.path.isdir(path):
                    continue
                # Skip if Chrome still holds a lock on this profile
                if os.path.exists(os.path.join(path, "SingletonLock")):
                    continue
                mtime = os.stat(path).st_mtime
                if mtime < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
                    logger.debug("Cleaned up orphaned temp dir: %s", path)
            except OSError:
                pass


def parse_performance_log_entries(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse raw Selenium performance log entries into CDP {method, params} messages.

    Malformed entries are skipped silently, matching the behavior of sessions.network.
    """
    parsed = []
    for entry in logs:
        try:
            msg = json.loads(entry["message"])["message"]
            parsed.append(
                {
                    "method": msg.get("method"),
                    "params": msg.get("params"),
                }
            )
        except Exception:  # nosec B110  # noqa: BLE001
            logger.debug(f"Skipping malformed performance log entry: {entry}")
    return parsed


def get_performance_log(driver: WebDriver | BrowserContext) -> list[dict[str, Any]]:
    """Safely retrieve and parse the browser's performance log.

    Returns an empty list if the backend does not expose performance logs.
    Note: driver.get_log() drains Selenium's internal CDP queue, so later calls
    only see entries produced after this one.
    """
    try:
        logs = driver.get_log("performance")
    except Exception as e:
        error_msg = str(e).lower()
        unsupported = (
            ("log type" in error_msg and "not found" in error_msg)
            or ("not supported" in error_msg and "performance" in error_msg)
            or isinstance(e, NotImplementedError)
        )
        if unsupported:
            logger.warning(f"Performance logs not available for this backend: {e}")
            return []
        raise RuntimeError(f"Error getting network logs: {e}") from e
    return parse_performance_log_entries(logs)


def _header_lookup(headers: dict[str, Any], name: str) -> Any:
    """Case-insensitive lookup in a CDP header dict."""
    name_lower = name.lower()
    for key, value in headers.items():
        if str(key).lower() == name_lower:
            return value
    return None


def _is_unwrap_candidate_media_type(media_type: str) -> bool:
    """Media types Chrome may render through a built-in text/JSON/XML viewer.

    HTML documents are never candidates: a real page can coincidentally
    resemble the viewer shape and must be returned byte-identical.
    """
    mt = media_type.split(";")[0].strip().lower()
    if not mt or mt in ("text/html", "application/xhtml+xml"):
        return False
    if mt.startswith("text/"):
        return True
    if mt in ("application/json", "application/javascript", "application/ecmascript"):
        return True
    if mt == "application/xml" or mt.endswith("+json"):
        return True
    # +xml suffixes (rss, atom, ...) except xhtml (already excluded) and svg,
    # which Chrome renders as an image document, not a source viewer.
    return mt.endswith("+xml") and mt != "image/svg+xml"


# Read-only probe run in the live document. It reports document.contentType,
# detects the two Chrome viewer wrappers and returns their payload in one
# call, so the document cannot change between the structure check and the
# content read. Returns kind 'pre' for the JSON/plain-text viewer and 'xml'
# for the XML source viewer.
_VIEWER_PROBE_SCRIPT = """
const ct = (document.contentType || '').split(';')[0].trim().toLowerCase();
const out = {contentType: ct, kind: null, text: null};
const body = document.body;
if (!body) return out;

// XML viewer: the source XML lives as parsed nodes inside
// div#webkit-xml-viewer-source-xml, tagged by style#xml-viewer-style.
const xmlContainer = document.getElementById('webkit-xml-viewer-source-xml');
if (xmlContainer && document.getElementById('xml-viewer-style')) {
    let xml = '';
    const ser = new XMLSerializer();
    for (const node of xmlContainer.childNodes) {
        xml += ser.serializeToString(node);
    }
    out.kind = 'xml';
    out.text = xml;
    return out;
}

// JSON/plain-text viewer: a single text-only <pre> directly in the body,
// optionally followed by the empty json-formatter container, and no other
// content (also no non-whitespace text nodes).
const elementChildren = Array.from(body.children);
const hasExtraText = Array.from(body.childNodes).some(
    (n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim() !== ''
);
if (!hasExtraText && elementChildren.length >= 1 && elementChildren.length <= 2) {
    const pre = elementChildren[0];
    const rest = elementChildren.slice(1);
    const onlyFormatter = rest.every(
        (el) => el.classList.contains('json-formatter-container')
            && el.childElementCount === 0
            && el.textContent.trim() === ''
    );
    if (pre.tagName === 'PRE' && pre.childElementCount === 0 && onlyFormatter) {
        out.kind = 'pre';
        out.text = pre.textContent;
    }
}
return out;
"""


def unwrap_response(driver, page_source: str | None, content_type: str | None = None) -> str | None:
    """Return the real payload when Chrome wrapped a JSON/text/XML response in
    one of its built-in viewer pages; otherwise return ``page_source``
    unchanged (issue #253, upstream PR #1834 / issue #165).

    ``content_type`` is the document's declared media type (optional, from the
    response headers we captured); ``driver`` is only used for a read-only
    DOM probe, never for an extra request. ``document.contentType`` is the
    authoritative type signal: it covers the feed-to-text mapping (e.g. RSS
    served as application/rss+xml shows up as text/plain in the plain-text
    viewer) and vetoes unwrapping when the live document is HTML no matter
    what the headers claimed. A ``None``/empty result stays untouched.
    """
    if not isinstance(page_source, str) or not page_source.lstrip().lower().startswith("<html"):
        return page_source
    # Cheap shape gate: both viewer wrappers always contain a <pre element or
    # the webkit xml marker in their serialized source. Real HTML pages with a
    # <pre> still pass through the contentType + structure checks below; pages
    # without either marker skip the DOM probe entirely.
    if "webkit-xml-viewer-source-xml" not in page_source and "<pre" not in page_source.lower():
        return page_source
    if content_type is not None and not _is_unwrap_candidate_media_type(content_type):
        return page_source
    try:
        probe = driver.execute_script(_VIEWER_PROBE_SCRIPT)
    except Exception:  # noqa: BLE001
        return page_source
    if not isinstance(probe, dict) or probe.get("kind") not in ("pre", "xml"):
        return page_source
    observed = (probe.get("contentType") or "").split(";")[0].strip().lower()
    if not observed or not _is_unwrap_candidate_media_type(observed):
        return page_source
    text = probe.get("text")
    if not isinstance(text, str):
        return page_source
    return text


def _get_main_frame_id(driver: WebDriver | BrowserContext) -> str | None:
    """Return the top-level frame id via CDP, or None if unavailable."""
    try:
        tree = driver.execute_cdp_cmd("Page.getFrameTree", {})  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - mocks and non-CDP drivers
        return None
    return ((tree or {}).get("frameTree") or {}).get("frame", {}).get("id")


def _select_document_chain(doc_chains: list[dict[str, Any]], root_frame_ids: list[str], driver: WebDriver | BrowserContext) -> tuple[dict[str, Any], bool]:
    """Pick the Document chain belonging to the top-level frame.

    Returns (chain, identified). identified=False means the last-resort
    fallback was used — the chain may be an iframe navigation and callers must
    not treat it as authoritative top-level evidence.
    """
    # Frame ids come from Page.getFrameTree (chromedriver) or
    # Page.frameNavigated perf-log events.
    main_frame_id = _get_main_frame_id(driver) or (root_frame_ids[-1] if root_frame_ids else None)
    chain = None
    if main_frame_id:
        chain = next((c for c in reversed(doc_chains) if c["frameId"] == main_frame_id), None)
    if chain is None:
        # Fallback: the main-frame document is the one matching the final URL.
        current_url = getattr(driver, "current_url", None)
        if current_url:
            chain = next((c for c in reversed(doc_chains) if c["url"] == current_url), None)
    if chain is None:
        return doc_chains[-1], False
    return chain, True


def get_document_response_evidence(
    driver: WebDriver | BrowserContext, max_failed_resources: int = 10, entries: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Summarize the most recent top-level document exchange.

    Returns a dict with the final document url/status/mimeType/protocol, the
    redirect chain, filtered response headers, Cloudflare response markers
    (cf-mitigated, cf-ray), a navigation error (if the document load failed),
    and a bounded list of failed sub-resources. Returns an empty dict when no
    document request is found or performance logs are unavailable.

    `entries` may carry an already-drained performance log so callers can
    share one drain between evidence and HAR collection; when omitted the log
    is drained here. Note: draining empties the queue, so call it only when
    the exchange is complete (failure paths, postDataRaw completion).

    `mainFrameIdentified` reports whether the top-level frame was positively
    identified; when False the result fell back to the latest Document chain,
    which can be an iframe navigation — treat it as a hint, not authoritative.
    """
    if entries is None:
        entries = get_performance_log(driver)
    if not entries:
        # Backends without ChromeDriver performance logs may still record the
        # last top-level document exchange natively (Playwright/Camoufox
        # capture it from navigation response events).
        native = getattr(driver, "last_document_response", None)
        if isinstance(native, dict) and native.get("status") is not None:
            return {
                "url": native.get("url"),
                "status": native.get("status"),
                "headers": native.get("headers") or {},
                "mimeType": None,
                "protocol": None,
                "redirectChain": [],
                "navError": None,
                "cfMitigated": None,
                "cfRay": None,
                "failedResources": [],
                "mainFrameIdentified": True,
            }
        return {}

    url_by_request_id: dict[str, str] = {}
    responses_by_request_id: dict[str, dict[str, Any]] = {}
    failed_by_request_id: dict[str, str] = {}
    # Every Document request chain, in order. Iframe navigations are also
    # type=Document, so the "latest Document" heuristic alone can silently
    # replace the top-level 403/Ray ID with a challenge iframe's 200.
    doc_chains: list[dict[str, Any]] = []
    doc_chain_by_id: dict[str, dict[str, Any]] = {}
    root_frame_ids: list[str] = []

    for entry in entries:
        method = entry.get("method")
        params = entry.get("params") or {}
        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if frame.get("id") and "parentId" not in frame:
                root_frame_ids.append(frame["id"])
            continue
        request_id = params.get("requestId")
        if not request_id:
            continue
        if method == "Network.requestWillBeSent":
            request_url = (params.get("request") or {}).get("url", "")
            url_by_request_id[request_id] = request_url
            if params.get("type") != "Document":
                continue
            redirect_response = params.get("redirectResponse")
            chain = doc_chain_by_id.get(request_id)
            if chain is not None and redirect_response:
                # Same requestId carrying a redirectResponse = next redirect hop.
                chain["redirects"].append(
                    {
                        "url": redirect_response.get("url"),
                        "status": redirect_response.get("status"),
                    }
                )
                chain["url"] = request_url or chain["url"]
            else:
                # A new requestId for a Document request = new navigation.
                chain = {
                    "requestId": request_id,
                    "frameId": params.get("frameId"),
                    "url": request_url,
                    "redirects": [],
                }
                doc_chain_by_id[request_id] = chain
                doc_chains.append(chain)
        elif method == "Network.responseReceived":
            responses_by_request_id[request_id] = params.get("response") or {}
        elif method == "Network.loadingFailed":
            error_text = params.get("errorText")
            if error_text:
                failed_by_request_id[request_id] = error_text

    if not doc_chains:
        return {}

    chain, identified = _select_document_chain(doc_chains, root_frame_ids, driver)

    doc_request_id = chain["requestId"]
    doc_url = chain["url"]
    redirects = chain["redirects"]

    response = responses_by_request_id.get(doc_request_id) or {}
    headers = response.get("headers") or {}
    nav_error = failed_by_request_id.pop(doc_request_id, None)
    failed_resources = [{"url": url_by_request_id.get(rid, ""), "error": err} for rid, err in list(failed_by_request_id.items())[:max_failed_resources]]

    return {
        "url": response.get("url") or doc_url,
        "status": response.get("status"),
        "statusText": response.get("statusText"),
        "mimeType": response.get("mimeType"),
        "protocol": response.get("protocol"),
        # Cookie values stay out of the evidence record; they are already
        # exposed via solution.cookies.
        "headers": {str(k): v for k, v in headers.items() if str(k).lower() != "set-cookie"},
        "cfMitigated": _header_lookup(headers, "cf-mitigated"),
        "cfRay": _header_lookup(headers, "cf-ray"),
        "redirects": redirects,
        "navError": nav_error,
        "failedResources": failed_resources,
        "mainFrameIdentified": identified,
    }


def collect_failure_evidence(driver: WebDriver | BrowserContext, stealth_mode: str | None = None) -> dict[str, Any]:
    """Collect a bounded diagnostic snapshot of the browser after a failed request.

    Never raises; every field is best-effort. Sensitive values (cookie values,
    POST bodies) are deliberately excluded — only cookie names, domains and
    expiry are recorded.
    """
    evidence: dict[str, Any] = {}

    def _safe(fn, default=None):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return default

    evidence["currentUrl"] = _safe(lambda: driver.current_url)
    evidence["pageTitle"] = _safe(lambda: driver.title)
    evidence["response"] = _safe(lambda: get_document_response_evidence(driver), {})

    cookies = _safe(driver.get_cookies, []) or []
    evidence["cookies"] = [{"name": c.get("name"), "domain": c.get("domain"), "expiry": c.get("expiry")} for c in cookies if isinstance(c, dict)]
    evidence["cfClearancePresent"] = any(c.get("name") == "cf_clearance" for c in cookies if isinstance(c, dict))

    caps = _safe(lambda: driver.capabilities, {}) or {}
    chrome_caps = caps.get("chrome") or {}
    evidence["browser"] = {
        "name": caps.get("browserName"),
        "version": caps.get("browserVersion"),
        "chromedriverVersion": chrome_caps.get("chromedriverVersion"),
    }
    evidence["userAgent"] = _safe(lambda: get_user_agent(driver))
    evidence["launchArgs"] = getattr(driver, "_flaresolverr_launch_args", None)
    evidence["config"] = {
        # The effective per-request/session mode when the caller knows it;
        # env config can disagree with a request-level stealthMode override.
        "stealthMode": stealth_mode or get_config_stealth_mode(),
        "headless": get_config_headless(),
        "customChromium": _is_custom_chromium(),
    }
    evidence["screenshotBase64"] = _safe(driver.get_screenshot_as_base64)
    return evidence


def _cdp_headers_to_har(headers: dict[str, Any]) -> list[dict[str, str]]:
    """Convert CDP header dict to HAR header list."""
    har_headers = []
    for name, value in headers.items():
        har_headers.append({"name": str(name), "value": str(value)})
    return har_headers


def _is_internal_chrome_url(url: str) -> bool:
    """Return True for URLs that belong to Chrome internals or extensions."""
    return url.startswith(("chrome://", "chrome-extension://"))


def performance_logs_to_har(parsed_entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert parsed CDP Network events into a minimal HAR 1.2 object."""
    requests_by_id: dict[str, dict[str, Any]] = {}
    responses_by_id: dict[str, dict[str, Any]] = {}
    finished_by_id: dict[str, dict[str, Any]] = {}
    failed_by_id: dict[str, dict[str, Any]] = {}

    for entry in parsed_entries:
        method = entry.get("method")
        params = entry.get("params") or {}
        request_id = params.get("requestId")
        if not request_id:
            continue
        if method == "Network.requestWillBeSent":
            request_url = params.get("request", {}).get("url", "")
            if _is_internal_chrome_url(request_url):
                continue
            requests_by_id[request_id] = params
        elif method == "Network.responseReceived":
            responses_by_id[request_id] = params
        elif method == "Network.loadingFinished":
            finished_by_id[request_id] = params
        elif method == "Network.loadingFailed":
            failed_by_id[request_id] = params

    har_entries = []
    for request_id, request_params in requests_by_id.items():
        request = request_params.get("request") or {}
        response_params = responses_by_id.get(request_id)
        finished_params = finished_by_id.get(request_id)
        failed_params = failed_by_id.get(request_id)

        started_timestamp = request_params.get("wallTime") or request_params.get("timestamp") or 0
        started_datetime = datetime.fromtimestamp(started_timestamp, UTC).isoformat().replace("+00:00", "Z")

        request_ts = request_params.get("timestamp") or 0
        end_ts = (
            (finished_params.get("timestamp") if finished_params else None) or (response_params.get("timestamp") if response_params else None) or request_ts
        )
        total_time = max(0, (end_ts - request_ts) * 1000)

        har_request = {
            "method": request.get("method", "GET"),
            "url": request.get("url", ""),
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": _cdp_headers_to_har(request.get("headers") or {}),
            "queryString": [],
            "headersSize": -1,
            "bodySize": -1,
        }
        post_data = request.get("postData")
        if post_data:
            har_request["postData"] = {
                "mimeType": "application/octet-stream",
                "text": post_data,
            }

        if response_params:
            response = response_params.get("response") or {}
            har_response = {
                "status": response.get("status", 0),
                "statusText": response.get("statusText", ""),
                "httpVersion": response.get("protocol", "HTTP/1.1"),
                "cookies": [],
                "headers": _cdp_headers_to_har(response.get("headers") or {}),
                "redirectURL": response.get("redirectURL", ""),
                "headersSize": -1,
                "bodySize": -1,
                "content": {
                    "size": -1,
                    "compression": 0,
                    "mimeType": response.get("mimeType", "text/plain"),
                },
            }
        elif failed_params:
            har_response = {
                "status": 0,
                "statusText": failed_params.get("errorText", ""),
                "httpVersion": "",
                "cookies": [],
                "headers": [],
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": -1,
                "content": {
                    "size": 0,
                    "compression": 0,
                    "mimeType": "x-unknown",
                },
            }
        else:
            har_response = {
                "status": 0,
                "statusText": "",
                "httpVersion": "",
                "cookies": [],
                "headers": [],
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": -1,
                "content": {
                    "size": 0,
                    "compression": 0,
                    "mimeType": "x-unknown",
                },
            }

        har_entry = {
            "startedDateTime": started_datetime,
            "time": total_time,
            "request": har_request,
            "response": har_response,
            "cache": {},
            "timings": {
                "blocked": -1,
                "dns": -1,
                "connect": -1,
                "ssl": -1,
                "send": 0,
                "wait": total_time,
                "receive": 0,
            },
            "connection": request_id,
        }
        har_entries.append(har_entry)

    return {
        "log": {
            "version": "1.2",
            "creator": {
                "name": "FlareSolverr",
                "version": get_flaresolverr_version() or "unknown",
            },
            "entries": har_entries,
        },
    }


def _finalize_new_driver(
    driver: WebDriver,
    proxy: dict[str, Any] | None,
    custom_chromium: bool,
    driver_exe_path: str | None,
    effective_stealth_mode: str,
    profile: StealthProfile,
) -> None:
    """Post-creation driver setup (UA, stealth, proxy, driver caching).

    Cleans up the driver itself on any failure: the caller never receives it,
    so nobody else could. The wrapped quit() also removes the temp profile and
    extension dirs.
    """
    try:
        driver._flaresolverr_profile = profile  # type: ignore[attr-defined]
        _maybe_normalize_user_agent(driver, effective_stealth_mode)
        _maybe_apply_stealth(driver, effective_stealth_mode)

        # An explicit empty proxy ({url: ""}) asks for direct mode — a fresh
        # browser is already direct, so no extension round-trip is needed.
        if proxy is not None and not _is_proxy_empty(proxy):
            apply_proxy_to_session(driver, proxy)

        if not custom_chromium:
            _save_patched_driver(driver, driver_exe_path)
    except BaseException:
        try:
            driver.quit()
        except Exception:
            logger.debug("driver cleanup after failed setup raised", exc_info=True)
        raise


def get_webdriver(
    proxy: dict[str, Any] | None = None,
    stealth_mode: str | bool | None = None,
    logging_prefs: dict[str, str] | None = None,
    for_session: bool = False,
) -> WebDriver | BrowserContext:
    logger.debug("Launching web browser...")

    effective_stealth_mode = get_config_stealth_mode() if stealth_mode is None else normalize_stealth_mode(stealth_mode)
    # Performance logging is enabled for every driver (not just sessions /
    # recordHar) so failure paths can inspect the actual HTTP exchange.
    if logging_prefs is None:
        logging_prefs = {"performance": "ALL"}
    user_data_dir: str | None = None
    proxy_ext_dir: str | None = None
    chrome_proc: subprocess.Popen | None = None

    # Delegate to pluggable non-Chrome backends when DRIVER_BACKEND selects one.
    # The stock and custom Chromium paths stay in this function so all existing
    # stealth, proxy, logging, lifecycle and cleanup behavior is preserved.
    backend_name = os.environ.get("DRIVER_BACKEND", "undetected_chromedriver").strip().lower()
    if backend_name not in ("undetected_chromedriver", "custom_chromium", ""):
        # Fail closed: proxied drivers on backends without the proxy-manager
        # extension cannot receive WebRTC UDP leak protection (issue #198).
        # The operator must opt out explicitly to accept the leak.
        if _is_proxy_valid(proxy) and get_config_webrtc_udp_protection():
            raise RuntimeError(
                f"WebRTC UDP leak protection is enabled but backend '{backend_name}' does not support it. "
                "Chromium ICE traffic bypasses HTTP/SOCKS5 proxies and would expose the real host egress. "
                "Use the default undetected_chromedriver/custom_chromium backend, or set "
                "STEALTH_WEBRTC_UDP_PROTECTION=0 to accept the leak."
            )
        from flaresolverr import backends

        return backends.get_backend(backend_name).create_driver(proxy, effective_stealth_mode)  # type: ignore[return-value]

    # The unpacked proxy-manager extension is only needed when a proxy is
    # configured now (proxy auth / settings) or might be assigned later
    # (sessions support dynamic proxy updates via apply_proxy_to_session).
    # One-off drivers without a proxy launch without any extension.
    use_extension = for_session or _is_proxy_valid(proxy)

    # Issue #196: one master seed per browser launch selects the coherent
    # hardware profile. Resolution happens once here so every downstream
    # surface (window size, CDP metrics, CPU affinity, native switches)
    # derives from the same profile for this driver - concurrent sessions
    # each carry their own independent identity.
    profile, profile_seed = resolve_stealth_profile()
    logger.info(
        "Stealth profile '%s' selected (seed %d, %dx%d-%d, %d cores).",
        profile.name,
        profile_seed,
        profile.width,
        profile.height,
        profile.panel_height,
        profile.cores,
    )

    try:
        proxy_ext_id = None
        if use_extension:
            proxy_ext_dir, proxy_ext_id = _build_stealth_extension_dir()
        options = _build_chrome_options(effective_stealth_mode, load_extension=use_extension, profile=profile, seed=profile_seed)
        if proxy_ext_dir:
            options.add_argument(f"--load-extension={os.path.abspath(proxy_ext_dir)}")
        windows_headless = _configure_headless()
        driver_exe_path, version_main = _resolve_driver_paths()
        browser_executable_path = get_chrome_exe_path()
        browser_env = _build_chrome_env()
        custom_chromium = _is_custom_chromium()

        if browser_executable_path:
            options.binary_location = browser_executable_path

        if custom_chromium:
            if not browser_executable_path:
                raise RuntimeError("Custom chromium enabled but no browser executable path found")
            # Custom stealth-patched Chromium: start Chrome manually and
            # connect via debugger address to avoid chromedriver injecting
            # detection-prone default flags like --enable-automation.
            debug_port = _find_free_port()
            user_data_dir = tempfile.mkdtemp(prefix="flaresolverr-chrome-")
            cmd = (
                [browser_executable_path]
                + list(options.arguments)
                + [
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--homepage=about:blank",
                    f"--user-data-dir={user_data_dir}",
                    "--remote-debugging-host=127.0.0.1",
                    f"--remote-debugging-port={debug_port}",
                ]
            )
            if get_config_headless():
                cmd.append("--headless=new")
            preexec = functools.partial(_limit_cpu_affinity, profile.cores) if os.name == "posix" else None
            chrome_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=browser_env,
                start_new_session=True,
                preexec_fn=preexec,  # noqa: PLW1509
            )
            logger.debug("Started custom Chromium manually (PID %d, debug port %d)", chrome_proc.pid, debug_port)

            # Wait for Chrome to open the debug port
            try:
                _wait_for_debug_port(debug_port)
            except RuntimeError:
                alive = chrome_proc.poll() is None
                logger.debug("Chrome process alive=%s, returncode=%s", alive, chrome_proc.poll())
                raise

            opts = ChromeOptions()
            opts.set_capability("unhandledPromptBehavior", "accept")
            opts.add_experimental_option("debuggerAddress", f"127.0.0.1:{debug_port}")
            if logging_prefs:
                opts.set_capability("goog:loggingPrefs", logging_prefs)
            if driver_exe_path:
                service = ChromeService(executable_path=driver_exe_path, env=browser_env)
            else:
                service = ChromeService(env=browser_env)
                logger.warning("Custom chromium chromedriver not found at expected path, using system chromedriver.")
            driver = webdriver.Chrome(options=opts, service=service)
            driver._flaresolverr_launch_args = list(cmd)  # type: ignore[attr-defined]

            # Store subprocess so it can be terminated on quit
            driver._chrome_proc = chrome_proc  # type: ignore[attr-defined]
            driver._chrome_user_data_dir = user_data_dir  # type: ignore[attr-defined]
            driver._proxy_ext_dir = proxy_ext_dir  # type: ignore[attr-defined]
            driver._proxy_ext_id = proxy_ext_id  # type: ignore[attr-defined]
            _orig_quit = driver.quit

            def _quit_with_cleanup() -> None:
                try:
                    _orig_quit()
                finally:
                    proc = getattr(driver, "_chrome_proc", None)
                    if proc is not None and proc.poll() is None:
                        try:
                            os.killpg(os.getpgid(proc.pid), 9)
                        except (ProcessLookupError, OSError):
                            proc.kill()
                            proc.wait()
                        time.sleep(0.5)
                    udd = getattr(driver, "_chrome_user_data_dir", None)
                    if udd and os.path.isdir(udd):
                        shutil.rmtree(udd, ignore_errors=True)
                    ext_dir = getattr(driver, "_proxy_ext_dir", None)
                    if ext_dir and os.path.isdir(ext_dir):
                        shutil.rmtree(ext_dir, ignore_errors=True)

            driver.quit = _quit_with_cleanup  # type: ignore[method-assign]
        else:
            # Stock Chromium: use undetected_chromedriver for patcher benefits.
            if logging_prefs:
                options.set_capability("goog:loggingPrefs", logging_prefs)
            driver = uc.Chrome(
                options=options,
                browser_executable_path=browser_executable_path,
                driver_executable_path=driver_exe_path,
                version_main=version_main,
                windows_headless=windows_headless,
                headless=get_config_headless(),
                browser_env=browser_env,
            )
            driver._flaresolverr_launch_args = list(options.arguments)  # type: ignore[attr-defined]
            driver._proxy_ext_dir = proxy_ext_dir  # type: ignore[attr-defined]
            driver._proxy_ext_id = proxy_ext_id  # type: ignore[attr-defined]
            # Wrap quit to clean up temp extension dir
            _orig_uc_quit = driver.quit

            def _uc_quit_with_cleanup() -> None:
                try:
                    _orig_uc_quit()
                finally:
                    ext_dir = getattr(driver, "_proxy_ext_dir", None)
                    if ext_dir and os.path.isdir(ext_dir):
                        shutil.rmtree(ext_dir, ignore_errors=True)

            driver.quit = _uc_quit_with_cleanup  # type: ignore[method-assign]
    except Exception as e:
        logger.error("Error starting Chrome: %s", e)
        # A manually spawned Chromium keeps running with its temp profile when
        # the driver session cannot be established (e.g. chromedriver cannot
        # connect) - driver.quit() never runs, so kill the process group here.
        if chrome_proc is not None and chrome_proc.poll() is None:
            try:
                os.killpg(os.getpgid(chrome_proc.pid), 9)
            except (ProcessLookupError, OSError):
                chrome_proc.kill()
                chrome_proc.wait()
            time.sleep(0.5)
        # If Chrome failed to start, the proxy extension temp dir and the
        # user data dir were already created but will never be cleaned up by
        # driver.quit(). Remove them now.
        if proxy_ext_dir and os.path.isdir(proxy_ext_dir):
            shutil.rmtree(proxy_ext_dir, ignore_errors=True)
        if user_data_dir and os.path.isdir(user_data_dir):
            shutil.rmtree(user_data_dir, ignore_errors=True)
        raise

    _finalize_new_driver(driver, proxy, custom_chromium, driver_exe_path, effective_stealth_mode, profile)

    return driver


def get_chrome_exe_path() -> str | None:
    global CHROME_EXE_PATH
    if CHROME_EXE_PATH is not None:
        return CHROME_EXE_PATH
    # linux pyinstaller bundle
    chrome_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chrome", "chrome")
    if os.path.exists(chrome_path):
        if not os.access(chrome_path, os.X_OK):
            raise RuntimeError(f'Chrome binary "{chrome_path}" is not executable. Please, extract the archive with "tar xzf <file.tar.gz>".')
        CHROME_EXE_PATH = chrome_path
        return CHROME_EXE_PATH
    # windows pyinstaller bundle
    chrome_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chrome", "chrome.exe")
    if os.path.exists(chrome_path):
        CHROME_EXE_PATH = chrome_path
        return CHROME_EXE_PATH
    # system
    CHROME_EXE_PATH = uc.find_chrome_executable()
    return CHROME_EXE_PATH


def _get_chrome_complete_version() -> str:
    """Fetch the raw Chrome version string (Windows or Linux)."""
    if os.name == "nt":
        try:
            return extract_version_nt_executable(get_chrome_exe_path())
        except Exception:  # noqa: BLE001
            try:
                return extract_version_nt_registry()
            except Exception:  # noqa: BLE001
                return extract_version_nt_folder()
    else:
        chrome_path = get_chrome_exe_path()
        if chrome_path is None:
            return ""
        process = subprocess.run(
            [chrome_path, "--version"],
            capture_output=True,
            check=True,
            env=_build_chrome_env(),
            text=True,
        )
        return process.stdout


def get_chrome_major_version() -> str:
    global CHROME_MAJOR_VERSION
    if CHROME_MAJOR_VERSION is not None:
        return CHROME_MAJOR_VERSION

    complete_version = _get_chrome_complete_version()
    result = complete_version.split(".")[0].split(" ")[-1]
    CHROME_MAJOR_VERSION = result
    return result


def get_chrome_full_version() -> str:
    global CHROME_FULL_VERSION
    if CHROME_FULL_VERSION is not None:
        return CHROME_FULL_VERSION

    complete_version = _get_chrome_complete_version()
    match = re.search(r"(\d+\.\d+\.\d+\.\d+)", complete_version)
    result = match.group(1) if match else ""
    CHROME_FULL_VERSION = result
    return result


def extract_version_nt_executable(exe_path: str) -> str:
    if pefile is None:
        raise RuntimeError("pefile is required to extract version from Windows executables")
    pe = pefile.PE(exe_path, fast_load=True)
    pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
    return pe.FileInfo[0][0].StringTable[0].entries[b"FileVersion"].decode("utf-8")


def extract_version_nt_registry() -> str:
    stream = os.popen('reg query "HKLM\\SOFTWARE\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Google Chrome"')
    output = stream.read()
    google_version = ""
    for letter in output[output.rindex("DisplayVersion    REG_SZ") + 24 :]:
        if letter != "\n":
            google_version += letter
        else:
            break
    return google_version.strip()


def extract_version_nt_folder() -> str:
    # Check if the Chrome folder exists in the x32 or x64 Program Files folders.
    for i in range(2):
        path = "C:\\Program Files" + (" (x86)" if i else "") + "\\Google\\Chrome\\Application"
        if os.path.isdir(path):
            paths = [f.path for f in os.scandir(path) if f.is_dir()]
            for path in paths:
                filename = os.path.basename(path)
                pattern = r"\d+\.\d+\.\d+\.\d+"
                match = re.search(pattern, filename)
                if match and match.group():
                    # Found a Chrome version.
                    return match.group(0)
    return ""


_NAVIGATION_RACE_MARKERS = (
    # Selenium/ChromeDriver
    "no such execution context",
    "aborted by navigation",
    # Playwright-family (Camoufox, Playwright): "Execution context was
    # destroyed, most likely because of a navigation"
    "execution context was destroyed",
)


def _is_navigation_race_error(exc: BaseException) -> bool:
    """True for the transient JS-context teardown errors every driver family
    emits when an eval races an in-flight navigation."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _NAVIGATION_RACE_MARKERS)


def wait_for_page_stable(driver: WebDriver | BrowserContext, timeout: float = 15.0, poll: float = 0.5) -> None:
    """Wait until document.readyState is 'complete' and the execution context is stable.

    After a navigation triggered by a challenge resolver the new page may not be
    ready to receive JavaScript calls for several seconds.  Plain retries on
    individual driver reads burn time waiting for ChromeDriver's own command
    timeout (~2-3 s per attempt).  This function uses a tight poll loop so we
    detect readiness as soon as it becomes available.
    """
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        try:
            state = driver.execute_script("return document.readyState")
            if state == "complete":
                return
        except Exception as exc:
            if not _is_navigation_race_error(exc):
                raise
        _time.sleep(poll)
    logger.debug("wait_for_page_stable: timed out after %.0fs, proceeding anyway", timeout)


def retry_driver_read(read_fn, retries: int = 10, delay: float = 0.5):
    """Retry a driver property read that may transiently fail during navigation."""
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            result = read_fn()
            if attempt > 1:
                logger.debug("Driver read succeeded after %d retries", attempt - 1)
            return result
        except Exception as exc:
            if _is_navigation_race_error(exc):
                logger.debug("Driver read failed transiently (%s), retry %d/%d", exc, attempt, retries)
                last_exc = exc
                time.sleep(delay)
                continue
            raise
    if last_exc is None:
        raise RuntimeError("retry_driver_read exhausted retries without a captured exception")
    raise last_exc


def _fetch_user_agent(driver: WebDriver | BrowserContext) -> str:
    """Execute JS to get navigator.userAgent and validate it."""
    user_agent_value = driver.execute_script("return navigator.userAgent")
    if not isinstance(user_agent_value, str):
        raise TypeError("Error getting browser User-Agent. The returned value is not a string.")
    return user_agent_value


def get_user_agent(driver=None) -> str:
    global USER_AGENT
    if driver is not None:
        try:
            return re.sub("HEADLESS", "", _fetch_user_agent(driver), flags=re.IGNORECASE)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("Error getting browser User-Agent. " + str(e))

    if USER_AGENT is not None:
        return USER_AGENT

    try:
        if driver is None:
            driver = get_webdriver()
        raw_ua = _fetch_user_agent(driver)
        # Fix for Chrome 117 | https://github.com/FlareSolverr/FlareSolverr/issues/910
        USER_AGENT = re.sub("HEADLESS", "", raw_ua, flags=re.IGNORECASE)
        # Replace reduced version (e.g. Chrome/148.0.0.0) with the full binary version
        full_version = get_chrome_full_version()
        if full_version:
            USER_AGENT = re.sub(r"Chrome/(\d+)\.0\.0\.0", f"Chrome/{full_version}", USER_AGENT)
        assert USER_AGENT is not None
        return USER_AGENT
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("Error getting browser User-Agent. " + str(e))
    finally:
        if driver is not None:
            if PLATFORM_VERSION == "nt":
                driver.close()
            driver.quit()


def start_xvfb_display() -> None:
    global XVFB_DISPLAY
    if XVFB_DISPLAY is None:
        if Xvfb is None:
            raise RuntimeError("xvfbwrapper is required to start a virtual display")
        # The virtual display is a process-wide singleton shared by all
        # sessions, so it cannot follow per-launch profiles; the profile
        # dimensions are only the defaults and explicit env wins. Pinning
        # STEALTH_PROFILE_SEED keeps headed mode deterministic.
        xvfb_profile, _ = resolve_stealth_profile()
        width = int(os.environ.get("XVFB_WIDTH", str(xvfb_profile.width)))
        height = int(os.environ.get("XVFB_HEIGHT", str(xvfb_profile.height)))
        colordepth = int(os.environ.get("XVFB_COLORDEPTH", "24"))
        XVFB_DISPLAY = Xvfb(width=width, height=height, colordepth=colordepth)
        XVFB_DISPLAY.start()


def object_to_dict(_object: Any) -> dict[str, Any]:
    json_dict = json.loads(json.dumps(_object, default=lambda o: o.__dict__))
    # remove hidden fields
    return {k: v for k, v in json_dict.items() if not k.startswith("__")}


def _random_delay(min_sec: float, max_sec: float) -> float:
    """Generate a random delay with slight gaussian distribution for natural feel."""
    mean = (min_sec + max_sec) / 2
    std_dev = (max_sec - min_sec) / 6
    delay = random.gauss(mean, std_dev)
    return max(min_sec, min(max_sec, delay))


def _generate_bezier_curve(
    start: tuple[float, float], end: tuple[float, float], control_points: int = 1, num_steps: int | None = None
) -> list[tuple[float, float]]:
    """Generate points along a bezier curve for natural mouse movement."""
    points = [start]

    for i in range(control_points):
        t = (i + 1) / (control_points + 1)
        base_x = start[0] + (end[0] - start[0]) * t
        base_y = start[1] + (end[1] - start[1]) * t
        deviation = max(abs(end[0] - start[0]), abs(end[1] - start[1])) * random.uniform(0.1, 0.3)  # nosec B311
        ctrl_x = base_x + deviation * random.gauss(0, 0.5)
        ctrl_y = base_y + deviation * random.gauss(0, 0.5)
        points.append((ctrl_x, ctrl_y))

    points.append(end)

    if num_steps is None:
        num_steps = random.randint(15, 25)  # nosec B311
    curve_points = []

    for t in [i / num_steps for i in range(num_steps + 1)]:
        temp_points = points.copy()
        while len(temp_points) > 1:
            new_points = []
            for j in range(len(temp_points) - 1):
                x = temp_points[j][0] + (temp_points[j + 1][0] - temp_points[j][0]) * t
                y = temp_points[j][1] + (temp_points[j + 1][1] - temp_points[j][1]) * t
                new_points.append((x, y))
            temp_points = new_points
        curve_points.append(temp_points[0])

    return curve_points


_ELEMENT_RECT_SCRIPT = "const r = arguments[0].getBoundingClientRect();return {x: r.x, y: r.y, width: r.width, height: r.height};"


def _scroll_element_into_view_stable(driver: BrowserContext, element, timeout: float = 3.0) -> dict[str, Any]:
    """Scroll an element into view and return its viewport rect once it stops moving.

    Pages with CSS `scroll-behavior: smooth` animate scrollIntoView
    asynchronously, so a getBoundingClientRect read immediately after the call
    returns a mid-animation position. `behavior: 'instant'` overrides the CSS
    where supported; the stability poll covers both smooth-scroll leftovers and
    lazy-load layout shift. Returns the element's bounding client rect.
    """
    driver.execute_script(
        "arguments[0].scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});",
        element,
    )
    deadline = time.monotonic() + timeout
    last_rect: dict[str, Any] | None = None
    stable_samples = 0
    while time.monotonic() < deadline:
        rect: dict[str, Any] = driver.execute_script(_ELEMENT_RECT_SCRIPT, element)
        if last_rect is not None and abs(rect["x"] - last_rect["x"]) < 0.5 and abs(rect["y"] - last_rect["y"]) < 0.5:
            stable_samples += 1
            if stable_samples >= 2:
                return rect
        else:
            stable_samples = 0
        last_rect = rect
        time.sleep(0.05)
    return last_rect if last_rect is not None else driver.execute_script(_ELEMENT_RECT_SCRIPT, element)


def _human_like_click(driver: BrowserContext, element) -> None:
    """Perform a human-like mouse movement and click with bezier curves and randomness."""
    # Scroll into view first - element.location is document-space, but
    # ActionChains targets are viewport-space, so the geometry below must
    # be measured after scrolling settles via getBoundingClientRect.
    rect = _scroll_element_into_view_stable(driver, element)
    size = {"width": rect["width"], "height": rect["height"]}
    element_center_x = rect["x"] + rect["width"] / 2
    element_center_y = rect["y"] + rect["height"] / 2

    offset_x = random.gauss(0, size["width"] / 8)
    offset_y = random.gauss(0, size["height"] / 8)
    # The click target must stay inside the element rectangle: a gaussian
    # offset can otherwise drift outside small edge elements, and ChromeDriver
    # rejects chains whose targets leave the viewport for elements at the edge.
    target_x = min(max(element_center_x + offset_x, rect["x"]), rect["x"] + max(rect["width"] - 1.0, 0.0))
    target_y = min(max(element_center_y + offset_y, rect["y"]), rect["y"] + max(rect["height"] - 1.0, 0.0))

    viewport_width = driver.execute_script("return window.innerWidth")
    viewport_height = driver.execute_script("return window.innerHeight")

    # Pointer continuity: a real mouse stays where the last interaction left it
    # (across navigations too), so resume from the stashed position when it is
    # inside the viewport. Only the very first interaction starts at an edge.
    # Besides being more realistic, consecutive clicks (e.g. form fills) move
    # short distances instead of crossing the whole viewport every time.
    stashed = getattr(driver, "_flaresolverr_mouse_pos", None)
    if stashed is not None and 0 <= stashed[0] <= viewport_width and 0 <= stashed[1] <= viewport_height:
        start_x = stashed[0] + random.gauss(0, 1.5)  # nosec B311
        start_y = stashed[1] + random.gauss(0, 1.5)  # nosec B311
    else:
        start_edge = random.choice(["top", "bottom", "left", "right"])  # nosec B311
        if start_edge == "top":
            start_x = random.uniform(0, viewport_width)  # nosec B311
            start_y = random.uniform(0, 100)  # nosec B311
        elif start_edge == "bottom":
            start_x = random.uniform(0, viewport_width)  # nosec B311
            start_y = random.uniform(viewport_height - 100, viewport_height)  # nosec B311
        elif start_edge == "left":
            start_x = random.uniform(0, 100)  # nosec B311
            start_y = random.uniform(0, viewport_height)  # nosec B311
        else:
            start_x = random.uniform(viewport_width - 100, viewport_width)  # nosec B311
            start_y = random.uniform(0, viewport_height)  # nosec B311

    # Step count scales with distance: a 100px hop between form fields does not
    # produce the 15-25 segments of a cross-viewport move on a real mouse.
    distance = math.hypot(target_x - start_x, target_y - start_y)
    num_steps = max(6, min(25, int(distance / 40) + random.randint(-2, 2)))  # nosec B311
    points = _generate_bezier_curve(
        (start_x, start_y),
        (target_x, target_y),
        control_points=random.randint(1, 2),  # nosec B311
        num_steps=num_steps,
    )

    # Human hand micro-tremor: real pointer paths deviate ~1px from their local
    # moving average. A mathematically clean bezier reports tremor ~0.05-0.15,
    # which behavior-scored captchas read as synthetic injection.
    points = [
        (x + random.gauss(0, 1.2), y + random.gauss(0, 1.2))
        for x, y in points  # nosec B311
    ]

    # Overshoot and correct: humans routinely pass small targets before settling
    # back onto them. The exit-and-reenter of the target rect is counted as a
    # correction, a strong independent human marker.
    approach_dx = target_x - start_x
    approach_dy = target_y - start_y
    approach_len = math.hypot(approach_dx, approach_dy) or 1.0
    overshoot_dist = min(20.0, math.hypot(size["width"], size["height"]) / 2 + random.uniform(3, 9))  # nosec B311
    overshoot_x = target_x + approach_dx / approach_len * overshoot_dist + random.gauss(0, 1)  # nosec B311
    overshoot_y = target_y + approach_dy / approach_len * overshoot_dist + random.gauss(0, 1)  # nosec B311
    points.append((overshoot_x, overshoot_y))
    points.append((overshoot_x + (target_x - overshoot_x) * 0.5, overshoot_y + (target_y - overshoot_y) * 0.5))

    # Hover: a few micro-adjustments inside the target before the press.
    for _ in range(random.randint(1, 3)):  # nosec B311
        points.append(
            (
                target_x + random.uniform(-size["width"] / 4, size["width"] / 4),  # nosec B311
                target_y + random.uniform(-size["height"] / 4, size["height"] / 4),  # nosec B311
            )
        )
    points.append((target_x, target_y))

    actions = driver.action_chain()
    first_x, first_y = points[0]
    anchor_dx = round(first_x - element_center_x)
    anchor_dy = round(first_y - element_center_y)
    # Clamp offsets so the initial position stays within viewport bounds. The
    # bounds are asymmetric: the anchor may move further toward the far edge
    # than the near one. If the element center itself is outside the viewport
    # (unreachable after scroll-settle) the interval is empty and the anchor is
    # left unclamped rather than clamped into an inverted range.
    lo_dx = -element_center_x
    hi_dx = viewport_width - 1.0 - element_center_x
    if lo_dx <= hi_dx:
        anchor_dx = max(int(lo_dx), min(int(hi_dx), anchor_dx))
    lo_dy = -element_center_y
    hi_dy = viewport_height - 1.0 - element_center_y
    if lo_dy <= hi_dy:
        anchor_dy = max(int(lo_dy), min(int(hi_dy), anchor_dy))
    actions.move_to_element_with_offset(element, anchor_dx, anchor_dy)
    actions.pause(_random_delay(0.02, 0.06))

    actual_x = round(element_center_x) + anchor_dx
    actual_y = round(element_center_y) + anchor_dy
    prev_x = float(actual_x)
    prev_y = float(actual_y)
    acc_x = 0.0
    acc_y = 0.0

    # Every absolute point is clamped into the viewport before conversion to
    # relative movement, and each step derives from the previously clamped
    # point - tremor, overshoot and hover micro-adjustments can all leave the
    # viewport for elements near an edge, and a single out-of-bounds move makes
    # ChromeDriver reject the whole chain. Clamping slides the trajectory along
    # the viewport edge instead, preserving the human-like shape inside.
    max_x = max(viewport_width - 1.0, 0.0)
    max_y = max(viewport_height - 1.0, 0.0)
    for i, (x, y) in enumerate(points[1:], start=1):
        cx = min(max(x, 0.0), max_x)
        cy = min(max(y, 0.0), max_y)
        desired_dx = (cx - prev_x) + acc_x
        desired_dy = (cy - prev_y) + acc_y
        int_dx = round(desired_dx)
        int_dy = round(desired_dy)
        acc_x = desired_dx - int_dx
        acc_y = desired_dy - int_dy
        actions.move_by_offset(int_dx, int_dy)
        actual_x += int_dx
        actual_y += int_dy
        prev_x, prev_y = cx, cy

        # Humans decelerate into the target: pauses grow along the approach.
        progress = i / len(points)
        delay = 0.012 + 0.045 * (progress**2)
        actions.pause(delay)

    # The correction converges to the viewport-clamped target the path ended
    # at - the element rect itself can extend past the viewport edge for
    # oversized elements, so the raw target is not authoritative here.
    target_int_x = round(min(max(target_x, 0.0), max_x))
    target_int_y = round(min(max(target_y, 0.0), max_y))
    if actual_x != target_int_x or actual_y != target_int_y:
        fix_dx = target_int_x - actual_x
        fix_dy = target_int_y - actual_y
        actions.move_by_offset(fix_dx, fix_dy)
        actual_x = target_int_x
        actual_y = target_int_y

    actions.pause(_random_delay(0.15, 0.45))
    actions.click_and_hold()
    # The press wiggle must stay inside the viewport too - the clamped target
    # can sit at the viewport edge where even a +-1px wiggle is out of bounds.
    wig_dx = int(random.gauss(0, 1))  # nosec B311
    wig_dy = int(random.gauss(0, 1))  # nosec B311
    wig_dx = int(min(max(actual_x + wig_dx, 0), max_x)) - actual_x
    wig_dy = int(min(max(actual_y + wig_dy, 0), max_y)) - actual_y
    actions.move_by_offset(wig_dx, wig_dy)
    actual_x += wig_dx
    actual_y += wig_dy
    actions.pause(_random_delay(0.03, 0.08))
    actions.release()

    actions.perform()

    # Stash the landing position so the next click resumes from here (see the
    # pointer-continuity note above). The press wiggle shifts the pointer by up
    # to a few px; that drift is part of the recorded position.
    driver._flaresolverr_mouse_pos = (actual_x, actual_y)  # pyright: ignore[reportAttributeAccessIssue]
