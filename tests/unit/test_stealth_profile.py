"""Unit tests for the coherent hardware/OS identity profiles (issue #196)."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from flaresolverr.stealth_profile import (  # noqa: E402
    DEFAULT_PROFILE,
    PROFILE_POOL,
    PROFILE_WEIGHTS,
    SEED_MAX,
    StealthProfile,
    cityhash64_libcxx,
    parse_seed,
    resolve_stealth_profile,
    seed_derived_quota_bytes,
    select_profile,
)


class TestProfilePool:
    def test_weights_sum_to_100(self):
        assert sum(PROFILE_WEIGHTS) == 100
        assert len(PROFILE_POOL) == len(PROFILE_WEIGHTS)

    def test_pool_size_in_planned_range(self):
        assert 8 <= len(PROFILE_POOL) <= 12

    def test_names_unique(self):
        names = [p.name for p in PROFILE_POOL]
        assert len(names) == len(set(names))

    def test_1080p_dominates(self):
        weight_1080p = sum(w for p, w in zip(PROFILE_POOL, PROFILE_WEIGHTS) if (p.width, p.height) == (1920, 1080))
        assert 45 <= weight_1080p <= 65

    @pytest.mark.parametrize("profile", PROFILE_POOL, ids=lambda p: p.name)
    def test_coherence_invariants(self, profile):
        # work area never exceeds the physical screen
        assert profile.avail_height <= profile.height
        assert profile.avail_width <= profile.width
        # inner-fit: the work-area-sized window fits inside the screen
        assert profile.avail_height >= 600
        # panel deduction only reduces height
        assert profile.avail_height == profile.height - profile.panel_height
        # deviceMemory coherence: every profile carries >= 8 GiB so the
        # natural capped browser value (8) is the coherent one
        assert profile.ram_gb >= 8
        assert profile.color_depth == 24

    def test_panel_variety(self):
        panels = {p.panel_height for p in PROFILE_POOL}
        assert 0 in panels  # panel-less setups exist
        assert len(panels) >= 3  # but paneled desktops dominate the pool

    def test_core_variety(self):
        cores = {p.cores for p in PROFILE_POOL}
        assert cores >= {4, 8, 12, 16}

    def test_mouse_poll_rate_variety(self):
        rates = {p.name: p.mouse_poll_hz for p in PROFILE_POOL}
        assert set(rates.values()) == {125, 250, 500, 1000}
        assert rates["desktop-1080p-gnome-alt"] == 250
        assert rates["desktop-1080p-kde"] == 250
        assert rates["desktop-1440p-tiling"] == 500
        assert rates["desktop-1440p-kde"] == 1000
        # commodity 125Hz mice remain the modal profile class
        assert sum(rate == 125 for rate in rates.values()) >= len(rates) // 2

    def test_resolution_variety(self):
        resolutions = {(p.width, p.height) for p in PROFILE_POOL}
        assert (1920, 1080) in resolutions
        assert (1366, 768) in resolutions
        assert len(resolutions) >= 5

    def test_default_profile_matches_legacy_behavior(self):
        # 1920x1080 with no panel deduction reproduces the long-standing
        # hardcoded geometry for code paths without a selected profile.
        assert (DEFAULT_PROFILE.width, DEFAULT_PROFILE.height) == (1920, 1080)
        assert DEFAULT_PROFILE.panel_height == 0
        assert DEFAULT_PROFILE.avail_height == 1080


class TestProfileValidation:
    def test_cores_floor(self):
        with pytest.raises(ValueError, match="cores"):
            StealthProfile("bad", 1920, 1080, panel_height=0, cores=1, ram_gb=8)

    def test_avail_height_floor(self):
        with pytest.raises(ValueError, match="height - panel_height"):
            StealthProfile("bad", 1920, 700, panel_height=200, cores=8, ram_gb=8)

    def test_width_floor(self):
        with pytest.raises(ValueError, match="width"):
            StealthProfile("bad", 800, 1080, panel_height=0, cores=8, ram_gb=8)

    def test_panel_out_of_range(self):
        with pytest.raises(ValueError, match="panel_height"):
            StealthProfile("bad", 1920, 1080, panel_height=1080, cores=8, ram_gb=8)

    def test_mouse_poll_rate_allowed_values(self):
        with pytest.raises(ValueError, match="mouse_poll_hz"):
            StealthProfile("bad", 1920, 1080, panel_height=0, cores=8, ram_gb=8, mouse_poll_hz=333)


class TestSeedParsing:
    def test_valid_five_digit(self):
        assert parse_seed("12345") == 12345

    def test_valid_uint64_max(self):
        assert parse_seed(str(SEED_MAX)) == SEED_MAX

    def test_zero_valid(self):
        assert parse_seed("0") == 0

    def test_negative_rejected(self):
        assert parse_seed("-1") is None

    def test_overflow_rejected(self):
        assert parse_seed(str(SEED_MAX + 1)) is None

    def test_non_numeric_rejected(self):
        assert parse_seed("abc") is None
        assert parse_seed("") is None
        assert parse_seed("12.5") is None

    def test_whitespace_tolerated(self):
        assert parse_seed("  12345  ") == 12345


class TestSelectProfile:
    def test_deterministic_per_seed(self):
        assert select_profile(12345) is select_profile(12345)

    def test_returns_pool_member(self):
        for seed in (0, 1, 12345, 54321, SEED_MAX):
            assert select_profile(seed) in PROFILE_POOL

    def test_distribution_covers_pool(self):
        # across many seeds every pool entry must be reachable
        seen = {select_profile(s).name for s in range(10000, 12000)}
        assert seen == {p.name for p in PROFILE_POOL}

    def test_distribution_weights_plausible(self):
        from collections import Counter

        counts = Counter(select_profile(s).name for s in range(10000, 14000))
        total = sum(counts.values())
        for profile, weight in zip(PROFILE_POOL, PROFILE_WEIGHTS):
            share = counts[profile.name] / total * 100
            # generous tolerance: within half/double of the nominal weight
            assert weight / 2 <= share <= weight * 2, f"{profile.name}: {share:.1f}% vs nominal {weight}%"


class TestResolveStealthProfile:
    def test_explicit_seed_argument_wins(self, monkeypatch):
        monkeypatch.setenv("STEALTH_PROFILE_SEED", "54321")
        profile, seed = resolve_stealth_profile(seed=12345)
        assert seed == 12345
        assert profile == select_profile(12345)

    def test_env_seed_used(self, monkeypatch):
        monkeypatch.setenv("STEALTH_PROFILE_SEED", "54321")
        profile, seed = resolve_stealth_profile()
        assert seed == 54321
        assert profile == select_profile(54321)

    def test_invalid_env_falls_back_to_random(self, monkeypatch):
        monkeypatch.setenv("STEALTH_PROFILE_SEED", "not-a-seed")
        _, seed = resolve_stealth_profile()
        assert isinstance(seed, int)
        assert 0 <= seed <= SEED_MAX

    def test_negative_env_falls_back_to_random(self, monkeypatch):
        monkeypatch.setenv("STEALTH_PROFILE_SEED", "-100")
        _, seed = resolve_stealth_profile()
        assert seed >= 0

    def test_random_when_unset(self, monkeypatch):
        monkeypatch.delenv("STEALTH_PROFILE_SEED", raising=False)
        _, seed = resolve_stealth_profile()
        assert isinstance(seed, int)
        assert 0 <= seed <= SEED_MAX

    def test_random_seeds_vary(self, monkeypatch):
        monkeypatch.delenv("STEALTH_PROFILE_SEED", raising=False)
        seeds = {resolve_stealth_profile()[1] for _ in range(20)}
        # astronomically unlikely to collide 20 times in the uint64 range
        assert len(seeds) == 20

    def test_profile_matches_seed(self, monkeypatch):
        monkeypatch.delenv("STEALTH_PROFILE_SEED", raising=False)
        profile, seed = resolve_stealth_profile()
        assert profile == select_profile(seed)


class TestCityHash64Reference:
    """The Python implementation mirrors the C++ side compiled into the
    custom binary; these vectors pin byte-exact agreement with the reference
    binary's quota derivation."""

    def test_reference_vector_seed_12345(self):
        assert seed_derived_quota_bytes(12345) == 527953376

    def test_reference_vector_seed_54321(self):
        assert seed_derived_quota_bytes(54321) == 594197555

    def test_quota_in_reference_range(self):
        for seed in (0, 7, 42, 999, 9999, 10000, 99999, SEED_MAX):
            quota = seed_derived_quota_bytes(seed)
            assert 419430400 <= quota < 419430400 + 209715200

    def test_quota_not_mib_aligned(self):
        # byte-exact non-round values are the point: real disk-derived
        # quotas are not MiB multiples either
        assert seed_derived_quota_bytes(12345) % (1 << 20) != 0

    def test_deterministic_repeat(self):
        assert seed_derived_quota_bytes(12345) == seed_derived_quota_bytes(12345)

    def test_city64_short_inputs(self):
        # exercise len 13-16 inputs (short seeds) without crashing and
        # deterministically
        for seed in (0, 1, 9999):
            a = cityhash64_libcxx(str(seed).encode() + b"storagequota")
            b = cityhash64_libcxx(str(seed).encode() + b"storagequota")
            assert a == b

    # Oracle vectors generated from a standalone build of the verbatim
    # libc++ source (llvm-project libcxx release/21.x, ABI version 2 - the
    # configuration chromium selects). The oracle itself was validated
    # byte-exact against the reference binary on the quota, rect-shift and
    # measureText surfaces before vector generation.
    ORACLE_VECTORS = [
        ("12345_pos", 0xA92B153FC1216D62),
        ("54321_pos", 0xB4965E8719F44700),
        ("5_pos", 0x2BD55EDD30C57F8D),
        ("7audio", 0x741559833C5EBBEA),
        ("12345audio", 0x2E222137731F0D43),
        ("12345clientrects_noise_x", 0x363BE18E2CEE3DB5),
    ]

    # (input_hex, expected_hash) covering every length class boundary
    ORACLE_LEN_VECTORS = [
        ("", 0x9AE16A3B2F90404F),
        ("75", 0x3209EB3876215D43),
        ("6461", 0x3C16D437676D6DD0),
        ("786968", 0xAE743106C4BEEB63),
        ("68657864", 0x8FDFDFD4F24BFD0F),
        ("7678726373", 0xC75485797E872BBE),
        ("71746172677775", 0x3B56EEC943EF8BE2),
        ("77726e686f73697a", 0xF2B879DDA2E66355),
        ("61797a66776e6b6965", 0x4C97A685075933DF),
        ("6975777268766b79796268627a6b6d", 0x423EE75EB0411A8E),
        ("69636773776b6775706d756f65696568", 0x458A55E64C23908F),
        ("7872726978736e736d6c68657170637962", 0x862A4818DD1B7551),
        ("69767067726578737370687a707a6e676464766e6c6e6e6f", 0x3676F042B5AE7087),
        ("7170696263756e6962616b7965756966786f72776e72616463776572626c73", 0x9FBBA6E1E9329DCE),
        ("72656e65626a6c7a626c67766876646c79726e74786568667a7a666e6166786b", 0x2526E5F5ADE11A4B),
        ("7a6e7a76787a6869667a77646d627068676f6c6a7a68686176676d6b696379696c", 0xC29339B24C042D27),
        ("616c6a796d6e727878727a74687068696e70616d6b76767a6d78666f657472616d7373766163756e", 0xB9ED1BF31468D551),
        ("746f776c636e64686e736d71636d6a786b686b796663717564717167796c6c787565686465696766746579797563667975706f797379736f76737575746b75", 0x5C79D05A5291DA67),
        (
            "6b656f63706f756a7a6973626c71636a6f6f62626c6a6375637474716d6f73727a78626f7a7375676b74707165626f647a6b77637175666268776f6f71717466",
            0xDB85A3109065D65E,
        ),
        (
            "6c6c6a6d6e796b7674627a75756b636b6472766d6a69787674656b637376656c6a7577766d657477636a726d757a6b6576777876716375766e716c616c6a66676b",
            0x0B0633AAD58B3AD7,
        ),
        (
            "6e636e7466726a6b64636b766a6a6f74776e66776f6c6f62786c746e69757a626376756d6c717a787666616574767a6f6265636879756c6c6d73627465766f6c6c6f79637365716c6d6b7569686461786670716d7264697969776f67746a777067646563",
            0x6D18271F30B83E68,
        ),
        (
            "6f66776f637a766b766c776372726a6a6677777775667a6c716864677a65687a70616c72736c6f7a72657463636a6d777870716e796e7363656b75636f6f76716c65797275736679656e71626471656a66666b77686c716a63696775726965756a74726371756673736566767478746b736261636275797369756779736e7475",
            0xCE1C568374011C7B,
        ),
    ]

    def test_oracle_realistic_vectors(self):
        for text, expected in self.ORACLE_VECTORS:
            assert cityhash64_libcxx(text.encode()) == expected, text

    def test_oracle_length_class_vectors(self):
        for input_hex, expected in self.ORACLE_LEN_VECTORS:
            data = bytes.fromhex(input_hex)
            assert cityhash64_libcxx(data) == expected, f"len {len(data)}"

    def test_city64_len_33_to_64_inputs_accepted(self):
        # uint64 max = 20 digits + 19-byte measureText salt = 39 bytes,
        # squarely in the len 33-64 class - must not raise
        digest = cityhash64_libcxx(b"18446744073709551615clientrects_noise_x")
        assert isinstance(digest, int)

    def test_max_length_input_accepted(self):
        # uint64 max = 20 digits + 12-byte salt = exactly 32 bytes
        seed_derived_quota_bytes(SEED_MAX)


class TestUtilsIntegration:
    """The launch-args assembly consumes the profile/seed correctly."""

    @pytest.fixture()
    def utils(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
        import flaresolverr.utils as utils_module

        return utils_module

    def test_window_size_uses_work_area(self, utils):
        profile = StealthProfile("test", 1920, 1080, panel_height=28, cores=8, ram_gb=16)
        options = utils._build_chrome_options("off", profile=profile)
        assert "--window-size=1920,1052" in options.arguments

    def test_window_size_panelless(self, utils):
        profile = StealthProfile("test", 1366, 768, panel_height=0, cores=4, ram_gb=8)
        options = utils._build_chrome_options("off", profile=profile)
        assert "--window-size=1366,768" in options.arguments

    def test_window_size_default_fallback(self, utils):
        options = utils._build_chrome_options("off")
        assert "--window-size=1920,1080" in options.arguments

    def test_seed_switch_passed(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": []})
        profile = StealthProfile("test", 1920, 1080, panel_height=0, cores=8, ram_gb=16)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert "--stealth-profile-seed=12345" in options.arguments

    def test_seed_switch_omittable(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": []})
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-profile-seed")
        profile = StealthProfile("test", 1920, 1080, panel_height=0, cores=8, ram_gb=16)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert "--stealth-profile-seed=12345" not in options.arguments

    def test_mouse_poll_rate_switch_passed_with_coalescing(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": ["input-coalescing", "native-ua"]})
        monkeypatch.setenv("STEALTH_INPUT_COALESCING", "1")
        profile = StealthProfile("test", 1920, 1080, panel_height=0, cores=8, ram_gb=16, mouse_poll_hz=500)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert "--stealth-input-coalescing" in options.arguments
        assert "--stealth-mouse-poll-rate=500" in options.arguments

    def test_mouse_poll_rate_switch_requires_coalescing_optin(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": ["input-coalescing", "native-ua"]})
        monkeypatch.delenv("STEALTH_INPUT_COALESCING", raising=False)
        profile = StealthProfile("test", 1920, 1080, panel_height=0, cores=8, ram_gb=16, mouse_poll_hz=1000)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert not [a for a in options.arguments if a.startswith("--stealth-mouse-poll-rate")]

    def test_avail_switch_manifest_gated(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": []})
        profile = StealthProfile("test", 1920, 1080, panel_height=28, cores=8, ram_gb=16)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert not [a for a in options.arguments if a.startswith("--stealth-screen-avail-size")]

    def test_avail_switch_passed_with_manifest(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": ["screen-avail"]})
        profile = StealthProfile("test", 1920, 1080, panel_height=28, cores=8, ram_gb=16)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert "--stealth-screen-avail-size=1920,1052" in options.arguments

    def test_device_memory_switch_passed_with_manifest(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": ["screen-avail"]})
        profile = StealthProfile("test", 1366, 768, panel_height=28, cores=4, ram_gb=8)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert "--stealth-device-memory=8" in options.arguments

    def test_device_memory_reflects_profile_ram(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": ["screen-avail"]})
        profile = StealthProfile("test", 2560, 1440, panel_height=32, cores=12, ram_gb=32)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert "--stealth-device-memory=32" in options.arguments

    def test_avail_switch_omittable(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: True)
        monkeypatch.setattr(utils, "_get_custom_chromium_manifest", lambda: {"patches": ["screen-avail"]})
        monkeypatch.setenv("STEALTH_OMIT_FLAGS", "stealth-screen-avail-size,stealth-device-memory")
        profile = StealthProfile("test", 1920, 1080, panel_height=28, cores=8, ram_gb=16)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert not [a for a in options.arguments if a.startswith("--stealth-screen-avail-size")]
        assert not [a for a in options.arguments if a.startswith("--stealth-device-memory")]

    def test_stock_chromium_gets_no_stealth_switches(self, utils, monkeypatch):
        monkeypatch.setattr(utils, "_is_custom_chromium", lambda: False)
        profile = StealthProfile("test", 1920, 1080, panel_height=28, cores=8, ram_gb=16)
        options = utils._build_chrome_options("standard", profile=profile, seed=12345)
        assert not [a for a in options.arguments if a.startswith("--stealth-")]
        # but geometry config channels still apply to stock chromium
        assert "--window-size=1920,1052" in options.arguments


class TestAvailOrigin:
    def test_gnome_profiles_have_top_panel_origin(self):
        from flaresolverr.stealth_profile import PROFILE_POOL

        for p in PROFILE_POOL:
            if "gnome" in p.name:
                assert p.avail_top == p.panel_height, p.name

    def test_kde_and_tiling_have_zero_origin(self):
        from flaresolverr.stealth_profile import PROFILE_POOL

        for p in PROFILE_POOL:
            if "gnome" not in p.name:
                assert p.avail_top == 0, p.name

    def test_avail_origin_inside_screen(self):
        from flaresolverr.stealth_profile import PROFILE_POOL

        for p in PROFILE_POOL:
            assert 0 <= p.avail_top < p.height
            assert p.avail_top + p.avail_height <= p.height

    def test_browser_ui_constant(self):
        # measured on stock Chrome in the issue #200 audit: the deduction is
        # exactly 87px in both maximized and ordinary windows
        from flaresolverr.stealth_profile import BROWSER_UI_HEIGHT_PX

        assert BROWSER_UI_HEIGHT_PX == 87
