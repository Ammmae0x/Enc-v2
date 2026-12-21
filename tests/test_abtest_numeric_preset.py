"""A saved numeric preset can appear last in an /abtest comparison."""

from bot.utils import preset_utils
from bot.workers.handlers.media_visuals import parse_abtest


def test_abtest_keeps_known_numeric_presets_and_explicit_slots(monkeypatch):
    monkeypatch.setattr(
        preset_utils, "get_preset",
        lambda name: {"name": "1080"} if name == "1080" else None,
    )
    assert parse_abtest("current fast 1080 --dur 20") == (
        ["current", "fast", "1080"], None, {"duration": 20},
    )
    assert parse_abtest("current fast #1080") == (["current", "fast"], "1080", {})
    assert parse_abtest("current fast 2") == (["current", "fast"], "2", {})
