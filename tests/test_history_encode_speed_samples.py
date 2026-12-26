"""Speed reporting uses matched observations from actual encodes."""

import pytest

from bot.config import _bot
from bot.utils import history_utils, telemetry
from bot.workers.auto import schedule


@pytest.mark.parametrize("has_encodes", [True, False])
def test_speed_reports_ignore_remuxes_and_unpaired_timings(monkeypatch, has_encodes):
    now = 1_800_000_000.0
    records = [
        {"timestamp": now, "remuxed": True, "media_seconds": 240, "encode_seconds": 2},
        {"timestamp": now, "media_seconds": 420, "encode_seconds": 0},
        {"timestamp": now, "media_seconds": "inf", "encode_seconds": 80},
    ]
    if has_encodes:
        records.extend([
            {"timestamp": now, "media_seconds": "120", "encode_seconds": "60"},
            {"timestamp": now, "media_seconds": 90, "encode_seconds": 60},
        ])
    monkeypatch.setattr(_bot, "encode_history", {"records": records})
    monkeypatch.setattr(telemetry, "collect_health_snapshot", lambda: {
        "memory": {"pct": 0.0, "used_bytes": 0, "limit_bytes": 100},
        "disk": {"free_bytes": 100},
        "queue": {"count": 0, "approx": False},
        "failed_count": 0,
        "error_ring_count": 0,
    })

    stats = history_utils.compute_history_analytics("7d", now_ts=now)
    assert stats["count"] == len(records)
    assert stats["avg_speed_x"] == (1.75 if has_encodes else 0)
    digest = schedule.build_daily_digest_html(now_ts=now)
    assert f"<b>Completed:</b> <code>{len(records)}</code>" in digest
    expected = "1.75x" if has_encodes else "N/A"
    assert f"<b>Avg Speed:</b> <code>{expected}</code>" in digest
