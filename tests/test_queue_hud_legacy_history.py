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
