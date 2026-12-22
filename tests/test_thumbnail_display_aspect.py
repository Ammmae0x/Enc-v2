"""Telegram thumbnails and HD video covers must match the playback aspect."""

import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils.os_utils import (
    get_video_thumbnail,
    prepare_hd_video_cover,
    select_best_video_thumbnail,
)


@pytest.fixture
def anamorphic_clip(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    clip = tmp_path / "anamorphic.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", "testsrc2=s=320x180:r=24:d=3,setsar=3/4",
            "-c:v", "libx264", "-threads", "1", str(clip),
        ],
        check=True, timeout=20,
    )
    return clip


@pytest.mark.parametrize("smart", [False, True])
async def test_telegram_thumbnail_uses_display_aspect(tmp_path, anamorphic_clip, smart):
    out = tmp_path / "thumb.jpg"
    if smart:
        result = await select_best_video_thumbnail(str(anamorphic_clip), str(out), duration=3)
    else:
        result = await get_video_thumbnail(
            str(anamorphic_clip), str(out), duration=3, force_legacy=True
        )
    assert result == str(out)
    with Image.open(out) as im:
        assert im.size == (320, 240)


async def test_hd_cover_uses_display_aspect(tmp_path, anamorphic_clip):
    out = tmp_path / "cover.jpg"
    result = await prepare_hd_video_cover(
        str(anamorphic_clip), output=str(out), timestamp=0.5
    )
    assert result == str(out)
    with Image.open(out) as im:
        assert im.size == (240, 180)


async def test_hd_cover_selects_primary_video_instead_of_largest_track(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    clip = tmp_path / "two-tracks.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "color=red:s=320x180:d=2,setsar=3/4",
            "-f", "lavfi", "-i", "color=blue:s=640x360:d=2",
            "-map", "0:v", "-map", "1:v",
            "-c:v", "libx264", "-threads", "1",
            "-disposition:v:0", "0", "-disposition:v:1", "0", str(clip),
        ],
        check=True, timeout=20,
    )
    out = tmp_path / "cover.jpg"
    assert await prepare_hd_video_cover(str(clip), output=str(out), timestamp=0.5)
    with Image.open(out) as im:
        assert im.size == (240, 180)
        r, _, b = im.convert("RGB").getpixel((100, 100))
    assert r > 200 and b < 30
