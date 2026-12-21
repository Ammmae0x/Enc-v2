"""Prefer Matroska's canonical duration tag over an earlier language variant."""

import pytest

from bot.utils import media_profile


@pytest.mark.parametrize(("canonical", "expected"), [("00:00:01.250000000", 1.25), ("N/A", 2.0)])
def test_canonical_duration_is_preferred_but_not_required(canonical, expected):
    tags = {
        "DURATION-eng": "00:00:02.000000000", "duration": canonical,
    }
    primary = {"index": 0, "codec_type": "video", "tags": tags}
    stream_profile = media_profile.parse_ffprobe_payload(
        {"streams": [primary], "format": {"duration": "4"}}, "sample.mkv",
    )
    assert media_profile.visual_track_duration(stream_profile) == pytest.approx(expected)
    stream_only = media_profile.parse_ffprobe_payload({"streams": [primary]}, "sample.mkv")
    assert stream_only["duration"] == pytest.approx(expected)
    tagged_container = media_profile.parse_ffprobe_payload(
        {"format": {"tags": tags}}, "sample.mkv",
    )
    assert tagged_container["duration"] == pytest.approx(expected)
