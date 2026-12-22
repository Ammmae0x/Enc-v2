import asyncio
import shutil
import subprocess

import pytest

from bot.utils import intel_settings, video_intel
from bot.utils.media_profile import probe_media_profile


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_black", [False, True])
async def test_edge_trim_follows_only_selected_primary_picture(tmp_path, primary_black):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "two-video.mkv"
    await asyncio.to_thread(subprocess.run, [
        "ffmpeg", "-v", "error",
        "-f", "lavfi", "-i", f"color={'black' if primary_black else 'red'}:s=64x64:r=5:d=65",
        "-f", "lavfi", "-i", f"color={'red' if primary_black else 'black'}:s=128x128:r=5:d=65",
        "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono:d=65",
        "-map", "0:v", "-map", "1:v", "-map", "2:a",
        "-filter:v:0" if primary_black else "-filter:v:1", "drawbox=x=0:y=0:w=iw:h=ih:color=red:t=fill:enable='gte(t,5)'",
        "-disposition:v:0", "0", "-disposition:v:1", "0",
        "-c:v", "libx264", "-threads", "1", "-c:a", "pcm_s16le", str(source),
    ], check=True, timeout=30)
    profile = await probe_media_profile(str(source), raise_on_error=True)
    assert profile["duration"] >= 65 and len(profile["video_streams"]) == 2
    settings = dict(intel_settings.DEFAULTS, auto_edge_trim=True, content_classifier_mode="off")
    out = str(tmp_path / "out.mkv")
    info = {}
    cmd = await video_intel.prepare(
        ["ffmpeg", "-i", str(source), "-map", "0:V:0", "-map", "0:a:0",
         "-c:v", "libx264", "-c:a", "copy", out],
        str(source), out, source.name, settings, info,
    )
    if primary_black:
        assert info["trim"] == pytest.approx((4.75, 0), abs=0.2)
        assert "-ss" in cmd
    else:
        assert "trim" not in info
        assert "-ss" not in cmd

    # Map-all can include distinct picture content. Do not trim either video
    # based on a single track's visual edge when both are being encoded.
    multi_info = {}
    multi_cmd = await video_intel.prepare(
        ["ffmpeg", "-i", str(source), "-map", "0", "-c:v", "libx264",
         "-c:a", "copy", out], str(source), out, source.name, settings, multi_info,
    )
    assert "trim" not in multi_info
    assert "-ss" not in multi_cmd
