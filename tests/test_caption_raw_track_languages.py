"""Caption variables should use language tags from raw FFprobe streams."""

from bot.utils.caption_template import build_caption_context


def test_caption_languages_match_raw_stream_tags_and_badges():
    raw = {
        "audio_streams": [
            {"codec_name": "aac", "tags": {"language": "JPN"}},
            {"codec_name": "aac", "tags": {"language": "eng"}},
            {"codec_name": "aac", "tags": {"language": "und"}},
        ],
        "subtitle_streams": [{"codec_name": "ass", "tags": {"language": "ara"}}],
    }
    context = build_caption_context(filename="clip.mkv", out_profile=raw)
    assert context["alang"] == "jpn, eng"
    assert context["slang"] == "ara"
    assert context["track_badges"] == "🔊 JP, EN | 💬 AR"
