"""Unknown queue costs must stay unknown without unnecessary history lookups."""
import math
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.utils import history_utils, queue_intel, queue_scheduler


@pytest.mark.parametrize("meta", [
    {},
    {"media_seconds": 0, "size_bytes": 0},
    {"media_seconds": "invalid", "size_bytes": float("nan")},
    {"media_seconds": float("inf"), "size_bytes": -5},
    {"media_seconds": True, "size_bytes": False},
])
def test_unknown_cost_does_not_consult_speed_history(monkeypatch, meta):
    def unexpected(*args, **kwargs):
        pytest.fail("No duration or size exists to predict")
    monkeypatch.setattr(history_utils, "bucket_seconds", unexpected)
    assert queue_scheduler.cost(meta) == math.inf


@pytest.mark.parametrize("policy", ["sjf", "smart_hybrid"])
def test_missing_cost_respects_fifo_ties_aging_and_known_rows(monkeypatch, policy):
    now = 1_800_000_000.0
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"fast:any": 0.5}})
    items = [(0, ["Neutral 1.mkv"]), (1, ["Neutral 2.mkv"]), (2, ["Neutral 3.mkv"])]
    meta = {i: {"priority": 1, "enqueued_at": now} for i, _ in items}
    state = SimpleNamespace(queue_meta=meta, queue_scheduler=policy)
    assert queue_intel.choose(items, state, now=now) == items[0]
    meta[2].update(media_seconds=20, preset="fast")
    assert queue_scheduler.cost(meta[2]) == 10
    assert queue_intel.choose(items, state, now=now) == items[2]
    meta[1]["enqueued_at"] = now - 21600
    assert queue_intel.choose(items, state, now=now) == (items[1] if policy == "smart_hybrid" else items[2])
    meta[0]["priority"] = 2
    assert queue_intel.choose(items, state, now=now) == items[0]


def test_known_size_and_duration_keep_history_and_fallback_costs(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"fast:any": 0.5, "mbs/hevc:any": 2}})
    assert queue_scheduler.cost({"media_seconds": 30, "preset": "fast"}) == 15
    assert queue_scheduler.cost({"size_bytes": 20 << 20, "codec": "hevc"}) == 10
    assert queue_scheduler.cost({"media_seconds": 30}) == 30
    assert queue_scheduler.cost({"size_bytes": 20_000_000}) == 20
