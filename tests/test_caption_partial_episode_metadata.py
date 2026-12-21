"""Caption fallback fills missing metadata without replacing manual overrides."""

from bot.utils.caption_template import build_caption_context


def test_caption_fills_missing_episode_with_title_and_season_already_set():
    context = build_caption_context(
        filename="[Group] Example Show - 07 [1080p].mkv",
        title="Custom title",
        season=3,
    )
    assert context["title"] == "Custom title"
    assert context["season"] == "3"
    assert context["episode"].lstrip("0") == "7"
