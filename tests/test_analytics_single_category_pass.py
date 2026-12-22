"""Each retained analytics row must be classified only once per request."""

from bot.utils import analytics_utils


def test_analytics_groups_categories_in_one_pass(monkeypatch):
    rows = [
        {
            "preset": "first",
            "codec": "hevc",
            "category": "anime",
            "input_bytes": 100,
            "output_bytes": 40,
            "encode_seconds": 10,
            "media_seconds": 20,
        },
        {
            "preset": "second",
            "codec": "hevc",
            "category": "movie",
            "input_bytes": 80,
            "output_bytes": 100,
            "encode_seconds": 10,
            "media_seconds": 10,
        },
        {
            "preset": "first",
            "codec": "av1",
            "category": "mobile_vertical",
            "input_bytes": 0,
            "saved_pct": 20,
            "status": "failed",
        },
    ] * 100
    categorized = []
    original = analytics_utils._category

    def observed(record):
        categorized.append(record)
        return original(record)

    monkeypatch.setattr(analytics_utils, "_category", observed)
    output = analytics_utils.analytics(rows, now=1_000)
    assert len(categorized) == len(rows)
    assert output["categories"]["anime"]["presets"][0]["avg_saved_pct"] == 60
    assert output["categories"]["movie"]["presets"][0]["avg_saved_pct"] == -25
    assert output["categories"]["general"]["presets"][0]["completed"] == 0
    assert output["categories"]["series"]["presets"] == []
