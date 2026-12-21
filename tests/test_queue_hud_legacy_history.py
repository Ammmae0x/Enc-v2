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
