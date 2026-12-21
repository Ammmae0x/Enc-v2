"""The montage and direct CRF test must seek after an explicitly delayed video start."""
import shutil
import subprocess

import pytest

from bot.utils import sample_utils


@pytest.mark.parametrize("tool", ["sample", "crftest"])
async def test_standalone_sample_tools_seek_into_delayed_video(tmp_path, tool):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed-video.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=12",
            "-itsoffset", "5", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=4",
            "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    if tool == "sample":
        opts, _ = sample_utils.parse_sample_args("-t 60 -n 2 -trim 0 -nostamp -nofade")
        result, segments, _ = await sample_utils.generate_sample_montage(
            str(source), str(tmp_path / "montage"), opts,
        )
        rendered = await sample_utils.probe_media_details(result)
        assert rendered["video_streams"]
        assert rendered["duration"] == pytest.approx(4.0, abs=0.12)
    else:
        opts = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -threads 1 -crf 23 "{}"'
        report = await sample_utils.run_crftest(str(source), str(tmp_path / "slices"), [20], opts)
        segments = report["segments"]
        assert report["sample_duration"] > 0
    assert segments and all(5.0 <= start < start + length <= 9.0 for start, length in segments)
