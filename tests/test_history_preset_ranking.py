"""History stats should compute only the analytics they display."""

from bot.config import _bot
from bot.utils import analytics_utils, history_utils


def _history_records():
    return [
        {
            "name": f"Example {i}",
            "timestamp": 1_800_000_000 - i * 3600,
            "preset": preset,
            "codec": codec,
            "category": category,
            "status": status,
            "input_bytes": 100_000_000,
            "output_bytes": output,
            "encode_seconds": 30,
            "media_seconds": 90,
            "ssim": 0.98,
            "remuxed": preset == "copy",
        }
        for i, (preset, codec, category, status, output) in enumerate(
            [
                ("anime", "av1", "anime", "completed", 30_000_000),
                ("anime", "av1", "anime", "failed", 50_000_000),
                ("film", "hevc", "movie", "completed", 48_000_000),
                ("copy", "h264", "series", "completed", 92_000_000),
                ("balanced", "hevc", "general", "completed", 60_000_000),
            ],
        )
    ]


def test_preset_only_ranking_matches_full_analytics():
    records = [*_history_records(), None]
    expected = analytics_utils.analytics(records, now=1_800_000_000)["presets"]
    assert len(expected) == 4
    assert expected[0]["name"] == "film"
    assert analytics_utils.rank_presets(iter(records)) == expected


def test_history_report_skips_category_codec_and_trend_analytics(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"records": _history_records()})
    original_rank = analytics_utils._rank
    keys = []

    def capture_rank(rows, key="preset"):
        keys.append(key)
        return original_rank(rows, key)

    monkeypatch.setattr(analytics_utils, "_rank", capture_rank)
    report, _ = history_utils.format_history_stats_report("all", now_ts=1_800_000_000)
    assert keys == ["preset"]
    leaders = report.split("Best presets by efficiency</b>\n", 1)[1].split("\n\n", 1)[0]
    assert [line.split(" · ", 1)[0] for line in leaders.splitlines()] == [
        "film",
        "balanced",
        "anime",
    ]
