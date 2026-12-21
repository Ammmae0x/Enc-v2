"""The daily digest handles partial legacy history and its exact time window."""

from bot.utils import history_utils, telemetry
from bot.workers.auto import schedule


def test_digest_excludes_out_of_window_rows_and_tolerates_legacy_fields(monkeypatch):
    now = 1_800_000_000.0
    records = [
        {"timestamp": "unknown", "input_bytes": 100},
        {"timestamp": now - 86400.01, "input_bytes": 100},
        {"timestamp": now + 1, "input_bytes": 100},
        {"timestamp": now - 86400, "input_bytes": 100, "output_bytes": 50},
        {"timestamp": now, "input_bytes": "unknown", "media_seconds": "inf",
         "output_bytes": 20, "encode_seconds": 2},
    ]
    monkeypatch.setattr(history_utils, "ensure_history_dict", lambda: {"records": records})
    monkeypatch.setattr(telemetry, "collect_health_snapshot", lambda: {
        "memory": {"pct": 0.0, "used_bytes": 0, "limit_bytes": 100},
        "disk": {"free_bytes": 100},
        "queue": {"count": 0, "approx": False},
        "failed_count": 0,
        "error_ring_count": 0,
    })
    digest = schedule.build_daily_digest_html(now_ts=now)
    assert "<b>Completed:</b> <code>2</code>" in digest
    assert "<b>Avg Speed:</b> <code>N/A</code>" in digest
    assert "(<code>30.0%</code>)" in digest
