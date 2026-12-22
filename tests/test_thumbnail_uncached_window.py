"""Duration hints must not skip the first real-video timing probe."""
import shutil
import subprocess

import pytest

from bot.utils import media_profile, os_utils


@pytest.mark.parametrize("smart", [False, True])
async def test_uncached_delayed_picture_thumbnail_has_real_timestamp(tmp_path, smart):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=60",
            "-itsoffset", "20", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=1",
            "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    media_profile.clear_media_profile_cache()
    assert await media_profile.cached_media_profile(str(source)) is None
    args = dict(output=str(tmp_path / "thumb.jpg"), duration=60, with_dur=True, with_timestamp=True)
    if smart:
        result = await os_utils.select_best_video_thumbnail(str(source), **args)
    else:
        result = await os_utils.get_video_thumbnail(str(source), force_legacy=True, **args)
    assert result is not None
    path, duration, stamp = result
    assert path == args["output"] and duration == 60
    assert 20 <= stamp < 21
    # The single timing probe is reused by subsequent preview operations.
    assert await media_profile.cached_media_profile(str(source)) is not None


async def test_thumbnail_timing_probe_is_local_only_and_falls_back_on_error(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(media_profile, "cached_media_profile", AsyncMock(return_value=None))
    probe = AsyncMock(side_effect=OSError("synthetic"))
    monkeypatch.setattr(media_profile, "probe_media_profile", probe)
    assert await os_utils._cached_thumbnail_window("https://example.invalid/clip.mp4", 60) == (0.0, 60.0)
    probe.assert_not_awaited()
    source = tmp_path / "local.mp4"
    source.touch()
    assert await os_utils._cached_thumbnail_window(str(source), 60) == (0.0, 60.0)
    probe.assert_awaited_once_with(str(source), timeout=8.0)
