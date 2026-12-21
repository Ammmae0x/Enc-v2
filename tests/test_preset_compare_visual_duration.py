"""Preset comparison must seek inside video, not audio-only head or tail."""
import shutil
import subprocess

import pytest

from bot.utils.media_sampling import compare_presets


@pytest.mark.parametrize("video_delay", [0, 8])
async def test_compare_presets_samples_inside_video_track(tmp_path, video_delay):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-itsoffset", str(video_delay), "-f", "lavfi", "-i", "testsrc2=s=128x96:r=24:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    presets = [
        {"name": f"crf{n}", "command": f'ffmpeg -i "{{}}" -c:v libx264 -threads 1 -crf {n} -c:a copy "{{}}" -y'}
        for n in (20, 28)
    ]
    report = await compare_presets(str(source), presets, tmp_path, duration=10, at=80)
    assert "SSIM" in report and "sample failed" not in report and "crf20" in report and "crf28" in report
