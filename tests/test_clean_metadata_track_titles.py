"""Preserving stream languages must not depend on unrelated metadata options."""

import asyncio
import shutil
import subprocess

import pytest

from bot.utils.media_profile import probe_media_profile
from bot.utils.video_filters import apply_clean_metadata_flags


@pytest.mark.parametrize("language_override", [None, "spa", ""])
async def test_track_language_survives_a_custom_audio_title(tmp_path, language_override):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools are unavailable")
    src, out = str(tmp_path / "in.mkv"), str(tmp_path / "out.mkv")

    async def run(args):
        await asyncio.to_thread(subprocess.run, args, check=True, timeout=20)

    await run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:d=1",
        "-f", "lavfi", "-i", "sine=duration=1",
        "-c:v", "ffv1", "-c:a", "pcm_s16le", "-metadata:s:a:0", "language=ara", src,
    ])
    profile = await probe_media_profile(src)
    cmd = ["ffmpeg", "-v", "error", "-i", src, "-map", "0", "-c", "copy",
           "-metadata:s:a:0", "title=Custom Audio"]
    if language_override is not None:
        cmd.extend(["-metadata:s:a", f"language={language_override}"])
    revised, _ = apply_clean_metadata_flags(cmd + [out], src_meta=profile)
    await run(revised)
    output = await probe_media_profile(out)
    tags = output["audio_streams"][0]["tags"]
    assert tags["title"] == "Custom Audio"
    assert tags.get("language") == ("ara" if language_override is None else (language_override or None))
