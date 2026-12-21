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
