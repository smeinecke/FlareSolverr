"""Invariant tests for the stateful Patch 22 coalescing oracle (issue #280).

The browser integration tests compare DOM-visible events against these
hardware-shaped invariants; the oracle itself pins the deterministic state
machine in stealth_coalescing.h.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import coalescing_reference as cr


def _move(timestamp_us: int, x: float, y: float, offset: tuple[float, float] = (0.0, 0.0)) -> cr.RawMove:
    return cr.RawMove(timestamp_us, x, y, x - offset[0], y - offset[1])


def _singleton(move: cr.RawMove) -> list[cr.Sample]:
    return [cr.Sample(move.timestamp_us, move.screen_x, move.screen_y, move.widget_x, move.widget_y)]


def _feed(stream: cr.VirtualMouseStream, move: cr.RawMove, previous: tuple[float, float]) -> list[cr.Sample]:
    batch = stream.virtualize(move, previous, _singleton(move))
    assert batch is not None
    return batch


class TestSuperFastHash:
    def test_known_vector_empty(self):
        assert cr.superfast_hash(b"") == 0

    def test_reference_vector(self):
        h = cr.superfast_hash(b"abc")
        assert h == cr.superfast_hash(b"abc")
        assert isinstance(h, int) and 0 <= h <= 0xFFFFFFFF

    def test_rem_pathways_differ(self):
        vals = {cr.superfast_hash(bytes(range(n))) for n in (4, 5, 6, 7, 8)}
        assert len(vals) >= 4


class TestStreamRestart:
    def test_first_move_is_short_restart_batch(self):
        stream = cr.VirtualMouseStream("12345", 125)
        move = _move(1_000_400, 100.0, 100.0)
        batch = _feed(stream, move, (100.0, 100.0))
        assert len(batch) <= 2
        assert batch[-1].timestamp_us == 1_000_000
        assert all(sample.timestamp_us % 1000 == 0 for sample in batch)
        assert batch[-1].screen_x == move.screen_x
        assert batch[-1].screen_y == move.screen_y

    def test_long_gap_restarts_instead_of_backfilling_frames(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_000, 100.0, 100.0)
        _feed(stream, first, (100.0, 100.0))
        second = _move(1_900_000, 200.0, 100.0)
        batch = _feed(stream, second, (100.0, 100.0))
        assert len(batch) <= 2
        assert batch[-1].timestamp_us == 1_900_000
        assert all(sample.timestamp_us % 1000 == 0 for sample in batch)

    def test_restart_timestamp_uses_integer_ms_grid(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_600, 100.0, 100.0)
        _feed(stream, first, (100.0, 100.0))
        second = _move(1_036_400, 110.0, 100.0)
        batch = _feed(stream, second, (100.0, 100.0))
        assert batch[-1].timestamp_us == stream.last_sample_time_us
        assert batch[-1].timestamp_us == 1_036_000

    def test_restart_timestamp_uses_document_epoch_grid(self):
        epoch = 123_456_700
        stream = cr.VirtualMouseStream("12345", 125, grid_epoch_us=epoch)
        first = _move(epoch + 1_000_400, 100.0, 100.0)
        batch = _feed(stream, first, (100.0, 100.0))
        assert batch[-1].timestamp_us == epoch + 1_000_000
        assert all((sample.timestamp_us - epoch) % 1000 == 0 for sample in batch)

    def test_boundary_resets_stream(self):
        stream = cr.VirtualMouseStream("12345", 125)
        move1 = _move(1_000_000, 100.0, 100.0)
        _feed(stream, move1, (100.0, 100.0))
        move2 = _move(1_016_666, 110.0, 100.0)
        _feed(stream, move2, (100.0, 100.0))
        stream.observe_boundary()
        move3 = _move(1_033_333, 120.0, 100.0)
        batch = _feed(stream, move3, (110.0, 100.0))
        assert len(batch) <= 2


class TestContinuousGrid:
    def test_125hz_frame_cadence_shape(self):
        stream = cr.VirtualMouseStream("12345", 125)
        previous = (100.0, 100.0)
        timestamp = 1_000_000
        counts = []
        for i in range(30):
            move = _move(timestamp, 100.0 + i * 2.0, 100.0)
            batch = _feed(stream, move, previous)
            counts.append(len(batch))
            assert batch[-1].timestamp_us <= move.timestamp_us
            assert all(sample.timestamp_us % 1000 == 0 for sample in batch)
            deltas = [b.timestamp_us - a.timestamp_us for a, b in zip(batch, batch[1:])]
            assert deltas == [stream.period_us] * (len(batch) - 1)
            previous = (move.screen_x, move.screen_y)
            timestamp += 16_666
        assert counts[0] <= 2
        assert set(counts[1:]) <= {2, 3}
        assert counts[1:].count(2) >= 20

    def test_poll_rate_controls_batch_count(self):
        expected = {125: (1, 3), 250: (3, 5), 500: (7, 10), 1000: (15, 18)}
        for rate, (low, high) in expected.items():
            stream = cr.VirtualMouseStream("12345", rate)
            first = _move(1_000_000, 100.0, 100.0)
            _feed(stream, first, (100.0, 100.0))
            move = _move(1_016_666, 140.0, 100.0)
            batch = _feed(stream, move, (100.0, 100.0))
            assert low <= len(batch) <= high, (rate, len(batch))
            deltas = [b.timestamp_us - a.timestamp_us for a, b in zip(batch, batch[1:])]
            assert deltas == [stream.period_us] * (len(batch) - 1)

    def test_sub_poll_dispatch_reuses_previous_grid_timestamp(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_000, 100.0, 100.0)
        first_batch = _feed(stream, first, (100.0, 100.0))
        second = _move(1_001_000, 101.0, 100.0)
        second_batch = _feed(stream, second, (100.0, 100.0))
        assert len(second_batch) == 1
        assert second_batch[-1].timestamp_us == first_batch[-1].timestamp_us

    def test_count_tracks_variable_dispatch_gap(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_000, 100.0, 100.0)
        _feed(stream, first, (100.0, 100.0))
        second = _move(1_032_000, 140.0, 100.0)
        batch = _feed(stream, second, (100.0, 100.0))
        assert len(batch) == 4
        assert [b.timestamp_us for b in batch] == [1_008_000, 1_016_000, 1_024_000, 1_032_000]

    def test_real_batch_anchors_polling_phase(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_000, 100.0, 100.0)
        _feed(stream, first, (100.0, 100.0))
        natural = [
            cr.Sample(996_000, 104.0, 100.0, 104.0, 100.0),
            cr.Sample(1_004_000, 120.0, 100.0, 120.0, 100.0),
        ]
        move = _move(1_004_000, 120.0, 100.0)
        assert stream.virtualize(move, (108.0, 100.0), natural) is None
        next_move = _move(1_036_000, 132.0, 100.0)
        batch = _feed(stream, next_move, (120.0, 100.0))
        assert [b.timestamp_us for b in batch] == [1_012_000, 1_020_000, 1_028_000, 1_036_000]


class TestPositions:
    def test_interior_positions_are_integer_screen_and_widget(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_000, 100.2, 100.7, offset=(11.0, 22.0))
        _feed(stream, first, (100.2, 100.7))
        second = _move(1_016_666, 140.8, 120.3, offset=(11.0, 22.0))
        batch = _feed(stream, second, (100.2, 100.7))
        assert len(batch) >= 2
        for sample in batch[:-1]:
            assert sample.screen_x.is_integer()
            assert sample.screen_y.is_integer()
            assert sample.widget_x.is_integer()
            assert sample.widget_y.is_integer()
            assert 100.0 <= sample.screen_x <= 141.0
            assert 100.0 <= sample.screen_y <= 121.0
        assert batch[-1].screen_x == cr._f32(second.screen_x)
        assert batch[-1].screen_y == cr._f32(second.screen_y)
        assert batch[-1].widget_x == cr._f32(second.widget_x)
        assert batch[-1].widget_y == cr._f32(second.widget_y)

    def test_screen_widget_offset_preserved(self):
        stream = cr.VirtualMouseStream("12345", 125)
        first = _move(1_000_000, 100.0, 100.0, offset=(30.0, 40.0))
        _feed(stream, first, (100.0, 100.0))
        second = _move(1_016_666, 160.0, 130.0, offset=(30.0, 40.0))
        batch = _feed(stream, second, (100.0, 100.0))
        for sample in batch:
            assert sample.screen_x - sample.widget_x == 30.0
            assert sample.screen_y - sample.widget_y == 40.0

    def test_deterministic_for_same_seed_and_timing(self):
        def run():
            stream = cr.VirtualMouseStream("12345", 250)
            previous = (100.0, 100.0)
            out = []
            for i, timestamp in enumerate((1_000_000, 1_016_666, 1_033_333)):
                move = _move(timestamp, 100.0 + i * 10.0, 100.0 + i * 3.0)
                out.extend(_feed(stream, move, previous))
                previous = (move.screen_x, move.screen_y)
            return out

        assert run() == run()

    def test_seed_changes_jitter_stream(self):
        a = cr.VirtualMouseStream("12345", 125)
        b = cr.VirtualMouseStream("54321", 125)
        assert a.rng != b.rng


class TestNaturalInput:
    def test_multi_entry_batch_is_not_rewritten(self):
        stream = cr.VirtualMouseStream("12345", 125)
        natural = [
            cr.Sample(1_008_000, 100.0, 100.0, 100.0, 100.0),
            cr.Sample(1_016_000, 104.0, 100.0, 104.0, 100.0),
        ]
        move = _move(1_016_500, 104.0, 100.0)
        assert stream.virtualize(move, (100.0, 100.0), natural) is None
        assert stream.last_sample_time_us == 1_016_000
        assert stream.last_sample_screen == (104.0, 100.0)


def test_invalid_poll_rate_rejected():
    import pytest

    with pytest.raises(ValueError, match="poll_hz"):
        cr.VirtualMouseStream("12345", 333)
