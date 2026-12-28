"""Bounded size-lane selection with stable FIFO and fairness markers."""
from types import SimpleNamespace
import tracemalloc

import pytest

from bot.utils import queue_intel


@pytest.mark.parametrize("quick,split", [(True, False), (False, True), (True, True)])
def test_size_lanes_do_not_build_full_size_maps(monkeypatch, quick, split):
    monkeypatch.setattr(queue_intel, "night", lambda _: False)
    items = [(i, [f"Neutral {i}.mp4"]) for i in range(10_000)]
    state = SimpleNamespace(
        queue_meta={i: {"priority": 1, "size_bytes": [1500, 300, 20][i % 3] * 1024**2}
                    for i, _ in items},
        quick_wins_first=quick, day_night_size_split=split, quick_streak=0,
    )
    queue_intel.choose(items[:10], state)
    tracemalloc.start()
    try:
        result = queue_intel.choose(items, state)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result is items[2 if quick else 1]
    assert peak < 128 * 1024


@pytest.mark.parametrize("prefer,restored,expected,marker", [
    (False, 0, 3, 2),
    (True, 0, 1, None),
    (None, 0, 3, 2),
    (False, 3, 1, None),
])
def test_size_lane_fairness_precedes_day_night_and_marks_first_writable_large(
    monkeypatch, prefer, restored, expected, marker,
):
    monkeypatch.setattr(queue_intel, "night", lambda _: prefer)
    items = [(i, [f"Neutral {i}.mp4"]) for i in range(5)]
    meta = {
        0: {"priority": -1, "size_bytes": 1, "quick_streak": 2},
        1: "legacy", 2: {"size_bytes": 300 * 1024**2, "quick_streak": restored},
        3: {"size_bytes": 20 * 1024**2}, 4: {"size_bytes": 1800 * 1024**2},
    }
    state = SimpleNamespace(queue_meta=meta, quick_wins_first=True,
                            day_night_size_split=True, quick_streak=0)
    assert queue_intel.choose(items, state, claim=True)[0] == expected
    assert meta[1] == "legacy"
    assert "quick_streak" not in meta[0]
    assert state.quick_streak == (1 if marker is not None else 0)
    assert [k for k, row in meta.items() if isinstance(row, dict) and "quick_streak" in row] == (
        [marker] if marker is not None else []
    )


def test_missing_row_can_receive_fairness_marker_when_preferred_lane_is_small(monkeypatch):
    monkeypatch.setattr(queue_intel, "night", lambda _: False)
    items = [(i, [f"Neutral {i}.mp4"]) for i in range(3)]
    meta = {0: [], 2: {"size_bytes": 1}}
    state = SimpleNamespace(queue_meta=meta, quick_wins_first=True,
                            day_night_size_split=True, quick_streak=0)
    assert queue_intel.choose(items, state, claim=True) is items[2]
    assert meta[0] == []
    assert meta[1] == {"quick_streak": 1}


def test_size_lane_falls_back_to_unfiltered_when_preferred_lane_empty(monkeypatch):
    monkeypatch.setattr(queue_intel, "night", lambda _: False)
    items = [(i, [f"Neutral {i}.mp4"]) for i in range(2)]
    state = SimpleNamespace(queue_meta={i: {"size_bytes": 2**31} for i, _ in items},
                            day_night_size_split=True, quick_wins_first=True)
    assert queue_intel.choose(items, state) is items[0]
