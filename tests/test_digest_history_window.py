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
    assert "Measured volume (1/2 jobs)" in digest
    assert "(<code>50.0%</code>)" in digest


def test_digest_counts_only_completed_and_measured_legacy_rows(monkeypatch):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    now = 1_800_000_000.0
    cairo = ZoneInfo("Africa/Cairo")
    monkeypatch.setattr(schedule, "get_display_tz", lambda: cairo)
    base = {"timestamp": now, "input_bytes": 100, "output_bytes": 50,
            "media_seconds": 100, "encode_seconds": 50}
    records = [
        dict(base, timestamp=datetime.fromtimestamp(now - 86400, timezone.utc).isoformat()),
        dict(base, timestamp=datetime.fromtimestamp(now, cairo).replace(tzinfo=None).isoformat(), input_bytes=200, output_bytes=100),
        dict(base, input_bytes=1000, output_bytes=None),
        dict(base, input_bytes=True, output_bytes=True),
        dict(base, timestamp=datetime.fromtimestamp(now + 1, timezone.utc).isoformat()),
        dict(base, timestamp=datetime.fromtimestamp(now - 86400.01, timezone.utc).isoformat()),
        dict(base, status="failed", input_bytes=20000, media_seconds=10000, encode_seconds=1),
        dict(base, quarantined=True, input_bytes=20000),
        dict(base, success=False, input_bytes=20000),
        dict(base, status="queued", input_bytes=20000),
    ]
    monkeypatch.setattr(history_utils, "ensure_history_dict", lambda: {"records": records})
    monkeypatch.setattr(telemetry, "collect_health_snapshot", lambda: {
        "memory": {"pct": 0.0, "used_bytes": 0, "limit_bytes": 100},
        "disk": {"free_bytes": 100}, "queue": {"count": 0, "approx": False},
        "failed_count": 0, "error_ring_count": 0,
    })
    digest = schedule.build_daily_digest_html(now_ts=now)
    assert "<b>Completed:</b> <code>4</code>" in digest
    assert "<b>Avg Speed:</b> <code>2.00x</code>" in digest
    assert "Measured volume (2/4 jobs)" in digest
    assert "(<code>50.0%</code>)" in digest
    records[:] = [dict(base, input_bytes=1000, output_bytes=None)]
    unknown = schedule.build_daily_digest_html(now_ts=now)
    assert "Completed:</b> <code>1</code>" in unknown
    assert "Storage change:</b> unknown" in unknown
    assert "100.0%" not in unknown
