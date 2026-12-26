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


def test_tag_only_duration_preserves_start_offset():
    meta = {
        "duration": 9,
        "format": {"start_time": "0", "duration": "9"},
        "raw": {},
        "video_streams": [{"start_time": "5", "tags": {"DURATION": "00:00:09.000"}}],
    }
    assert media_timing.visual_track_seek_window(meta) == (5.0, 4.0)


def test_boolean_duration_not_promoted_to_one_second():
    fmt = {"duration": True, "start_time": "0", "tags": {"DURATION": "00:00:09.0"}}
    stream = {"duration": True, "start_time": "5", "tags": {"DURATION": "00:00:09.0"}}
    assert media_timing.container_format_duration(fmt) == 9
    assert media_timing.stream_timeline_extent(stream, fmt) == 9
    meta = {"duration": 9, "format": fmt, "raw": {}, "video_streams": [stream]}
    assert media_timing.visual_track_seek_window(meta) == (5.0, 4.0)


@pytest.mark.parametrize("suffix,vfr", [("mkv", False), ("mp4", False), ("mkv", True), ("mkv", None)])
async def test_delayed_picture_packet_timing_and_gallery(tmp_path, suffix, vfr):
    import hashlib
    import shutil

    from bot.utils import media_profile, media_sampling, screenshot_utils

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    path = str(tmp_path / f"delayed.{suffix}")
    options = ["-vf", "select='not(mod(n,2))+not(mod(n,5))'", "-fps_mode", "vfr"] if vfr else []
    await media_sampling.run(
        "-f", "lavfi", "-i", "sine=duration=8", "-itsoffset", 4,
        "-f", "lavfi", "-i", "testsrc2=s=288x208:r=25:d=3",
        "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-c:a", "aac", *options,
        *(["-live", "1"] if vfr is None else []), path,
    )
    profile = await media_profile.probe_media_profile(path)
    if vfr is None:
        assert not profile["video_streams"][0].get("tags", {}).get("DURATION")
    start, duration = media_timing.visual_track_seek_window(profile)
    assert start == pytest.approx(4, abs=.06)
    assert duration == pytest.approx(3, abs=.15)
    frames = await screenshot_utils.generate_screenshots(
        path, count=5, work_dir=str(tmp_path / "frames"), overlay_timestamps=False
    )
    from pathlib import Path
    assert len({hashlib.sha256(Path(f).read_bytes()).digest() for _, f in frames}) == 5
