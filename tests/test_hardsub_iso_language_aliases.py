"""The embedded subtitle selector accepts equivalent ISO language tags."""

import pytest

from bot.utils.sub_utils import select_subtitle_stream


@pytest.mark.parametrize(("selector", "tag"), [("nl-BE", "dut"), ("nld", "dut"), ("Dutch", "nld"), ("ga", "gle")])
def test_embedded_subtitle_language_matches_iso_aliases(selector, tag):
    rows = [
        {"index": 2, "codec_name": "subrip", "tags": {"language": "eng", "title": "English"}},
        {"index": 3, "codec_name": "subrip", "tags": {"language": tag, "title": "Full"}},
    ]
    assert select_subtitle_stream(rows, selector)["stream_index"] == 3
    assert select_subtitle_stream(rows, "Full")["stream_index"] == 3


def test_unknown_title_is_not_truncated_to_a_language_code():
    rows = [
        {"index": 2, "codec_name": "subrip", "tags": {"language": "qaa"}},
        {"index": 3, "codec_name": "subrip", "tags": {"language": "eng", "title": "QAArchive commentary"}},
    ]
    assert select_subtitle_stream(rows, "QAArchive")["stream_index"] == 3
