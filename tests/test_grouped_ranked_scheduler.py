"""Preserve existing ranked group-head selection without retaining all episodes."""
import tracemalloc
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.utils import queue_intel, queue_scheduler
from bot.workers.handlers.queue import _get_item_priority

NOW = 1_800_000_000.0


def _reference(items, state, policy):
    if not items:
        return None, None
    meta = state.queue_meta
    priority = max(_get_item_priority(meta, k) for k, _ in items)
    groups = {}
    for k, value in items:
        if _get_item_priority(meta, k) != priority:
            continue
        key = queue_intel.series(value[0])
        groups.setdefault(key[0] if key else (k,), []).append((key, k, value))
    heads = [min(group, key=lambda row: row[0]) for group in groups.values()]
    heads.sort(key=lambda row: not meta.get(row[1], {}).get("continue_series"))
    _, k, value = min(heads, key=lambda row: queue_scheduler.rank(meta.get(row[1], {}), policy, NOW))
    return k, value


@pytest.mark.parametrize("policy", ["sjf", "smart_hybrid"])
@pytest.mark.parametrize("claim", [False, True])
def test_grouped_rank_preserves_episode_heads_and_stable_ties(monkeypatch, policy, claim):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"fast:any": 0.5}})
    names = ["Neutral A S02E1.mp4", "Neutral B EP3.mp4", "Neutral A S01E2.5.mp4",
             "Neutral B EP1.mp4", "Neutral A S01E1.5.mp4", "Neutral B EP1.mp4",
             "Standalone 1.mp4", "Standalone 2.mp4", "Neutral A S01E1.5.mp4"]
    items = [(i, [name]) for i, name in enumerate(names)]
    meta = {i: {"priority": 2, "media_seconds": 150, "enqueued_at": NOW,
                "preset": "fast"} for i in range(len(items))}
    meta[0]["media_seconds"] = 1  # Later episode must not beat its series head.
    meta[5]["continue_series"] = True  # Duplicate episode is not the first head.
    meta[6]["continue_series"] = True
    state = SimpleNamespace(queue_meta=meta, queue_scheduler=policy,
                            series_grouping_enabled=True, quick_wins_first=True,
                            quick_streak=2)
    for shift in range(len(items)):
        ordered = items[shift:] + items[:shift]
        assert queue_intel.choose(ordered, state, claim=claim, now=NOW) == _reference(ordered, state, policy)
    meta[4]["priority"] = 3
    meta[8]["priority"] = 3
    meta[4]["enqueued_at"] = NOW - 22_000
    meta[8]["queue_front"] = True
    assert queue_intel.choose(items, state, claim=claim, now=NOW) == _reference(items, state, policy)
    assert state.quick_streak == 2
    assert meta[5]["continue_series"] is True


@pytest.mark.parametrize("policy", ["sjf", "smart_hybrid"])
def test_grouped_rank_does_not_keep_every_episode_record(monkeypatch, policy):
    monkeypatch.setattr(_bot, "encode_history", {})
    items = [(i, [f"Neutral Group {i % 40} EP{1 + i // 40}.mp4"]) for i in range(10_000)]
    meta = {i: {"priority": 1, "media_seconds": 10000 - i,
                "enqueued_at": NOW} for i, _ in items}
    state = SimpleNamespace(queue_meta=meta, queue_scheduler=policy,
                            series_grouping_enabled=True)
    expected = _reference(items, state, policy)
    queue_intel.choose(items[:80], state, now=NOW)
    tracemalloc.start()
    try:
        result = queue_intel.choose(items, state, now=NOW)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == expected == items[39]
    assert peak < 400 * 1024


@pytest.mark.parametrize("policy", ["sjf", "smart_hybrid"])
def test_grouped_rank_continuation_only_breaks_equal_rank(monkeypatch, policy):
    monkeypatch.setattr(_bot, "encode_history", {})
    items = [(0, ["Neutral A EP1.mp4"]), (1, ["Neutral B EP1.mp4"]),
             (2, ["Neutral B EP2.mp4"]), (3, ["Independent.mp4"])]
    meta = {k: {"media_seconds": 20, "enqueued_at": NOW} for k, _ in items}
    meta[1]["continue_series"] = True
    meta[2]["media_seconds"] = 1
    state = SimpleNamespace(queue_meta=meta, queue_scheduler=policy,
                            series_grouping_enabled=True)
    assert queue_intel.choose(items, state, now=NOW) == items[1]
    meta[0]["media_seconds"] = 10
    assert queue_intel.choose(items, state, now=NOW) == items[0]
    meta[1]["queue_front"] = True
    assert queue_intel.choose(items, state, now=NOW) == items[1]
    if policy == "smart_hybrid":
        meta[3]["enqueued_at"] = NOW - 21600
        assert queue_intel.choose(items, state, now=NOW) == items[3]
