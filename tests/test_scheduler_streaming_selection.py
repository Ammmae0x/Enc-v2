"""Single-pass choice for generic non-series scheduling policies."""
import time
import tracemalloc
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.utils import queue_intel, queue_scheduler
from bot.workers.handlers.queue import _get_item_priority


@pytest.mark.parametrize("policy", ["sjf", "smart_hybrid"])
@pytest.mark.parametrize("claim", [False, True])
def test_ranked_selection_matches_highest_lane_reference(monkeypatch, policy, claim):
    now = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(_bot, "encode_history", {
        "speed_ewma": {"fast:any": 0.5, "slow:any": 3.0},
    })
    items = [(i, [f"neutral_{i}.mp4"]) for i in range(35)]
    meta = {
        i: {
            "priority": [1, False, "2", -1, float("nan")][i % 5],
            "media_seconds": [10, 10, 90, None][i % 4],
            "size_bytes": 1000,
            "preset": "fast" if i % 2 else "slow",
            "enqueued_at": now - (22000 if i % 7 == 0 else i * 13),
            "queue_front": i % 11 == 0,
        }
        for i, _ in items
    }
    meta[0] = None
    state = SimpleNamespace(queue_meta=meta, queue_scheduler=policy,
                            quick_wins_first=True, quick_streak=2)
    for shift in range(5):
        ordered = items[shift:] + items[:shift]
        lane_priority = max(_get_item_priority(meta, item[0]) for item in ordered)
        candidates = [item for item in ordered
                      if _get_item_priority(meta, item[0]) == lane_priority]
        expected = min(candidates, key=lambda item: queue_scheduler.rank(
            meta[item[0]] if isinstance(meta[item[0]], dict) else {}, policy, now,
        ))
        assert queue_intel.choose(ordered, state, claim=claim) is expected
    assert state.quick_streak == 2


@pytest.mark.parametrize("policy", ["sjf", "smart_hybrid"])
def test_ranked_selection_does_not_retain_full_lane(monkeypatch, policy):
    monkeypatch.setattr(_bot, "encode_history", {})
    now = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    items = [(i, [f"neutral_{i}.mp4"]) for i in range(10_000)]
    state = SimpleNamespace(queue_meta={
        i: {"priority": 1, "media_seconds": 10000-i,
            "enqueued_at": now}
        for i, _ in items
    }, queue_scheduler=policy)
    queue_intel.choose(items[:10], state)
    tracemalloc.start()
    try:
        result = queue_intel.choose(items, state)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result is items[-1]
    assert peak < 32 * 1024
