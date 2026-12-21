"""Language policy compares equivalent ISO codes across presets and media tags."""

import pytest

from bot.utils.track_utils import build_map_from_track_policy


@pytest.mark.parametrize(("wanted", "tag"), [
    ("nl", "dut"), ("nl-BE", "nld"), ("Dutch", "nld"), ("nld", "dut"),
    ("cs", "cze"), ("Czech", "ces"), ("ga", "gle"), ("uk-UA", "ukr"),
])
def test_track_policy_matches_alternate_language_codes(wanted, tag):
    profile = {"streams": [
        {"index": 0, "codec_type": "video", "codec_name": "h264"},
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "tags": {"language": "eng"}},
        {"index": 2, "codec_type": "audio", "codec_name": "aac", "tags": {"language": tag}},
        {"index": 3, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": tag}},
    ]}
    args, _ = build_map_from_track_policy(profile, {
        "enabled": True, "audio_langs": wanted, "sub_langs": wanted,
    })
    assert args == ["-map", "0:0", "-map", "0:2", "-map", "0:3"]
