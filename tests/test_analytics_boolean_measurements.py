"""Boolean legacy values are flags, not measured codec results."""

import pytest

from bot.utils import analytics_utils, smart_ops


def test_boolean_values_do_not_skew_preset_quality_or_storage_analytics():
    now = 1_800_000_000
    rows = [
        {"preset": "fixture", "timestamp": now, "media_seconds": "120",
         "encode_seconds": "60", "input_bytes": "2000000000",
         "output_bytes": "1000000000", "saved_pct": "50", "ssim": "0.9"},
        {"preset": "fixture", "timestamp": now, "media_seconds": 120,
         "encode_seconds": True, "input_bytes": True, "output_bytes": 100,
         "saved_pct": True, "ssim": True},
        {"preset": "fixture", "timestamp": now, "media_seconds": False,
         "encode_seconds": 60, "input_bytes": 1000, "output_bytes": False,
         "saved_pct": False, "ssim": False},
    ]
    result = analytics_utils.analytics(rows, now=now)
    preset = result["presets"][0]
    assert preset["jobs"] == 3  # these are still real completed jobs
    assert preset["avg_ssim"] == 0.9
    assert preset["avg_speed"] == 2
    assert preset["avg_saved_pct"] == 50
    assert preset["savings_samples"] == preset["measured_size_jobs"] == preset["speed_samples"] == 1
    assert preset["saved_gb"] == 1
    assert result["trends"]["7d"]["saved_bytes"] == 1_000_000_000
    assert result["trends"]["7d"]["measured_size_jobs"] == 1

    benchmark = smart_ops.benchmarks(rows)[0]
    assert benchmark["jobs"] == 3
    assert benchmark["ssim"] == pytest.approx(0.9)
    assert benchmark["speed"] == pytest.approx(2)
    assert benchmark["savings"] == pytest.approx(50)
    assert benchmark["saved_gb"] == pytest.approx(1)


def test_real_zero_measurements_remain_distinct_from_flags():
    rows = [{"preset": "fixture", "input_bytes": 100, "output_bytes": 100,
             "saved_pct": 0, "ssim": 0}]
    ranked = analytics_utils.rank_presets(rows)[0]
    assert ranked["avg_saved_pct"] == 0
    assert ranked["avg_ssim"] == 0
    assert ranked["savings_samples"] == ranked["measured_size_jobs"] == 1
