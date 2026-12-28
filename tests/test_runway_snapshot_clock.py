"""Keep runway forecasts usable for malformed rows and coherent in time."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from bot.utils import history_utils, telemetry
from bot.workers.auto import transcode


def _snapshot(monkeypatch, meta, policy):
    pending = [None, None, [None, None, None, None, [None, False]]]
    monkeypatch.setattr(telemetry, "_bot", SimpleNamespace(
        queue={qid: pending for qid in meta}, queue_meta=meta,
        queue_scheduler=policy, encode_history={"records": []},
        encode_window=None, pipeline_overlap=False,
    ))
    monkeypatch.setattr(transcode, "retry_deadlines", lambda *, now: {})
    monkeypatch.setattr(transcode, "retry_eligible_at", lambda qid, deadlines: None)
    monkeypatch.setattr(history_utils, "compute_queue_runway", lambda rows, **kwargs: (rows, kwargs))


@pytest.mark.parametrize("policy", ["fifo", "sjf", "smart_hybrid"])
def test_malformed_snapshot_row_gets_unknown_measurements(monkeypatch, policy):
    meta = {1: 42, 2: ["invalid"], 3: [("preset", "legacy")],
            4: {"preset": "valid", "media_seconds": 10}}
    _snapshot(monkeypatch, meta, policy)
    rows, _ = telemetry.current_queue_runway({}, now=1_800_000_000.0)
    presets = [row["preset"] for row in rows]
    assert presets.count(None) == 2
    assert "legacy" in presets and "valid" in presets
    assert meta[1] == 42 and meta[2] == ["invalid"]


@pytest.mark.parametrize("use_datetime", [False, True])
def test_hybrid_runway_uses_supplied_forecast_clock(monkeypatch, use_datetime):
    sampled = 1_800_000_000.0
    meta = {
        1: {"preset": "long", "media_seconds": 1000, "enqueued_at": sampled - 21700},
        2: {"preset": "short", "media_seconds": 10, "enqueued_at": sampled - 30},
    }
    _snapshot(monkeypatch, meta, "smart_hybrid")
    monkeypatch.setattr(telemetry.time, "time", lambda: sampled - 300)
    now = datetime.fromtimestamp(sampled, UTC) if use_datetime else sampled
    rows, kwargs = telemetry.current_queue_runway({}, now=now)
    assert [row["preset"] for row in rows] == ["long", "short"]
    assert kwargs["now"] == sampled


def test_implicit_clock_is_shared_with_forecast(monkeypatch):
    _snapshot(monkeypatch, {1: {"media_seconds": 1}}, "smart_hybrid")
    calls = []
    def clock():
        calls.append(1)
        return 1_800_000_000 + len(calls)
    monkeypatch.setattr(telemetry.time, "time", clock)
    seen = []
    monkeypatch.setattr(transcode, "retry_deadlines", lambda *, now: seen.append(now) or {})
    _, kwargs = telemetry.current_queue_runway({})
    assert len(calls) == 1
    assert seen == [1_800_000_001]
    assert kwargs["now"] == 1_800_000_001


def test_fifo_runway_respects_priority_and_stable_ties(monkeypatch):
    meta = {
        1: {"preset": "normal", "priority": 1},
        2: {"preset": "urgent-a", "priority": 3},
        3: {"preset": "legacy", "priority": True},
        4: {"preset": "urgent-b", "priority": "3"},
        5: {"preset": "low", "priority": -1},
    }
    _snapshot(monkeypatch, meta, "fifo")
    rows, _ = telemetry.current_queue_runway({}, now=1_800_000_000.0)
    assert [row["preset"] for row in rows] == [
        "urgent-a", "urgent-b", "normal", "legacy", "low",
    ]
    assert all("order" not in row for row in rows)
    assert meta[3]["priority"] is True


def test_fifo_runway_priority_changes_completion_forecast(monkeypatch):
    """A ready urgent ten-second job completes before a very long job."""
    meta = {
        1: {"media_seconds": 172800, "size_bytes": 1024, "priority": 1},
        2: {"media_seconds": 10, "size_bytes": 1024, "priority": 3},
    }
    actual_compute = history_utils.compute_queue_runway
    _snapshot(monkeypatch, meta, "fifo")
    monkeypatch.setattr(history_utils, "compute_queue_runway", actual_compute)
    monkeypatch.setattr(history_utils, "bucket_seconds", lambda *args, **kw: None)
    forecast = telemetry.current_queue_runway({}, now=1_800_000_000.0)
    assert forecast["typical_12h"] == forecast["pessimistic_12h"] == 1


def test_fifo_runway_keeps_retry_eligibility_ahead_of_priority(monkeypatch):
    meta = {
        1: {"media_seconds": 10, "size_bytes": 1024, "priority": 3},
        2: {"media_seconds": 10, "size_bytes": 1024, "priority": 1},
    }
    actual_compute = history_utils.compute_queue_runway
    _snapshot(monkeypatch, meta, "fifo")
    monkeypatch.setattr(history_utils, "compute_queue_runway", actual_compute)
    monkeypatch.setattr(history_utils, "bucket_seconds", lambda *args, **kw: None)
    now = 1_800_000_000.0
    monkeypatch.setattr(
        transcode, "retry_eligible_at", lambda qid, deadlines: now + 86400 if qid == 1 else None,
    )
    forecast = telemetry.current_queue_runway({}, now=now)
    assert forecast["typical_12h"] == forecast["pessimistic_12h"] == 1
