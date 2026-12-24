"""Consistent duration and start-offset semantics for restored timing profiles."""
import pytest

from bot.utils import media_timing


@pytest.mark.parametrize("duration", ["4", "00:00:04.000000000"])
def test_explicit_duration_preserves_delayed_video_seek_offset(duration):
    meta = {
        "duration": 9,
        "format": {"start_time": "0", "duration": "9"},
        "raw": {},
        "video_streams": [{"start_time": "5", "duration": duration}],
    }
    assert media_timing.visual_track_seek_window(meta) == (5.0, 4.0)


def test_tag_only_duration_still_does_not_add_a_start_offset():
    meta = {
        "duration": 9,
        "format": {"start_time": "0", "duration": "9"},
        "raw": {},
        "video_streams": [{"start_time": "5", "tags": {"DURATION": "00:00:09.000"}}],
    }
    assert media_timing.visual_track_seek_window(meta) == (0.0, 9.0)


def test_boolean_duration_not_promoted_to_one_second():
    fmt = {"duration": True, "start_time": "0", "tags": {"DURATION": "00:00:09.0"}}
    stream = {"duration": True, "start_time": "5", "tags": {"DURATION": "00:00:09.0"}}
    assert media_timing.container_format_duration(fmt) == 9
    assert media_timing.stream_timeline_extent(stream, fmt) == 9
    meta = {"duration": 9, "format": fmt, "raw": {}, "video_streams": [stream]}
    assert media_timing.visual_track_seek_window(meta) == (0.0, 9.0)
