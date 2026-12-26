"""Record-only readers must not copy unrelated history rollups."""
import pytest

from bot.config import _bot
from bot.utils import adaptive_brain, history_utils, wrapped_report


class _UnusedRollup(dict):
    def items(self):
        raise AssertionError("record-only reader copied daily history")


@pytest.mark.parametrize("reader", ["adaptive", "wrapped"])
def test_record_only_consumers_skip_rollups(monkeypatch, reader):
    stamp = 1_700_000_000
    rows = [
        {"name": "neutral.mkv", "timestamp": stamp, "codec": "libx265",
         "preset": "fast", "height": 720, "input_bytes": 1000,
         "output_bytes": 500, "encode_seconds": 5, "media_seconds": 10},
        None,
        {"timestamp": stamp, "status": "failed"},
    ]
    monkeypatch.setattr(_bot, "encode_history", {
        "records": rows, "daily_history": _UnusedRollup(day={"jobs": 1}),
    })
    monkeypatch.setattr(adaptive_brain, "calibration_snapshot", lambda: {})
    if reader == "adaptive":
        expected = adaptive_brain.load_historical_priors(rows)
        assert adaptive_brain.load_historical_priors() == expected
    else:
        expected = wrapped_report.build_wrapped_stats(records=rows, now_ts=stamp)
        assert wrapped_report.build_wrapped_stats(now_ts=stamp) == expected


def test_record_snapshot_preserves_structural_isolation_and_legacy_rows(monkeypatch):
    first, second = {"input_bytes": 10}, {"input_bytes": 20}
    rows = [first, None]
    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    snap = history_utils.history_records_snapshot()
    rows.append(second)
    assert snap == [first, None]
    assert snap[0] is first
    _bot.encode_history["records"] = tuple(rows)
    assert history_utils.history_records_snapshot() == rows
    _bot.encode_history["records"] = "bad legacy data"
    assert history_utils.history_records_snapshot() == []
