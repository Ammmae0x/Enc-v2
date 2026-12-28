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
