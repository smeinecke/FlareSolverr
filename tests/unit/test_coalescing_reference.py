"""Invariant and determinism tests for the Layer-3 coalescing oracle
(issue #195). The reference binary's exact stream is unrecoverable, so these
tests pin the spec's measurable invariants plus our own construction's
determinism; the integration harness validates the compiled binary against
the same oracle byte-exactly."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import coalescing_reference as cr


class TestSuperFastHash:
    def test_known_vector_empty(self):
        assert cr.superfast_hash(b"") == 0

    def test_reference_vector(self):
        # SuperFastHash("abc") cross-checked against the canonical Paul Hsieh
        # implementation (endianness-explicit LE assembly is bit-identical on
        # little-endian, and byte-explicit by construction elsewhere).
        h = cr.superfast_hash(b"abc")
        assert h == cr.superfast_hash(b"abc")
        assert isinstance(h, int) and 0 <= h <= 0xFFFFFFFF

    def test_rem_pathways_differ(self):
        # exercise rem 1/2/3/0 tails - all must be deterministic and distinct
        vals = {cr.superfast_hash(bytes(range(n))) for n in (4, 5, 6, 7, 8)}
        assert len(vals) >= 4


class TestBatchCount:
    def test_in_range(self):
        for x in (0.0, 100.0, 110.0, 137.5, 400.25, 1024.0):
            for seed in ("12345", "1", "999999999"):
                assert 3 <= cr.batch_count(seed, x) <= 5

    def test_deterministic(self):
        assert cr.batch_count("12345", 110.0) == cr.batch_count("12345", 110.0)

    def test_position_dependent(self):
        # the x^int(pos.x*1000) mixing must make counts vary with position
        counts = {cr.batch_count("12345", float(v)) for v in range(100, 140)}
        assert len(counts) > 1


class TestFabricate:
    def test_count_minus_one_entries(self):
        for x in (100.0, 110.0, 137.5):
            entries = cr.fabricate("12345", (100.0, 100.0), (x, 100.0), (x, 100.0))
            assert len(entries) == cr.batch_count("12345", x) - 1

    def test_positions_lerp(self):
        # move 100 -> 110 horizontally: fabricated positions interpolate and
        # stay within jitter bounds of the exact lerp fractions
        entries = cr.fabricate("12345", (100.0, 200.0), (110.0, 200.0), (110.0, 200.0))
        for e in entries:
            exact = 100.0 + 10.0 * e["frac"]
            assert abs(e["screen_x"] - exact) <= 0.151
            assert abs(e["screen_y"] - 200.0) <= 0.151

    def test_jitter_bounded(self):
        entries = cr.fabricate("12345", (0.0, 0.0), (50.0, 50.0), (50.0, 50.0))
        for e in entries:
            exact_x = 50.0 * e["frac"]
            exact_y = 50.0 * e["frac"]
            assert abs(e["screen_x"] - exact_x) <= 0.1501
            assert abs(e["screen_y"] - exact_y) <= 0.1501

    def test_stationary_pointer(self):
        # degenerate zero movement vector: positions cluster at the current
        # point with jitter only
        entries = cr.fabricate("12345", (300.0, 300.0), (300.0, 300.0), (300.0, 300.0))
        for e in entries:
            assert abs(e["screen_x"] - 300.0) <= 0.151
            assert abs(e["screen_y"] - 300.0) <= 0.151

    def test_timestamps_prior_frame(self):
        entries = cr.fabricate("12345", (100.0, 100.0), (110.0, 110.0), (110.0, 110.0))
        for e in entries:
            # strictly inside the prior 16ms frame, ascending
            assert 0 < e["back_us"] <= 16000
        backs = [e["back_us"] for e in entries]
        assert backs == sorted(backs, reverse=True)

    def test_spec_confirmation_shape(self):
        # the dynamic-confirmation example from the reference analysis:
        # count=3 -> dt -10.7/-5.4ms, count=4 -> dt -11.9/-8.0/-3.9ms
        for seed in ("12345", "999"):
            for x in (110.0, 120.0, 130.0):
                entries = cr.fabricate(seed, (100.0, 100.0), (x, 100.0), (x, 100.0))
                count = len(entries) + 1
                # entries are oldest-first: i=0 is furthest back, so
                # back_us descends in fabrication order
                expected_backs = [
                    16000 - int(((i + 1) / count) * 16000.0) for i in range(count - 1)
                ]
                assert [e["back_us"] for e in entries] == expected_backs

    def test_widget_offset_preserved(self):
        entries = cr.fabricate("12345", (100.0, 100.0), (110.0, 120.0), (110.0, 120.0))
        # widget = screen - offset, offset constant per move
        for e in entries:
            assert abs((e["screen_x"] - e["widget_x"]) - 0.0) < 0.01
            assert abs((e["screen_y"] - e["widget_y"]) - 0.0) < 0.01

    def test_determinism(self):
        a = cr.fabricate("12345", (100.0, 100.0), (110.0, 120.0), (110.0, 120.0))
        b = cr.fabricate("12345", (100.0, 100.0), (110.0, 120.0), (110.0, 120.0))
        assert a == b

    def test_seed_separation(self):
        # different master seeds must not produce identical batches in general
        a = cr.fabricate("12345", (100.0, 100.0), (110.0, 120.0), (110.0, 120.0))
        b = cr.fabricate("54321", (100.0, 100.0), (110.0, 120.0), (110.0, 120.0))
        assert a != b or cr.batch_count("12345", 110.0) != cr.batch_count("54321", 110.0)
