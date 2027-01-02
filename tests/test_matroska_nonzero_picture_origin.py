"""A Matroska endpoint tag must not stand in for the length of a delayed timeline."""
import asyncio
import json
import shutil
import subprocess

import pytest

from bot.utils import media_profile, media_timing, quality_utils
from bot.utils.os_utils import validate_output_file


def _fixture(path, codec, origin):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    options = []
    if codec == "libsvtav1":
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], timeout=10)
        if b"libsvtav1" not in encoders:
            pytest.skip("SVT-AV1 encoder not installed")
        options = ["-preset", "12", "-svtav1-params", "lp=1"]
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=12:d=3",
        "-c:v", codec, "-threads", "1", *options, "-output_ts_offset", str(origin), str(path),
    ], check=True, timeout=20, capture_output=True)


@pytest.mark.parametrize("codec", ["libx264", "libsvtav1"])
@pytest.mark.parametrize("origin", [0, 5])
async def test_matroska_timeline_origin_preserves_actual_picture_duration(tmp_path, origin, codec):
    path = tmp_path / "fixture.mkv"
    await asyncio.to_thread(_fixture, path, codec, origin)
    packets = json.loads(await asyncio.to_thread(subprocess.check_output, [
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
        "-show_entries", "packet=pts_time,duration_time", "-of", "json", str(path),
    ], timeout=20))["packets"]
    start = min(float(p["pts_time"]) for p in packets)
    end = max(float(p["pts_time"]) + float(p["duration_time"]) for p in packets)
    assert len(packets) == 36
    assert end - start == pytest.approx(3, abs=.01)
    profile = await media_profile.probe_media_profile(str(path), raise_on_error=True)
    assert media_timing.visual_track_seek_window(profile) == pytest.approx((0, 3), abs=.01)
    expected = media_timing.expected_picture_duration(
        profile, ["ffmpeg", "-i", str(path), "-map", "0:v:0", "out.mkv"], 0, 0
    )
    assert expected == pytest.approx(3, abs=.01)


@pytest.mark.parametrize("codec", ["libx264", "libsvtav1"])
async def test_output_validator_rejects_short_picture_hidden_by_absolute_timestamp(tmp_path, codec):
    path = tmp_path / "short.mkv"
    await asyncio.to_thread(_fixture, path, codec, 5)
    valid, reason = await validate_output_file(str(path), input_duration=8, picture_duration=8)
    assert not valid and "Video duration too short" in reason
    valid, reason = await quality_utils.sanity(str(path), 8, False, picture_duration=8)
    assert not valid and "Video duration too short" in reason

    # Same file is a valid three-second picture when that is the contract.
    assert (await validate_output_file(str(path), input_duration=8, picture_duration=3))[0]
    assert (await quality_utils.sanity(str(path), 8, False, picture_duration=3))[0]


def test_missing_packet_witness_does_not_establish_picture_length():
    track = {"start_time": "5.0", "tags": {"DURATION": "00:00:08.000"}}
    profile = {
        "format": {"format_name": "matroska,webm", "start_time": "5.0"},
        "video_streams": [track],
    }
    assert media_timing.measured_picture_span(profile, track) == (0, 0)
    assert media_timing.check_picture_duration(profile, 8, .025) == "Could not establish output picture duration"
    # A genuine duration field or measured packet span takes precedence.
    for key in ("duration", "picture_duration"):
        assert media_timing.measured_picture_span(profile, {**track, key: 3}) == (0, 3)
