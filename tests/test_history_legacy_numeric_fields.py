"""Partial legacy records must not prevent opening history or analytics."""
from bot.config import _bot
from bot.utils import history_utils


def test_partial_legacy_history_does_not_crash_reports(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": 2, "total_input_bytes": 100, "total_output_bytes": 75,
        "total_elapsed_s": "inf",
        "records": [
            {"name": "old.mkv", "timestamp": 1_700_000_000, "saved_pct": "unknown",
             "encode_seconds": "inf"},
            {"name": "new.mkv", "timestamp": 1_700_000_001, "input_bytes": 100,
             "output_bytes": 75, "saved_pct": 25.0, "encode_seconds": 10},
        ],
    })
    assert "old.mkv" in history_utils.format_history_report()
    stats = history_utils.compute_history_analytics("all")
    assert stats["count"] == 2 and stats["avg_encode_s"] == 5
    assert stats["best"]["name"] == stats["worst"]["name"] == "new.mkv"
    assert "25.0%" in history_utils.format_history_stats_report()[0]
