"""Media metadata consumers must not report an absolute MKV endpoint as duration."""
import asyncio
import shutil
import subprocess

import pytest

from bot.utils import media_profile
from bot.utils.os_utils import (
    get_file_duration,
    get_stream_duration,
    get_video_metadata,
)


@pytest.mark.parametrize("origin", [0, 5])
@pytest.mark.parametrize("consumer", ["stream", "upload", "precise", "picture"])
async def test_metadata_and_upload_duration_match_verified_elapsed_duration(tmp_path, origin, consumer):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    source = tmp_path / "neutral.mkv"
    await asyncio.to_thread(subprocess.run, [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x96:r=12:d=3",
        "-c:v", "libx264", "-threads", "1", "-output_ts_offset", str(origin), str(source),
    ], check=True, capture_output=True, timeout=20)
    profile = await media_profile.probe_media_profile(str(source), raise_on_error=True)
    # Verify this is the actual absolute endpoint, not synthetic metadata.
    assert profile["duration"] == pytest.approx(origin + 3, abs=.01)
    elapsed = await get_file_duration(str(source))
    assert elapsed == pytest.approx(3, abs=.01)
    if consumer == "stream":
        assert await get_stream_duration(str(source)) == round(elapsed)
    elif consumer == "upload":
        assert await get_video_metadata(str(source)) == (round(elapsed), 128, 96)
    else:
        assert await get_video_metadata(
            str(source), precise_duration=True, video_track_only=consumer == "picture",
        ) == pytest.approx((elapsed, 128, 96))


@pytest.mark.parametrize("case", ["mixed", "no_witness"])
async def test_metadata_does_not_shorten_unqualified_timeline(tmp_path, monkeypatch, case):
    from unittest.mock import AsyncMock

    source = tmp_path / "fixture.mkv"
    source.touch()
    track = {"codec_type": "video", "start_time": "5", "picture_duration": 3,
             "tags": {"DURATION": "00:00:08.000"}}
    profile = {"format": {"format_name": "matroska,webm", "start_time": "5"},
               "duration": 8, "width": 128, "height": 96,
               "streams": [track], "video_streams": [track]}
    if case == "mixed":
        profile["streams"].append({"codec_type": "audio"})
    else:
        del track["picture_duration"]
    probe = AsyncMock(return_value=profile)
    monkeypatch.setattr(media_profile, "probe_media_profile", probe)
    assert await get_stream_duration(str(source)) == 8
    assert await get_video_metadata(str(source)) == (8, 128, 96)
    assert probe.await_count == 2
