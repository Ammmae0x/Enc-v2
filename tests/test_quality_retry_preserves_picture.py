"""A full audio tail must not hide a truncated quality retry."""
import shutil
from unittest.mock import AsyncMock

import pytest

from bot.utils import media_sampling, quality_utils


@pytest.mark.parametrize("guard", ["auto_retry", "min_ssim"])
async def test_quality_retry_cannot_replace_complete_video_with_short_picture(tmp_path, monkeypatch, guard):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    original = tmp_path / "encoded.mkv"
    short = tmp_path / "short.mkv"
    for path, picture_seconds in ((original, 8), (short, 2)):
        await media_sampling.run(
            "-f", "lavfi", "-i", f"testsrc2=s=128x96:r=12:d={picture_seconds}",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-c:v", "libx264",
            "-threads", 1, "-c:a", "aac", str(path),
        )
        assert (await quality_utils.sanity(path, 8, True))[0]
    # An intentionally short video with a longer audio track is legitimate;
    # a retry preserving that actual picture length must remain acceptable.
    assert (await quality_utils.sanity(short, 8, True, reference=short))[0]
    original_bytes = original.read_bytes()

    async def execute(_args, path):
        shutil.copyfile(short, path)

    metric = AsyncMock(side_effect=[{"ssim": 0.80, "psnr": 27}, {"ssim": 0.96, "psnr": 35}])
    monkeypatch.setattr(quality_utils, "metrics", metric)
    cmd = ["ffmpeg", "-i", str(original), "-c:v", "libx264", "-crf", "26", str(original)]
    info = {"need_audio": True}
    if guard == "auto_retry":
        await quality_utils.measure_and_retry(
            str(original), str(original), 8, info,
            {"auto_quality_retry": True, "quality_ssim_threshold": 0.93}, cmd, execute,
        )
    else:
        await quality_utils.min_ssim_guard(
            str(original), str(original), 8, info,
            {"quality_guard_enabled": True, "min_ssim_threshold": 0.93}, cmd, execute, ram_pct=20,
        )
    assert original.read_bytes() == original_bytes
    assert metric.await_count == 1, "do not measure a retry that lost most of the picture"
