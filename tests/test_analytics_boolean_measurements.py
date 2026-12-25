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


def test_telegram_history_rejects_boolean_measurements(monkeypatch, tmp_path):
    from bot.config import _bot
    from bot.utils import history_utils
    from PIL import ImageDraw

    now = 1_800_000_000
    rows = [
        {"name": "Measured", "preset": "fixture", "timestamp": now,
         "media_seconds": "120", "encode_seconds": "60", "input_bytes": "2000", "output_bytes": "1000"},
        {"name": "Flag-only", "preset": "fixture", "timestamp": now,
         "media_seconds": 120, "encode_seconds": True, "input_bytes": True,
         "output_bytes": 100, "saved_pct": True},
        {"name": "No output", "preset": "fixture", "timestamp": now,
         "media_seconds": False, "encode_seconds": 60, "input_bytes": 1000,
         "output_bytes": False, "saved_pct": False},
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    result = history_utils.compute_history_analytics("all", now_ts=now)
    assert result["count"] == 3
    assert result["measured_size_jobs"] == 1
    assert result["measured_input_bytes"] == 2000 and result["measured_output_bytes"] == 1000
    assert result["avg_speed_x"] == 2 and result["avg_encode_s"] == 40
    assert result["best"]["name"] == result["worst"]["name"] == "Measured"
    assert result["saved_pct"] == 50
    assert history_utils.average_encode_speed(rows) == 2
    labels = []
    original = ImageDraw.ImageDraw.text

    def observe(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", observe)
    history_utils.render_history_chart(str(tmp_path / "chart.png"), now_ts=now)
    assert "Measured" in labels and "Flag-only" not in labels and "No output" not in labels


def test_recent_history_chart_stops_after_eight_measured_rows(monkeypatch, tmp_path):
    from bot.utils import history_utils
    from PIL import ImageDraw

    rows = [{"name": f"Row {i}", "input_bytes": 2000, "output_bytes": 1000} for i in range(10000)]
    stats = {"count": len(rows), "groups": [{"measured_size_jobs": len(rows)}], "records": rows,
             "window": "all", "measured_size_jobs": len(rows), "measured_input_bytes": len(rows)*2000,
             "measured_output_bytes": len(rows)*1000, "saved_pct": 50}
    monkeypatch.setattr(history_utils, "compute_history_analytics", lambda *a, **kw: stats)
    original = history_utils._coerce_nonneg_int
    calls, labels = [], []
    original_text = ImageDraw.ImageDraw.text

    def counted(value):
        calls.append(value)
        return original(value)

    def observe(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(history_utils, "_coerce_nonneg_int", counted)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", observe)
    history_utils.render_history_chart(str(tmp_path / "chart.png"))
    assert [v for v in labels if v.startswith("Row ")] == [f"Row {i}" for i in range(9992,10000)]
    assert calls.count(2000) + calls.count(1000) == 16
