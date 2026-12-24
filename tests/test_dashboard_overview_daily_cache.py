"""Overview poll charts reuse stable history without stale values or day boundaries."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from bot.config import _bot
from bot.utils import history_utils
from bot.web import api, ops


def test_overview_daily_chart_cache_tracks_all_metric_and_time_changes(monkeypatch):
    now = datetime(2026, 12, 23, 22, 45, tzinfo=UTC)
    tz = ZoneInfo("Africa/Cairo")

    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return now.astimezone(zone)

    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: tz)
    monkeypatch.setattr(ops, "_overview_daily_cache", None, raising=False)
    records = [
        {
            "timestamp": (now - timedelta(minutes=i)).timestamp(),
            "input_bytes": 120,
            "output_bytes": 70,
        }
        for i in range(9999)
    ]
    records.append(
        {
            "timestamp": (now + timedelta(seconds=20)).timestamp(),
            "input_bytes": 100,
            "output_bytes": 10,
        }
    )
    daily_history = {}
    monkeypatch.setattr(
        _bot, "encode_history", {"records": records, "daily_history": daily_history}
    )
    real_parse = history_utils.parse_history_timestamp
    count = 0

    def counted(raw, *, tz=None):
        nonlocal count
        count += 1
        return real_parse(raw, tz=tz)

    monkeypatch.setattr(history_utils, "parse_history_timestamp", counted)
    first = api.overview()
    initial = count
    stable = api.overview()
    assert stable["daily"] == first["daily"]
    assert count == initial, (
        "unchanged overview polls must not repeatedly parse every retained timestamp"
    )
    records[0]["name"] = "an unrelated label edit"
    assert api.overview()["daily"] == stable["daily"]
    assert count == initial
    original_saved = stable["today"]["saved_bytes"]
    first["daily"][-1]["saved_bytes"] = -999
    assert api.overview()["today"]["saved_bytes"] == original_saved

    records[0]["output_bytes"] -= 5
    changed = api.overview()
    assert changed["today"]["saved_bytes"] == original_saved + 5
    assert count > initial

    now += timedelta(seconds=21)
    future_included = api.overview()
    assert future_included["today"]["jobs"] == changed["today"]["jobs"] + 1
    assert (
        future_included["today"]["saved_bytes"] == changed["today"]["saved_bytes"] + 90
    )

    now -= timedelta(seconds=21)
    backwards = api.overview()
    assert backwards["today"] == changed["today"]

    # A durable daily rollup may update while the retained records do not.
    today = backwards["daily"][-1]["date"]
    daily_history[today] = {"jobs": 500, "input_bytes": 100000, "output_bytes": 25000}
    assert api.overview()["today"]["saved_bytes"] == 75000

    tz = ZoneInfo("America/New_York")
    new_zone = api.overview()
    assert new_zone["daily"][-1]["date"] == now.astimezone(tz).date().isoformat()
    assert new_zone["daily"][-1]["date"] != today


def test_overview_cache_bypasses_oversized_or_unusual_legacy_history(monkeypatch):
    monkeypatch.setattr(ops, "_overview_daily_cache", None)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS_LIMIT", 2)
    stamp = datetime.now(UTC).timestamp() - 10
    rows = [
        {"timestamp": stamp, "input_bytes": 100, "output_bytes": 25} for _ in range(3)
    ]
    assert ops.overview_daily_series(rows) == ops.daily_series(rows)
    assert ops._overview_daily_cache is None
    # Corrupt persisted timestamp objects must preserve normal fallback behavior.
    unusual = [{"timestamp": ["bad"], "input_bytes": 100, "output_bytes": 25}]
    assert ops.overview_daily_series(unusual) == ops.daily_series(unusual)
    assert ops._overview_daily_cache is None


def test_history_and_overview_share_daily_chart_without_changing_filtered_metrics(monkeypatch):
    now = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return now.astimezone(zone)

    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: UTC)
    monkeypatch.setattr(ops, "_overview_daily_cache", None)
    records = [
        {"name": "alpha", "timestamp": now.timestamp() - 60, "input_bytes": 100, "output_bytes": 40},
        {"name": "beta", "timestamp": now.timestamp() - 5, "input_bytes": 200, "output_bytes": 90},
        {"name": "future", "timestamp": now.timestamp() + 60, "input_bytes": 100, "output_bytes": 5},
    ]
    monkeypatch.setattr(history_utils, "dashboard_history_snapshot", lambda: {"records": list(records)})
    real = ops.daily_series
    builds = []

    def counted(*args, **kwargs):
        builds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(ops, "daily_series", counted)
    overview = ops.overview_daily_series(records)
    assert len(builds) == 1
    first = ops.history_snapshot({"sort": "size"}, ("name",))
    filtered = ops.history_snapshot({"sort": "size", "q": "alpha"}, ("name",))
    assert first["daily"] == filtered["daily"] == overview
    assert first["summary"]["total_jobs"] == 3
    assert filtered["summary"]["total_jobs"] == 1
    assert len(builds) == 1, "History must reuse the identical daily projection"
    first["daily"][-1]["jobs"] = -1
    assert ops.overview_daily_series(records) == overview
    records[0]["output_bytes"] = 30
    changed = ops.history_snapshot({"sort": "size"}, ("name",))
    assert changed["daily"][-1]["saved_bytes"] == overview[-1]["saved_bytes"] + 10
    assert len(builds) == 2
    now += timedelta(seconds=61)
    included = ops.history_snapshot({"sort": "size"}, ("name",))
    assert included["daily"][-1]["jobs"] == changed["daily"][-1]["jobs"] + 1
    assert len(builds) == 3
