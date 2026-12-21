"""Album art alone is not a playable video checkpoint."""

import shutil
import subprocess

import pytest

from bot.utils.journal_utils import probe_checkpoint_media


@pytest.mark.parametrize("motion_video", [False, True])
def test_checkpoint_ignores_album_art_when_looking_for_real_video(tmp_path, motion_video):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    cover = tmp_path / "cover.jpg"
    target = tmp_path / "audio-with-cover.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=96x96",
            "-frames:v", "1", "-threads", "1", str(cover),
        ],
        check=True, timeout=20,
    )
    inputs = ["-f", "lavfi", "-i", "sine=d=2", "-i", str(cover)]
    maps = ["-map", "0:a", "-map", "1:v"]
    codecs = ["-c:a", "aac", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    if motion_video:
        inputs += ["-f", "lavfi", "-i", "testsrc2=s=96x96:r=12:d=2"]
        maps += ["-map", "2:v"]
        codecs += ["-c:v:1", "libx264", "-threads", "1"]
    subprocess.run(
        ["ffmpeg", "-v", "error", *inputs, *maps, *codecs, str(target)],
        check=True, timeout=20,
    )
    assert probe_checkpoint_media(str(target)) is motion_video
