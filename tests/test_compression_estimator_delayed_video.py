"""Compression probes should seek into a video track that starts after audio."""
import shutil
import subprocess

import pytest

from bot.utils import preset_utils, sample_utils


@pytest.mark.parametrize("file_start", [0, 8])
async def test_estimator_probes_the_delayed_video_relative_to_the_file_start(tmp_path, monkeypatch, file_start):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed-video.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=12",
            "-itsoffset", "5", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=3",
            "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", "-output_ts_offset", str(file_start), str(source),
        ], check=True, timeout=30,
    )
    template = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -crf 25 -c:a aac -b:a 64k "{}"'
    for name in ("hevc720_fast", "hevc720_10bit"):
        monkeypatch.setitem(preset_utils.BUILTIN_PRESETS, name, {"command": template})
    result = await sample_utils.run_compression_estimator(str(source), str(tmp_path / "estimate"))
    assert len(result["slices"]) == 1
    start, duration = result["slices"][0]
    assert start == pytest.approx(5, abs=0.08) and duration == pytest.approx(1.5)
    assert len(result["results"]) == 3 and all(row["projected_bytes"] > 0 for row in result["results"])
