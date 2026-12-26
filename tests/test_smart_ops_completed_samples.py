"""Anomaly signals and preset stats must rely on completed, measured jobs."""
from unittest.mock import Mock

import pytest

from bot.config import _bot
from bot.utils import smart_ops


def _completed(**extra):
    return {
        "preset": "fixture", "input_bytes": 1000, "output_bytes": 400,
        "saved_pct": 60, "ssim": 0.9, "media_seconds": 60,
        "encode_seconds": 30, **extra,
    }


def test_slow_encode_alert_ignores_failed_and_malformed_samples(monkeypatch):
    monkeypatch.setattr(_bot, "anomaly_alerts_enabled", True)
    alert = Mock()
    monkeypatch.setattr(smart_ops, "alert", alert)
    failures = [_completed(status="failed", encode_seconds=1)] * 10
    smart_ops.check_speed("2x", [_completed()] * 10 + failures)
    alert.assert_not_called()
    smart_ops.check_speed("0.4x", [_completed()] * 10 + [None, "legacy", []] + failures)
    assert alert.call_count == 1
    assert "2.00x over 10 jobs" in alert.call_args.args[1]


@pytest.mark.asyncio
async def test_benchmark_excludes_noncompleted_and_zero_output_bloat(monkeypatch):
    rows = [
        _completed(),
        _completed(status="success"),
        _completed(status="pending", encode_seconds=1, output_bytes=1),
        _completed(status="failed", encode_seconds=1, output_bytes=1),
        _completed(status="held", encode_seconds=1, output_bytes=1),
        _completed(success=False, encode_seconds=1, output_bytes=1),
        _completed(quarantined=True, encode_seconds=1, output_bytes=1),
        _completed(output_bytes=0, saved_pct=None, ssim=20, remuxed=True),
        None,
    ]
    expected = [{
        "preset": "fixture", "jobs": 3, "speed": 2, "savings": 60,
        "ssim": 0.9, "saved_gb": 1200 / 1e9,
    }]
    assert smart_ops.benchmarks(rows) == expected
    from bot.web import api
    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    data = await api.snapshot("/api/presets", {})
    assert data["items"] == expected


def test_benchmark_no_completed_jobs_has_empty_state():
    assert list(smart_ops.stats_pages([_completed(status="cancelled")])) == [
        "No completed jobs in history."
    ]


def test_benchmark_measured_sizes_override_stale_percent_and_keep_legacy_percentage():
    measured = _completed(saved_pct=-30)
    legacy = _completed(input_bytes="1000", output_bytes=None, saved_pct="40")
    row = smart_ops.benchmarks([measured, legacy])[0]
    assert row["jobs"] == 2
    assert row["savings"] == 50
    assert row["saved_gb"] == 600 / 1e9
