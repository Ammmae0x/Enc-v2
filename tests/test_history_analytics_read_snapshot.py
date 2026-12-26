"""Read-only analytics preserves the normalized retention window without rewriting history."""
from copy import deepcopy

import pytest

from bot.config import _bot
from bot.utils import history_utils


@pytest.mark.parametrize("window", ["all", "7d", "30d"])
@pytest.mark.parametrize("ranking", [False, True])
def test_analytics_reads_retained_window_without_normalizing(monkeypatch, window, ranking):
    now = 1_800_000_000
    def row(name, size=100, **extra):
        return {"name": name, "timestamp": now, "input_bytes": size,
                "output_bytes": 75, "media_seconds": 10, "encode_seconds": 5, **extra}
    raw = [row("outside retention", 10000), None, row("completed"),
           row("failed", 100000, status="failed"),
           "malformed", row("legacy", 200), None, row("future", timestamp=now + 1)]
    history = {"records": raw, "daily": {"midnight": now, "jobs": 123},
               "seen_unique_ids": {"fixture": {"name": "unchanged"}},
               "speed_ewma": {"fixture": "0.75"}, "total_jobs": "10"}
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 4)
    # Capture the contract of the former normalized view independently.
    expected_names = ["completed", "legacy", "future"] if window == "all" else ["completed", "legacy"]
    expected_ranked = ["completed", "failed", "legacy", "future"] if window == "all" else ["completed", "failed", "legacy"]
    before = deepcopy(history)
    def no_rewrite(*args, **kwargs):
        raise AssertionError("analytics must not rebuild or mutate history")
    monkeypatch.setattr(history_utils, "ensure_history_dict", no_rewrite)
    stats = history_utils.compute_history_analytics(window, now_ts=now, include_ranking_records=ranking)
    assert [r["name"] for r in stats["records"]] == expected_names
    assert stats["count"] == len(expected_names)
    assert stats["total_in"] == (400 if window == "all" else 300)
    if ranking:
        assert [r["name"] for r in stats["ranking_records"]] == expected_ranked
    else:
        assert "ranking_records" not in stats
    assert history == before
    assert history["records"] is raw


@pytest.mark.parametrize("raw", [None, (), "garbage", {"entry": {}}])
def test_analytics_invalid_history_does_not_rewrite(monkeypatch, raw):
    history = {"records": raw}
    monkeypatch.setattr(_bot, "encode_history", history)
    assert history_utils.compute_history_analytics()["count"] == 0
    assert history == {"records": raw}
