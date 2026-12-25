"""Daily completion charts exclude failed or unfinished history attempts."""
from datetime import UTC, datetime

import pytest

from bot.web import ops


NOW = datetime(2026, 12, 25, 6, tzinfo=UTC)


@pytest.fixture
def daily_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW.astimezone(tz)

    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: UTC)
    monkeypatch.setattr(ops, "_overview_daily_cache", None)


def test_daily_chart_counts_completed_and_legacy_rows_only(daily_clock):
    rows = [
        {"timestamp": NOW.timestamp(), "input_bytes": 100, "output_bytes": 50},
        {"timestamp": NOW.timestamp(), "input_bytes": 200, "output_bytes": 70, "status": "success"},
        {"timestamp": NOW.timestamp(), "input_bytes": 1000, "output_bytes": 5, "status": "failed"},
        {"timestamp": NOW.timestamp(), "input_bytes": 1000, "output_bytes": 5, "status": "held"},
        {"timestamp": NOW.timestamp(), "input_bytes": 1000, "output_bytes": 5, "status": "pending"},
        {"timestamp": NOW.timestamp(), "input_bytes": 1000, "output_bytes": 5, "success": False},
        {"timestamp": NOW.timestamp(), "input_bytes": 1000, "output_bytes": 5, "quarantined": True},
    ]
    today = ops.overview_daily_series(rows)[-1]
    assert (today["jobs"], today["input_bytes"], today["output_bytes"], today["saved_bytes"]) == (2, 300, 120, 180)
    assert ops.today_summary(rows)["avg_savings_pct"] == 60.0


@pytest.mark.parametrize("change", [{"status": "failed"}, {"success": False}, {"quarantined": True}])
def test_daily_cache_invalidates_if_completion_changes(daily_clock, change):
    rows = [{"timestamp": NOW.timestamp(), "input_bytes": 100, "output_bytes": 20, "status": "completed"}]
    assert ops.overview_daily_series(rows)[-1]["saved_bytes"] == 80
    rows[0].update(change)
    today = ops.overview_daily_series(rows)[-1]
    assert today["jobs"] == today["saved_bytes"] == 0
    rows[0].update(status="success", success=True, quarantined=False)
    assert ops.overview_daily_series(rows)[-1]["saved_bytes"] == 80


def test_daily_rollup_still_preserves_older_completed_totals(daily_clock):
    rows = [{"timestamp": NOW.timestamp(), "input_bytes": 1500, "output_bytes": 20, "status": "failed"}]
    rollup = {NOW.date().isoformat(): {"jobs": 5, "input_bytes": 500, "output_bytes": 200}}
    today = ops.overview_daily_series(rows, daily_history=rollup)[-1]
    assert (today["jobs"], today["input_bytes"], today["output_bytes"], today["saved_bytes"]) == (5, 500, 200, 300)
