"""Automatic highlights are lightweight previews, without changing manual samples."""
import shutil
import subprocess

import pytest

from bot.utils import sample_utils as su


def test_automatic_defaults_are_lightweight_and_manual_unchanged():
    auto, plan = su.build_auto_sample_options(120, min_duration=90)
    assert plan == (4, 5.0)
    assert (auto.resolution, auto.crf, auto.video_preset, auto.max_fps) == (480, 32, "superfast", 24)
    manual, _ = su.parse_sample_args("")
    assert (manual.resolution, manual.crf, manual.video_preset, manual.max_fps) == (720, 26, "veryfast", 60)
    partial, _ = su.build_auto_sample_options(120, "-mute", min_duration=90)
    assert partial.mute and partial.resolution == 480 and partial.crf == 32
    custom, _ = su.build_auto_sample_options(120, "-res 720 -q 25 -preset veryfast -fps 30", min_duration=90)
    assert (custom.resolution, custom.crf, custom.video_preset, custom.max_fps) == (720, 25, "veryfast", 30)


@pytest.mark.parametrize("src_fps,expected_filter", [(15, False), (24, False), (60, True)])
def test_preview_caps_frame_rate_before_resize_without_upscaling(src_fps, expected_filter):
    auto, _ = su.build_auto_sample_options(120, min_duration=90)
    args = su.build_sample_segment_args("source.mp4", 0, 5, "part.mp4", auto, has_audio=True,
                                       source_fps=src_fps, allow_drawtext=False)
    assert args[args.index("-preset") + 1] == "superfast"
    assert args[args.index("-crf") + 1] == "32"
    assert args[args.index("-fpsmax") + 1] == "24"
    graph = args[args.index("-vf") + 1]
    assert graph.startswith("fps=24,") is expected_filter
    assert "min(ih,480)" in graph
    assert args[args.index("-c:a") + 1] == "aac"


@pytest.mark.parametrize("flags", ["-fps 0", "-fps 61", "-preset imaginary"])
def test_invalid_preview_options_are_rejected(flags):
    with pytest.raises(ValueError):
        su.parse_sample_args(flags)


async def test_real_highlight_preview_keeps_playable_video_and_source(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    source = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=960x540:r=60:d=4",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", str(source)], check=True, timeout=30)
    original = source.read_bytes()
    opts, plan = su.build_auto_sample_options(4, "-nostamp", min_duration=0)
    assert plan == (1, 1.0)
    preview, segments, _ = await su.generate_sample_montage(str(source), str(tmp_path / "work"), opts)
    profile = await su.probe_media_details(preview)
    assert profile["has_video"]
    assert profile["height"] == 480
    assert profile["fps"] == pytest.approx(24)
    assert profile["duration"] == pytest.approx(sum(length for _, length in segments), abs=0.12)
    assert source.read_bytes() == original
