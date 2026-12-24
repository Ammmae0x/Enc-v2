"""History reconciliation formats each observed calendar day only once."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from bot.utils import history_utils


@pytest.mark.parametrize("zone", ["Africa/Cairo", "America/New_York", "UTC"])
def test_reconcile_formats_only_distinct_dates_and_keeps_exact_legacy_rollups(monkeypatch, zone):
    tz = ZoneInfo(zone)
    end = datetime(2026, 11, 4, 12, tzinfo=tz).timestamp()
    expected = {}
    rows = []
    for i in range(700):
        stamp = end - (i * 1200)
        key = datetime.fromtimestamp(stamp, tz).date().isoformat()
        raw = (stamp, str(stamp), datetime.fromtimestamp(stamp, tz).isoformat())[i % 3]
        rows.append({"timestamp": raw, "input_bytes": i + 100, "output_bytes": str(i + 20)})
        entry = expected.setdefault(key, {"jobs": 0, "input_bytes": 0, "output_bytes": 0})
        entry["jobs"] += 1
        entry["input_bytes"] += i + 100
        entry["output_bytes"] += i + 20
    rows.extend([{"timestamp": True}, {"timestamp": end + 1}, {"timestamp": "invalid"}])
    # Non-chronological inputs; conversion is based on local date, not order.
    rows = rows[::2] + rows[1::2][::-1]
    calls = []

    class CountedDate(date):
        def isoformat(self):
            calls.append(self)
            return super().isoformat()

    class Clock(datetime):
        @classmethod
        def fromtimestamp(cls, stamp, tz=None):
            value = datetime.fromtimestamp(stamp, tz)
            return cls.fromisoformat(value.isoformat())

        def date(self):
            return CountedDate(self.year, self.month, self.day)

    monkeypatch.setattr(history_utils, "datetime", Clock)
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: tz)
    assert history_utils._backfill_daily_history(rows, now_ts=end) == expected
    assert len(calls) <= len(expected) + 3


@pytest.mark.parametrize("raw,expected", [(5, 5), (-5, 0), (0, 0), (True, 1), (False, 0), ("12", 12), (1.9, 1), ("broken", 0), (float("inf"), 0), (None, 0)])
def test_history_integer_coercion_preserves_legacy_semantics(raw, expected):
    assert history_utils._coerce_nonneg_int(raw) == expected
