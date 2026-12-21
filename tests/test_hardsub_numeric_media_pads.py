"""Uploaded and ordinary text hardsubs work with audio-first FFmpeg inputs."""

import asyncio
import shutil

import pytest

from bot.utils.media_profile import probe_media_profile
from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd
from bot.utils.web_subs import inject, store


async def ffmpeg(*args):
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y", "-filter_threads", "1",
        "-filter_complex_threads", "1", *args, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await p.communicate()
    assert p.returncode == 0, stderr.decode()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/ffprobe required")
@pytest.mark.parametrize("dashboard", [False, True])
async def test_text_hardsub_uses_probed_video_pad_not_audio(tmp_path, monkeypatch, dashboard):
    monkeypatch.chdir(tmp_path)
    await ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440",
        "-f", "lavfi", "-i", "color=black:s=320x240:r=10",
        "-t", "0.3", "-map", "0:a", "-map", "1:v",
        "-c:a", "pcm_s16le", "-c:v", "ffv1", "source.mkv",
    )
    profile = await probe_media_profile("source.mkv", raise_on_error=True)
    assert profile["video_streams"][0]["index"] == 1
    subtitle = "temp/web_subs/" + "a" * 32 + ".srt"
    store(subtitle, b"1\n00:00:00,000 --> 00:00:00,200\nTest subtitle\n")
    cmd = [
        "ffmpeg", "-i", "source.mkv", "-filter_complex",
        "[0:0]asetpts=PTS-STARTPTS[audio];[0:1]null[picture]",
        "-map", "[audio]", "-map", "[picture]", "-c:v", "ffv1", "result.mkv",
    ]
    if dashboard:
        rewritten, note = inject(cmd, {"web_subtitle": subtitle, "subtitle_mode": "hardsub"}, profile)
    else:
        rewritten, note = inject_hardsub_into_ffmpeg_cmd(cmd, sub_path=subtitle, video_stream_indices=[1])
    assert note
    await ffmpeg(*rewritten[1:])
    result = await probe_media_profile("result.mkv", raise_on_error=True)
    assert result["has_video"] and result["has_audio"] and not result["subtitle_streams"]
