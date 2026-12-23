"""Preset efficiency trends handle the same date formats and cutoffs as /stats."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bot.utils import analytics_utils, history_utils


def test_rolling_trends_accept_legacy_dates_and_inclusive_cutoffs(monkeypatch):
    cairo = ZoneInfo("Africa/Cairo")
    now = datetime(2026, 12, 23, 23, 0, tzinfo=cairo)
    monkeypatch.setattr(analytics_utils, "get_display_tz", lambda: cairo, raising=False)
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: cairo)
    before_7 = (now - timedelta(days=7)).timestamp()
    before_30 = (now - timedelta(days=30)).timestamp()
    rows = [
        {"name": "now", "timestamp": now.timestamp()},
        {"name": "local offset", "timestamp": (now - timedelta(hours=1)).isoformat()},
        {"name": "naive legacy", "timestamp": (now - timedelta(hours=2)).replace(tzinfo=None).isoformat()},
        {"name": "UTC offset", "timestamp": (now - timedelta(hours=3)).astimezone(ZoneInfo("UTC")).isoformat()},
        {"name": "7d exact", "timestamp": before_7},
        {"name": "7d outside", "timestamp": before_7 - 0.5},
        {"name": "30d exact", "timestamp": before_30},
        {"name": "30d outside", "timestamp": before_30 - 0.5},
        {"name": "future", "timestamp": now.timestamp() + 10},
        {"name": "unknown", "timestamp": "unrecorded"},
        {"name": "failed", "timestamp": now.timestamp(), "status": "failed"},
    ]
    # Reported and measured details remain distinct, including legacy ISO rows.
    rows = [dict(row, input_bytes=1000, output_bytes=750) for row in rows]
    result = analytics_utils.analytics(rows, now=now.timestamp())
    week, month = result["trends"]["7d"], result["trends"]["30d"]
    assert (week["jobs"], week["saved_bytes"], week["measured_size_jobs"]) == (5, 1250, 5)
    assert (month["jobs"], month["saved_bytes"], month["measured_size_jobs"]) == (7, 1750, 7)
    assert week["daily"][0]["jobs"] == 1
    assert month["daily"][0]["jobs"] == 1
    assert month["daily"][-1]["jobs"] == 4
    # Only successful rows are represented in preset efficiency trends.
    monkeypatch.setattr(history_utils, "ensure_history_dict", lambda: {"records": [r for r in rows if r.get("status") != "failed"]})
    assert history_utils.compute_history_analytics("7d", now_ts=now.timestamp())["count"] == week["jobs"]
    assert history_utils.compute_history_analytics("30d", now_ts=now.timestamp())["count"] == month["jobs"]
