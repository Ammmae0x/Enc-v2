"""Valid ISO history dates have the same sort and day semantics as epoch values."""
from datetime import datetime
from zoneinfo import ZoneInfo

from bot.config import _bot
from bot.utils import history_utils, queue_intel
from bot.web import ops


CAIRO = ZoneInfo("Africa/Cairo")
NOW = datetime(2026, 12, 22, 12, tzinfo=CAIRO)


class NoonClock(datetime):
    @classmethod
    def now(cls, tz):
        return NOW.astimezone(tz)


def _rows():
    return [
        {"name": "epoch", "timestamp": datetime(2026, 12, 22, 9, 0, tzinfo=CAIRO).timestamp()},
        {"name": "local ISO", "timestamp": "2026-12-22T10:00:00+02:00"},
        {"name": "UTC ISO", "timestamp": "2026-12-22T08:30:00Z"},
        {"name": "naive ISO", "timestamp": "2026-12-22T11:00:00"},
        {"name": "yesterday", "timestamp": "2026-12-21T21:59:00Z"},
        {"name": "future", "timestamp": "2026-12-22T10:01:00Z"},
        {"name": "bad", "timestamp": "not a date"},
        {"name": "bool", "timestamp": True},
    ]


def test_history_iso_dates_sort_and_share_daily_window(monkeypatch):
    monkeypatch.setattr(ops, "datetime", NoonClock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: CAIRO)
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: CAIRO)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: CAIRO)
    rows = [dict(r, input_bytes=100, output_bytes=75) for r in _rows()]
    ordered = ops._filter_sort_history(rows, {"sort": "newest"})
    assert [r["name"] for r in ordered] == [
        "future", "naive ISO", "UTC ISO", "local ISO", "epoch", "yesterday", "bool", "bad",
    ]
    chart = ops.daily_series(rows, days=2)
    assert [(bucket["jobs"], bucket["saved_bytes"]) for bucket in chart] == [(1, 25), (4, 100)]
    assert ops.today_summary(rows)["jobs"] == 4
    fallback = queue_intel.daily_totals(rows, timestamp=NOW.timestamp())
    assert (fallback["jobs"], fallback["input_bytes"], fallback["output_bytes"]) == (4, 400, 300)
    rollup = history_utils._backfill_daily_history(rows, now_ts=NOW.timestamp())
    assert rollup["2026-12-22"] == {"jobs": 4, "input_bytes": 400, "output_bytes": 300}
    assert rollup["2026-12-21"]["jobs"] == 1

    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    analytics = history_utils.compute_history_analytics("7d", now_ts=NOW.timestamp())
    assert [r["name"] for r in analytics["records"]] == [
        "epoch", "local ISO", "UTC ISO", "naive ISO", "yesterday",
    ]
    assert ops._history_display_value(rows[1], "timestamp") == rows[1]["timestamp"]


def test_history_timestamp_parsing_respects_offset_and_rejects_invalid(monkeypatch):
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: CAIRO)
    assert history_utils.day_key_for_timestamp("2026-12-21T22:30:00Z") == "2026-12-22"
    assert history_utils.day_key_for_timestamp("2026-12-22T11:00:00") == "2026-12-22"
    assert history_utils._fmt_record_date("2026-12-21T22:30:00Z") == "2026-12-22"
    for invalid in (True, False, None, -1, 0, "nan", "inf", "not a date"):
        assert history_utils.parse_history_timestamp(invalid) is None
