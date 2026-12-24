"""A stream copy is not a benchmark for how fast a preset encodes."""

from bot.utils import analytics_utils


def test_remux_is_counted_without_skewing_preset_speed():
    rows = [
        {"preset": "mixed", "media_seconds": 120, "encode_seconds": 60},
        {"preset": "mixed", "media_seconds": 120, "encode_seconds": 1, "remuxed": True},
    ]
    preset = analytics_utils.analytics(rows)["presets"][0]
    assert preset["completed"] == 2
    assert preset["avg_speed"] == 2.0


def test_remuxes_alone_cannot_recommend_a_preset(monkeypatch):
    row = {
        "preset": "untested", "height": 720, "media_seconds": 120,
        "encode_seconds": 1, "remuxed": True,
    }
    monkeypatch.setattr(analytics_utils, "_records", lambda: [row, row])
    assert analytics_utils.recommend("general", 720, False, {"untested"}) is None


def test_speed_sample_coverage_excludes_remux_and_unmeasured_timings():
    rows = [
        {"preset": "mixed", "media_seconds": 120, "encode_seconds": 60},
        {"preset": "mixed", "media_seconds": 120, "encode_seconds": 1, "remuxed": True},
        {"preset": "mixed", "media_seconds": 120},
        {"preset": "mixed", "media_seconds": 120, "encode_seconds": True},
        {"preset": "mixed", "media_seconds": 120, "encode_seconds": 1e-40},
        {"preset": "remux-only", "media_seconds": 120, "encode_seconds": 1, "remuxed": True},
    ]
    presets = {row["name"]: row for row in analytics_utils.analytics(rows)["presets"]}
    assert presets["mixed"]["completed"] == 5
    assert presets["mixed"]["avg_speed"] == 2.0
    assert presets["mixed"]["speed_samples"] == 1
    assert presets["remux-only"]["avg_speed"] == 0  # retain the legacy numeric API
    assert presets["remux-only"]["speed_samples"] == 0


def test_stats_report_distinguishes_unmeasured_speed_from_slow_encoding(monkeypatch):
    from bot.config import _bot
    from bot.utils import history_utils

    now = 1_800_000_000
    rows = [
        {"name": "Local remux", "preset": "copy", "timestamp": now,
         "media_seconds": 120, "encode_seconds": 1, "remuxed": True},
        {"name": "Local slow encode", "preset": "slow", "timestamp": now,
         "media_seconds": 0.01, "encode_seconds": 100},
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    report, _ = history_utils.format_history_stats_report("all", now_ts=now)
    leaders = report.split("Best presets by efficiency</b>\n", 1)[1]
    assert "copy · savings unknown · speed unknown" in leaders
    assert "slow · savings unknown · 0.00×" in leaders


def test_dashboard_analytics_speed_sample_labels():
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([node, str(root / "tests/analytics_speed_coverage_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)
