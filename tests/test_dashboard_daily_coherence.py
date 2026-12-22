"""Overview's today card and chart must describe the same retained history."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.config import _bot
from bot.utils import queue_intel
from bot.web import api, ops

TZ = ZoneInfo("Africa/Cairo")
NOW = datetime(2026, 12, 21, 12, tzinfo=TZ)
TODAY = NOW.date().isoformat()
MIDNIGHT = NOW.replace(hour=0).timestamp()


class Clock(datetime):
    @classmethod
    def now(cls, tz):
        return NOW.astimezone(tz)


@pytest.mark.parametrize("legacy", [
    {TODAY: {"jobs": 5, "input_bytes": 500, "output_bytes": 125}},
    [{"date": TODAY, "jobs": 5, "input_bytes": 500, "output_bytes": 125}],
])
def test_today_card_includes_legacy_date_rollup(monkeypatch, legacy):
    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(_bot, "encode_history", {"records": [], "daily": legacy})
    view = api.overview()
    assert view["today"] == {
        "jobs": 5, "input_bytes": 500, "output_bytes": 125,
        "saved_bytes": 375, "avg_savings_pct": 75.0,
    }
    assert view["daily"][-1]["saved_bytes"] == view["today"]["saved_bytes"]


def test_stale_midnight_rollup_does_not_override_retained_detail(monkeypatch):
    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    records = [
        {"timestamp": NOW.timestamp()-10, "input_bytes": 100, "output_bytes": 75},
        {"timestamp": NOW.timestamp(), "input_bytes": 100, "output_bytes": 50},
    ]
    legacy = {"midnight": MIDNIGHT, "jobs": 1, "input_bytes": 100, "output_bytes": 75}
    monkeypatch.setattr(_bot, "encode_history", {"records": records, "daily": legacy})
    view = api.overview()
    assert view["today"]["jobs"] == 2
    assert view["today"]["output_bytes"] == 125
    assert view["today"]["saved_bytes"] == view["daily"][-1]["saved_bytes"] == 75


@pytest.mark.parametrize("saved", [250, -250, 9007199254740993])
def test_saved_only_legacy_totals_do_not_invent_output_size_or_ratio(monkeypatch, saved):
    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    legacy = {TODAY: {"jobs": 3, "saved_bytes": saved}}
    monkeypatch.setattr(_bot, "encode_history", {"records": [], "daily": legacy})
    view = api.overview()
    assert view["today"] == {
        "jobs": 3, "saved_bytes": saved, "input_bytes": None,
        "output_bytes": None, "avg_savings_pct": None,
    }
    assert view["daily"][-1]["saved_bytes"] == saved


def test_overview_uses_one_day_boundary_for_card_and_chart(monkeypatch):
    before = NOW.replace(hour=23, minute=59, second=59)
    after = before + timedelta(seconds=2)
    times = iter([before, after])

    class MidnightClock(datetime):
        @classmethod
        def now(cls, tz):
            return next(times).astimezone(tz)

    monkeypatch.setattr(ops, "datetime", MidnightClock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(_bot, "encode_history", {"records": [
        {"timestamp": before.timestamp(), "input_bytes": 100, "output_bytes": 30},
    ]})
    view = api.overview()
    assert view["today"]["saved_bytes"] == view["daily"][-1]["saved_bytes"] == 70


def test_saved_only_legacy_metadata_cannot_displace_known_growth(monkeypatch):
    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: TZ)
    saved_only = {TODAY: {"jobs": 5, "saved_bytes": 100}}
    measured = {"midnight": MIDNIGHT, "jobs": 2, "input_bytes": 0, "output_bytes": 250}
    today = ops.today_summary([], measured, daily_history=saved_only)
    assert today["jobs"] == 5 and today["output_bytes"] == 250
    assert today["saved_bytes"] == -250
