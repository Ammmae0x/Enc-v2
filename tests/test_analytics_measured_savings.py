"""Incomplete legacy size records cannot make a preset look more efficient."""

import json

from bot.config import _bot
from bot.utils import analytics_utils, history_utils


def test_rankings_and_trends_count_only_measured_storage_deltas():
    now = 1_800_000_000
    base = {"preset": "mixed", "codec": "hevc", "category": "movie", "timestamp": now,
            "media_seconds": 120, "encode_seconds": 60, "ssim": 0.98}
    rows = [
        dict(base, input_bytes=2_000_000_000, output_bytes=1_000_000_000),
        dict(base, input_bytes=8_000_000_000),  # older entry, output not recorded
        dict(base, output_bytes=3_000_000_000),  # older entry, input not recorded
        dict(base, input_bytes=6_000_000_000, output_bytes=0, saved_pct=20),
        dict(base, preset="unknown", input_bytes=9_000_000_000),
        dict(base, preset="growth", input_bytes=1_000_000_000, output_bytes=2_000_000_000),
        dict(base, preset="failed", input_bytes=100, output_bytes=50, success=False),
    ]
    result = analytics_utils.analytics(rows, now=now)
    json.dumps(result, allow_nan=False)
    presets = {row["name"]: row for row in result["presets"]}
    mixed = presets["mixed"]
    assert mixed["completed"] == 4
    assert mixed["avg_saved_pct"] == 35  # measured 50%, legacy recorded 20%
    assert mixed["savings_samples"] == 2
    assert mixed["saved_gb"] == 1
    assert mixed["measured_size_jobs"] == 1
    unknown = presets["unknown"]
    assert unknown["avg_saved_pct"] is None and unknown["saved_gb"] is None
    assert unknown["savings_samples"] == unknown["measured_size_jobs"] == 0
    assert mixed["efficiency"] > unknown["efficiency"]
    assert presets["growth"]["saved_gb"] == -1
    assert presets["growth"]["avg_saved_pct"] == -100
    trend = result["trends"]["7d"]
    assert trend["jobs"] == 6 and trend["measured_size_jobs"] == 2
    assert trend["saved_bytes"] == 0  # +1GB saving and -1GB growth, not missing fields
    assert trend["daily"][-1]["measured_size_jobs"] == 2
    assert presets["failed"]["saved_gb"] is None
    # Codec and per-category rankings share the same aggregation.
    assert result["codecs"][0]["measured_size_jobs"] == 2
    assert result["categories"]["movie"]["presets"] == result["presets"]


def test_history_preset_leaders_label_unknown_savings(monkeypatch):
    record = {"name": "Legacy sample", "preset": "old", "timestamp": 1_800_000_000,
              "input_bytes": 5_000_000, "media_seconds": 60, "encode_seconds": 30}
    monkeypatch.setattr(_bot, "encode_history", {"records": [record]})
    stats = history_utils.compute_history_analytics("all", now_ts=1_800_000_000)
    assert stats["measured_size_jobs"] == 0 and stats["saved_pct"] is None
    assert stats["best"] is None and stats["worst"] is None
    report, _ = history_utils.format_history_stats_report("all", now_ts=1_800_000_000)
    leaders = report.split("Best presets by efficiency</b>\n", 1)[1]
    assert "old · savings unknown · 2.00×" in leaders
    assert "Storage change:</b> unknown" in report
    assert "100.0%" not in report


def test_telegram_stats_and_chart_use_measured_pairs(monkeypatch, tmp_path):
    from PIL import ImageDraw

    timestamp = 1_800_000_000
    rows = [
        {"name": "Measured growth", "preset": "mixed", "timestamp": timestamp,
         "input_bytes": 8000, "output_bytes": 12000},
        {"name": "Legacy incomplete", "preset": "old", "timestamp": timestamp,
         "input_bytes": 80000},
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    stats = history_utils.compute_history_analytics("all", now_ts=timestamp)
    assert stats["total_in"] == 88000  # raw recorded volume remains available
    assert stats["measured_input_bytes"] == 8000 and stats["measured_output_bytes"] == 12000
    assert stats["saved_pct"] == -50 and stats["measured_size_jobs"] == 1
    assert stats["best"]["name"] == stats["worst"]["name"] == "Measured growth"
    report, _ = history_utils.format_history_stats_report("all", now_ts=timestamp)
    assert "Measured volume (1/2 jobs)" in report and "Storage Growth" in report
    assert "0/1 size samples" in report
    labels = []
    original = ImageDraw.ImageDraw.text

    def observe(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", observe)
    out = tmp_path / "chart.png"
    history_utils.render_history_chart(str(out), "all", now_ts=timestamp)
    assert out.exists()
    assert any("Growth" in text and "1/2 size samples" in text for text in labels)
    assert not any("Legacy" in text for text in labels)


def test_history_chart_selects_scale_for_small_files(monkeypatch, tmp_path):
    from PIL import ImageDraw

    records = [
        {"name": "Small sample", "preset": "fast", "input_bytes": 20 * 1024,
         "output_bytes": 5 * 1024, "timestamp": 1_800_000_000},
    ]
    monkeypatch.setattr(history_utils, "ensure_history_dict", lambda: {"records": records})
    labels = []
    bars = []
    original_text = ImageDraw.ImageDraw.text
    original_bar = ImageDraw.ImageDraw.rounded_rectangle

    def text(self, xy, value, *args, **kwargs):
        labels.append(value)
        return original_text(self, xy, value, *args, **kwargs)

    def bar(self, xy, *args, **kwargs):
        bars.append(xy)
        return original_bar(self, xy, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", text)
    monkeypatch.setattr(ImageDraw.ImageDraw, "rounded_rectangle", bar)
    history_utils.render_history_chart(str(tmp_path / "small.png"))
    assert "Raw KiB" in labels and "Encoded KiB" in labels
    raw_height, encoded_height = (box[3] - box[1] for box in bars)
    assert raw_height > 200 and encoded_height > 40
    assert 3.9 < raw_height / encoded_height < 4.1

    # Every scale uses the same unit in the heading and legend.
    for power, unit in ((0, "B"), (2, "MiB"), (3, "GiB")):
        records[0].update(input_bytes=3 * 1024**power, output_bytes=1024**power)
        labels.clear()
        bars.clear()
        history_utils.render_history_chart(str(tmp_path / f"scale-{power}.png"))
        assert f"Raw {unit}" in labels and f"Encoded {unit}" in labels
        assert any(f"Size ({unit})" in text for text in labels)

    records[0].pop("output_bytes")
    labels.clear()
    bars.clear()
    history_utils.render_history_chart(str(tmp_path / "unknown.png"))
    assert not bars
    assert any("Storage change unknown" in text for text in labels)


def test_telegram_history_stats_exclude_unsuccessful_rows(monkeypatch):
    now = 1_800_000_000
    base = {"timestamp": now, "preset": "fixture", "input_bytes": 100,
            "output_bytes": 50, "media_seconds": 100, "encode_seconds": 50}
    rows = [dict(base, name="legacy"), dict(base, name="modern", status="success")]
    rows.extend(dict(base, name=name, input_bytes=10000, output_bytes=20000,
                     media_seconds=10000, encode_seconds=1, **flags)
                for name, flags in [("failed", {"status": "failed"}),
                                    ("held", {"quarantined": True}),
                                    ("failed flag", {"status": "completed", "success": False}),
                                    ("pending", {"status": "queued"})])
    monkeypatch.setattr(_bot, "encode_history", {"records": rows})
    result = history_utils.compute_history_analytics("all", now_ts=now)
    assert [row["name"] for row in result["records"]] == ["legacy", "modern"]
    assert result["count"] == 2 and result["measured_size_jobs"] == 2
    assert result["total_in"] == 200 and result["total_out"] == 100
    assert result["saved_pct"] == 50 and result["avg_speed_x"] == 2
    assert result["best"]["name"] == result["worst"]["name"] == "legacy"
    assert result["groups"][0]["count"] == 2
    dashboard = analytics_utils.analytics(rows, now=now)
    for window in ("7d", "30d"):
        stats = history_utils.compute_history_analytics(window, now_ts=now)
        assert stats["count"] == dashboard["trends"][window]["jobs"] == 2
        assert stats["measured_size_jobs"] == 2
    monkeypatch.setattr(_bot, "encode_history", {"records": rows[2:]})
    empty = history_utils.compute_history_analytics("all", now_ts=now)
    assert empty["count"] == 0 and empty["saved_pct"] is None
    assert empty["groups"] == [] and empty["best"] is None and empty["avg_speed_x"] == 0
    report, _ = history_utils.format_history_stats_report("all", now_ts=now)
    assert "No completed encodes" in report
