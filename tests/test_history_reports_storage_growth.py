"""Larger encode outputs should be reported as growth rather than zero savings."""
from bot.config import _bot
from bot.utils import history_utils, telemetry
from bot.workers.auto import schedule


def test_reports_show_storage_growth_for_larger_outputs(monkeypatch):
    now = 1_800_000_000.0
    row = {"timestamp": now, "name": "sample.mp4", "input_bytes": 16384, "output_bytes": 24576}
    monkeypatch.setattr(_bot, "encode_history", {
        "records": [row], "total_jobs": 1,
        "total_input_bytes": 16384, "total_output_bytes": 24576,
    })
    monkeypatch.setattr(telemetry, "collect_health_snapshot", lambda: {
        "memory": {"pct": 0.0, "used_bytes": 0, "limit_bytes": 100},
        "disk": {"free_bytes": 100},
        "queue": {"count": 0, "approx": False},
        "failed_count": 0, "error_ring_count": 0,
    })
    report = history_utils.format_history_report()
    stats, _ = history_utils.format_history_stats_report()
    digest = schedule.build_daily_digest_html(now_ts=now)
    for card in (report, stats, digest):
        assert "<b>Storage Growth:</b> <code>8.0 KB</code> (<code>50.0%</code>)" in card
