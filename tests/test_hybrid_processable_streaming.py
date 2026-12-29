"""Check the actual claim selector, not just the final ranking helper."""

import time
import tracemalloc

import pytest

from bot.config import _bot
from bot.utils import quarantine_utils, queue_intel
from bot.workers.auto import transcode
from bot.workers.auto.pipeline import upload_pipeline


NOW = 1_800_000_000.0


def _entry(i):
    return [f"neutral_{i}.mp4", (1, None), (None, None, ("tg", ""), None, (False, None))]


def _setup(monkeypatch, rows, *, policy="smart_hybrid", grouping=False, waiting=()):
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(_bot, "queue_meta", rows)
    monkeypatch.setattr(_bot, "queue_scheduler", policy)
    monkeypatch.setattr(_bot, "series_grouping_enabled", grouping)
    monkeypatch.setattr(_bot, "quick_wins_first", False)
    monkeypatch.setattr(_bot, "day_night_size_split", False)
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "abtest_active", False, raising=False)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"fast:any": 0.5, "slow:any": 3.0}})
    monkeypatch.setattr(transcode, "retry_deadlines", lambda: {})
    monkeypatch.setattr(
        transcode, "retry_eligible_at", lambda qid, deadlines: NOW + 60 if qid in waiting else 0,
    )
    monkeypatch.setattr(upload_pipeline, "_in_flight_qids", set())


@pytest.mark.parametrize("policy", ["smart_hybrid", "sjf"])
def test_actual_ranked_selector_has_bounded_temporary_allocation(monkeypatch, policy):
    queue = {(1, i): _entry(i) for i in range(10_000)}
    meta = {key: {"media_seconds": 10_000 - i, "enqueued_at": NOW, "priority": 1,
                  "preset": "fast"} for i, key in enumerate(queue)}
    _setup(monkeypatch, meta, policy=policy)
    transcode.get_next_processable_job(dict(list(queue.items())[:10]))
    tracemalloc.start()
    try:
        result = transcode.get_next_processable_job(queue)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == ((1, 9999), queue[1, 9999])
    assert peak < 64 * 1024


@pytest.mark.parametrize("claim", [False, True])
@pytest.mark.parametrize("grouping", [False, True])
def test_hybrid_preserves_eligibility_age_and_priority(monkeypatch, claim, grouping):
    queue = {(1, i): _entry(i) for i in range(10)}
    keys = list(queue)
    meta = {key: {"media_seconds": i + 1, "priority": 1,
                  "enqueued_at": NOW - 21_601 if i < 5 else NOW}
            for i, key in enumerate(keys)}
    meta[keys[0]]["host_paused"] = True
    meta[keys[1]]["priority"] = 3
    meta[keys[2]]["priority"] = 3
    meta[keys[3]]["priority"] = 3
    meta[keys[4]]["priority"] = 2
    meta[keys[5]]["queue_front"] = True
    meta[keys[6]]["priority"] = 2
    _setup(monkeypatch, meta, grouping=grouping, waiting={keys[1]})
    upload_pipeline._in_flight_qids.add(keys[2])
    _bot.quarantine[quarantine_utils.key(keys[3])] = {"held": True}
    expected = queue_intel.choose([(key, queue[key]) for key in keys[4:]], _bot, claim=False)
    assert expected[0] == keys[4]
    assert transcode.get_next_processable_job(queue, claim=claim) == expected
    assert transcode.get_next_processable_job(queue, exclude_qids={keys[4]}, claim=claim)[0] == keys[6]
    assert transcode.get_next_processable_job(queue, exclude_qids=set(keys), claim=claim) == (None, None)
    assert len(queue) == 10
    assert meta[keys[0]]["host_paused"] is True


def test_hybrid_aged_jobs_override_front_only_within_priority(monkeypatch):
    queue = {(1, i): _entry(i) for i in range(4)}
    keys = list(queue)
    meta = {
        keys[0]: {"priority": 1, "enqueued_at": NOW - 21_600, "media_seconds": 100_000},
        keys[1]: {"priority": 1, "enqueued_at": NOW, "queue_front": True, "media_seconds": 1},
        keys[2]: {"priority": 2, "enqueued_at": NOW, "media_seconds": 100_000},
        keys[3]: {"priority": 1, "enqueued_at": NOW - 22_000},
    }
    _setup(monkeypatch, meta)
    assert transcode.get_next_processable_job(queue)[0] == keys[2]
    assert transcode.get_next_processable_job(queue, exclude_qids={keys[2]})[0] == keys[3]
    assert transcode.get_next_processable_job(queue, exclude_qids={keys[2], keys[3]})[0] == keys[0]


def test_hybrid_rank_uses_same_clock_as_retry_eligibility(monkeypatch):
    queue = {(1, i): _entry(i) for i in range(2)}
    old, front = queue
    meta = {
        old: {"priority": 1, "enqueued_at": NOW - 21_599, "media_seconds": 999},
        front: {"priority": 1, "enqueued_at": NOW, "queue_front": True},
    }
    _setup(monkeypatch, meta)
    samples = iter([NOW, NOW + 2])
    monkeypatch.setattr(time, "time", lambda: next(samples))
    # The aged job crosses six hours only after the eligibility snapshot;
    # the entire claim must use the same instant, not mix two policy times.
    assert transcode.get_next_processable_job(queue)[0] == front


def test_hybrid_skips_expensive_estimates_after_starved_job_wins(monkeypatch):
    from bot.utils import queue_scheduler

    queue = {(1, i): _entry(i) for i in range(100)}
    keys = list(queue)
    meta = {key: {"priority": 1, "enqueued_at": NOW, "media_seconds": i + 1}
            for i, key in enumerate(keys)}
    meta[keys[0]]["enqueued_at"] = NOW - 21_600
    meta[keys[20]]["enqueued_at"] = NOW - 30_000
    _setup(monkeypatch, meta)
    calls = []
    original = queue_scheduler.cost
    monkeypatch.setattr(queue_scheduler, "cost", lambda row: calls.append(row) or original(row))
    assert transcode.get_next_processable_job(queue)[0] == keys[20]
    assert calls == []
    # A higher priority can still win even when an old job is already the best.
    meta[keys[99]]["priority"] = 2
    assert transcode.get_next_processable_job(queue)[0] == keys[99]
    assert calls == [meta[keys[99]]]
