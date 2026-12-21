"""Today's dashboard numbers tolerate legacy rows and exclude future timestamps."""
from datetime import datetime
from zoneinfo import ZoneInfo

from bot.utils import queue_intel
from bot.web import ops


class NoonClock(datetime):
    @classmethod
    def now(cls, tz):
        return datetime(2026, 12, 21, 12, tzinfo=ZoneInfo("Africa/Cairo")).astimezone(tz)


def test_fallback_daily_byte_totals_accept_legacy_sizes():
    now = NoonClock.now(ZoneInfo("Africa/Cairo")).timestamp()
    rows = [
        None,
        {"timestamp": now - 1, "input_bytes": "100", "output_bytes": "75"},
        {"timestamp": now, "input_bytes": "unknown", "output_bytes": -3},
    ]
    totals = queue_intel.daily_totals(rows, timestamp=now)
    assert totals["input_bytes"] == 100 and totals["output_bytes"] == 75


def test_dashboard_today_summary_skips_non_rows_and_future_records(monkeypatch):
    monkeypatch.setattr(queue_intel, "datetime", NoonClock)
    monkeypatch.setattr(ops, "datetime", NoonClock)
    now = NoonClock.now(ZoneInfo("Africa/Cairo")).timestamp()
    rows = [
        None,
        {"timestamp": now, "input_bytes": 100, "output_bytes": 75},
        {"timestamp": now + 1, "input_bytes": 10000, "output_bytes": 10},
        {"timestamp": now + 86400, "input_bytes": 10000, "output_bytes": 10},
    ]
    today = ops.today_summary(rows)
    assert today["jobs"] == 1 and today["saved_bytes"] == 25


def test_daily_chart_excludes_future_dated_records_on_same_calendar_day(monkeypatch):
    monkeypatch.setattr(ops, "datetime", NoonClock)
    now = NoonClock.now(ZoneInfo("Africa/Cairo")).timestamp()
    rows = [
        {"timestamp": now, "input_bytes": 100, "output_bytes": 75},
        {"timestamp": now + 1, "input_bytes": 10000, "output_bytes": 10},
    ]
    today = ops.daily_series(rows, days=1)[0]
    assert today["jobs"] == 1 and today["saved_bytes"] == 25
