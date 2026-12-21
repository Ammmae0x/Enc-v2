"""Exercise the ladder runner with audio-first containers and separately mapped streams."""
import asyncio
import shutil

import pytest

from bot.utils.sample_utils import probe_media_details
from bot.workers.auto.transcode_ladder import run_ladder_job


async def ffmpeg(*args):
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-filter_threads", "1",
        "-filter_complex_threads", "1", *args, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await p.communicate()
    return p.returncode, stderr.decode()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg and ffprobe required")
async def test_ladder_scales_video_not_audio_with_numeric_stream_labels(tmp_path):
    source = str(tmp_path / "audio-first.mkv")
    output = str(tmp_path / "output.mkv")
    code, err = await ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440",
        "-f", "lavfi", "-i", "color=black:s=320x240:r=10",
        "-t", "0.2", "-map", "0:a", "-map", "1:v",
        "-c:a", "pcm_s16le", "-c:v", "ffv1", source,
    )
    assert code == 0, err
    profile = await probe_media_details(source)
    assert profile["audio_streams"][0]["index"] == 0
    assert profile["video_streams"][0]["index"] == 1
    command = [
        "ffmpeg", "-i", source, "-filter_complex",
        "[0:0]asetpts=PTS-STARTPTS[aout];[0:1]null[vout]",
        "-map", "[aout]", "-map", "[vout]", "-c:a", "pcm_s16le", "-c:v", "ffv1", output,
    ]

    async def encode(cmd, _path, _height):
        code, error = await ffmpeg(*cmd[1:])
        assert code == 0, error
        return "ok"

    measured = []

    async def deliver(path, _caption, _height):
        result = await probe_media_details(path)
        assert result["has_audio"]
        measured.append(result["height"])
        return True

    report = await run_ladder_job(
        dl_path=source, requested_rungs=[200, 160], src_height=profile["height"],
        base_cmd=command, base_out=output, base_caption=None,
        encode_fn=encode, deliver_fn=deliver,
        video_stream_indices=[s["index"] for s in profile["video_streams"]],
    )
    assert report["all_done"]
    assert measured == [200, 160]
