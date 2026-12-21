"""A nonempty container does not guarantee a successful video cut."""

import shutil
import subprocess

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
@pytest.mark.parametrize(("reencode", "uncertain_timing"), [(False, False), (True, False), (True, True)])
async def test_trim_rejects_audio_tail_after_the_last_video_frame(tmp_path, reencode, uncertain_timing):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-c:v", "libx264", "-g", "10", "-threads", "1",
            "-c:a", "aac", str(src),
        ],
        check=True,
        timeout=20,
    )

    with pytest.raises(sample_utils.TrimNoVideoFramesError, match="no video frames"):
        await sample_utils.run_trim_clip(
            str(src), str(tmp_path / "out"), 4.0, 5.0,
            out_filename="audio_tail.mp4", reencode=reencode,
            media_details={} if uncertain_timing else None,
        )

    result = await sample_utils.run_trim_clip(
        str(src), str(tmp_path / "out"), 0.0, 1.0,
        out_filename="video.mp4", reencode=reencode,
    )
    info = await sample_utils.run_ffprobe_json(result)
    assert any(
        stream["codec_type"] == "video" and int(stream["nb_frames"]) > 0
        for stream in info["streams"]
    )
