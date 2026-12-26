"""A few bad history metrics must not hide the queue health summary."""
from datetime import datetime

from bot.utils import queue_intel


def test_queue_hud_ignores_invalid_speeds_and_accepts_legacy_daily_bytes():
    midnight = datetime.now(queue_intel.get_display_tz()).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()
    daily = {"midnight": midnight, "input_bytes": "2000000000", "output_bytes": "1000000000"}
    records = [
        None,
        {"media_seconds": "120", "encode_seconds": "60"},
        {"media_seconds": "invalid", "encode_seconds": 1},
        {"media_seconds": 60, "encode_seconds": "NaN"},
        {"media_seconds": 120, "encode_seconds": 1, "remuxed": True},
    ]
    assert queue_intel.hud(records, daily) == "Last 10 speed 2.00× · Saved today 1.00 GB (50.0%)"


def test_queue_hud_stops_after_latest_ten_valid_encode_speeds(monkeypatch):
    class OldRecord(dict):
        def get(self, *args):
            raise AssertionError("a cached daily summary need not inspect old encode speeds")

    monkeypatch.setattr(queue_intel, "daily_totals", lambda *_: {
        "input_bytes": 2_000_000_000, "output_bytes": 1_000_000_000,
    })
    speeds = [{"media_seconds": speed, "encode_seconds": 1} for speed in range(1, 11)]
    records = [
        OldRecord(),
        *speeds,
        {"media_seconds": 99, "encode_seconds": 0},
        {"media_seconds": 99, "encode_seconds": 1, "remuxed": True},
    ]
    expected = "Last 10 speed 5.50× · Saved today 1.00 GB (50.0%)"
    assert queue_intel.hud(records) == expected
    # Other iterables continue to work without reverse traversal.
    assert queue_intel.hud(iter(records[1:])) == expected


def test_queue_hud_and_fallback_ignore_unfinished_attempts(monkeypatch):
    from datetime import UTC
    now = datetime(2026, 12, 26, 2, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(queue_intel, "datetime", Clock)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: UTC)
    base = {"timestamp": now.timestamp(), "media_seconds": 10, "encode_seconds": 5,
            "input_bytes": "1000000000", "output_bytes": "500000000"}
    incomplete = [{"status": status} for status in ("failed", "pending", "cancelled", "held", "quarantined")]
    incomplete.extend([{"success": False}, {"quarantined": True}])
    rows = [base, dict(base, status="success"), *[
        dict(base, **flags, encode_seconds=0.01, output_bytes=1) for flags in incomplete
    ], None]
    daily = queue_intel.daily_totals(rows, timestamp=now.timestamp())
    assert (daily["jobs"], daily["input_bytes"], daily["output_bytes"]) == (2, 2_000_000_000, 1_000_000_000)
    assert queue_intel.hud(rows) == "Last 10 speed 2.00× · Saved today 1.00 GB (50.0%)"


def test_daily_fallback_treats_boolean_size_flags_as_unknown(monkeypatch):
    from datetime import UTC
    now = datetime(2026, 12, 26, 2, tzinfo=UTC).timestamp()
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: UTC)
    summary = queue_intel.daily_totals([
        {"timestamp": now, "input_bytes": True, "output_bytes": False},
        {"timestamp": now, "input_bytes": "100", "output_bytes": "50"},
    ], timestamp=now)
    assert (summary["jobs"], summary["input_bytes"], summary["output_bytes"]) == (2, 100, 50)
    cached = {**summary, "jobs": 5, "input_bytes": 500, "output_bytes": 200}
    assert queue_intel.daily_totals([], cached, timestamp=now) == cached
