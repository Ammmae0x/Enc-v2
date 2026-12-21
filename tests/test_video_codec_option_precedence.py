"""Filter decisions should use FFmpeg's last matching codec option."""

import shutil
import subprocess

import pytest

from bot.utils.video_filters import _detect_cmd_video_target


@pytest.mark.parametrize(
    ("codec_flags", "detected", "actual"),
    [
        (["-c:v", "libx264", "-c", "copy"], "copy", "mpeg4"),
        (["-codec:v:0", "copy", "-c", "libx264"], "libx264", "h264"),
    ],
)
def test_filter_codec_detection_matches_ffmpeg_option_order(tmp_path, codec_flags, detected, actual):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:d=1",
         "-c:v", "mpeg4", "-threads", "1", str(source)],
        check=True, timeout=20,
    )
    output = tmp_path / "out.mp4"
    cmd = ["ffmpeg", "-v", "error", "-i", str(source), *codec_flags, "-threads", "1", str(output)]
    subprocess.run(cmd, check=True, timeout=20)
    codec = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name", "-of", "default=nw=1:nk=1", str(output)],
        text=True, timeout=10,
    ).strip()
    assert codec == actual
    assert _detect_cmd_video_target(cmd)[0] == detected
