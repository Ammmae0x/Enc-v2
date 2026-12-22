"""Skip only records that cannot belong to any displayed local day."""
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bot.web import ops


@pytest.mark.parametrize("tz_name, utc_now", [
    ("Africa/Cairo", datetime(2026, 4, 25, 12, tzinfo=UTC)),
    ("Africa/Cairo", datetime(2026, 10, 30, 12, tzinfo=UTC)),
    ("America/New_York", datetime(2026, 3, 9, 12, tzinfo=UTC)),
    ("Asia/Kathmandu", datetime(2026, 12, 22, 12, tzinfo=UTC)),
    ("Pacific/Apia", datetime(2011, 12, 31, 12, tzinfo=UTC)),
])
def test_daily_series_skips_only_provably_out_of_window_rows(monkeypatch, tz_name, utc_now):
    tz = ZoneInfo(tz_name)
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return utc_now.astimezone(zone)

        @classmethod
        def fromtimestamp(cls, stamp, tz=None):
            calls.append(stamp)
            return datetime.fromtimestamp(stamp, tz=tz)

    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: tz)
    # 2,000 retained rows far outside the 14-day projection.
    old = [
        {"timestamp": (utc_now - timedelta(days=60, minutes=i)).timestamp(),
         "input_bytes": 999, "output_bytes": 1}
        for i in range(2000)
    ]
    # Dense records around all UTC/local boundaries, including future rows.
    near = [
        {"timestamp": (utc_now - timedelta(hours=i)).timestamp(),
         "input_bytes": i + 1, "output_bytes": i}
        for i in range(-2, 24 * 18)
    ]
    rows = [None, {"timestamp": "unknown"}, *old, *near]
    today = utc_now.astimezone(tz).date()
    buckets = {
        (today - timedelta(days=i)).isoformat(): [0, 0, 0]
        for i in range(14)
    }
    for r in old + near:
        stamp = r["timestamp"]
        if stamp > utc_now.timestamp():
            continue
        day = datetime.fromtimestamp(stamp, tz=tz).date().isoformat()
        if day in buckets:
            buckets[day][0] += r["input_bytes"]
            buckets[day][1] += r["output_bytes"]
            buckets[day][2] += 1
    result = ops.daily_series(rows, days=14)
    assert len(result) == 14
    assert result[0]["date"] == (today - timedelta(days=13)).isoformat()
    for row in result:
        expected = buckets[row["date"]]
        assert [row["input_bytes"], row["output_bytes"], row["jobs"]] == expected
    assert not set(calls).intersection(r["timestamp"] for r in old)
    assert 0 < len(calls) < len(near)
    assert ops.daily_series(rows, days=0) == []
