"""A language request should not burn a signs-only track instead of full dialogue."""

from bot.utils.sub_utils import select_subtitle_stream


def test_hardsub_language_prefers_full_dialogue_over_default_forced_signs():
    streams = [
        {"index": 2, "codec_name": "ass", "tags": {"language": "eng", "title": "Signs"},
         "disposition": {"default": 1, "forced": 1}},
        {"index": 3, "codec_name": "ass", "tags": {"language": "eng", "title": "Full dialogue"},
         "disposition": {"default": 0, "forced": 0}},
        {"index": 4, "codec_name": "ass", "tags": {"language": "ara", "title": "Arabic"},
         "disposition": {"default": 0, "forced": 0}},
    ]

    assert select_subtitle_stream(streams, "en")["stream_index"] == 3
    assert select_subtitle_stream(streams, "0")["stream_index"] == 2
    assert select_subtitle_stream(streams, "signs")["stream_index"] == 2
    assert select_subtitle_stream(streams, "auto")["stream_index"] == 2
    assert select_subtitle_stream([streams[0], streams[2]], "eng")["stream_index"] == 2
