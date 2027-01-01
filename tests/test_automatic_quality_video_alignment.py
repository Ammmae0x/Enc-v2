"""Automatic post-encode comparisons must use matching pictures."""

import shutil
import subprocess

import pytest

from bot.utils import quality_utils
from bot.utils.media_profile import probe_media_profile


@pytest.fixture(scope="module")
def delayed_clip_templates(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")

    tmp_path = tmp_path_factory.mktemp("delayed_clip_templates")
    paths = []
    for delay in (2, 5):
        path = tmp_path / f"clip_{delay}.mp4"
        subprocess.run(
            [
                "ffmpeg", "-v", "error",
                "-itsoffset", str(delay), "-f", "lavfi",
                "-i", "testsrc2=s=128x72:r=12:d=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(path),
            ],
            check=True,
            timeout=20,
        )
        paths.append(path)
    return paths


@pytest.fixture
def differently_delayed_clips(tmp_path, delayed_clip_templates):
    # Keep each regression isolated by copying the immutable synthetic
    # inputs into its own workspace. Encoding them again tests no new
    # behavior and competes with the actual FFmpeg checks in other shards.
    paths = []
    for template in delayed_clip_templates:
        path = tmp_path / template.name
        shutil.copyfile(template, path)
        paths.append(path)
    return paths


@pytest.mark.asyncio
async def test_automatic_quality_score_aligns_identical_picture_with_different_start_times(
    differently_delayed_clips, monkeypatch,
):
    from unittest.mock import AsyncMock

    src, out = differently_delayed_clips
    profile = await probe_media_profile(src)
    real_run = AsyncMock(wraps=quality_utils.run)
    monkeypatch.setattr(quality_utils, "run", real_run)
    result = await quality_utils.metrics(src, out, profile["duration"])
    assert result == {"ssim": 1.0, "psnr": "inf"}
    assert real_run.await_count == 1, "all three windows cover the same 4-second picture"


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_count", [2, 3, 4])
async def test_automatic_visual_report_uploads_matching_video_frames(
    differently_delayed_clips, monkeypatch, frame_count,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot.web import media

    src, out = differently_delayed_clips
    snapshots = []
    async def capture_midpoint(*args, **kwargs):
        snapshots.extend((image.size, image.tobytes()) for image in args[3])
    save = AsyncMock(side_effect=capture_midpoint)
    upload = AsyncMock()
    monkeypatch.setattr(media, "save_midpoint", save)
    monkeypatch.setattr(quality_utils, "send_strip", upload)

    await quality_utils.visual(
        src, out, 12.0, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True),
        {"visual_diff_frames": frame_count, "hd_photo_mode": "document"},
    )

    upload.assert_awaited_once()
    save.assert_awaited_once()
    assert save.await_args.args[:3] == (src, out, 12.0)
    before, after = snapshots
    assert before == after


@pytest.mark.asyncio
async def test_dashboard_live_pair_uses_matching_midpoints_without_a_saved_report(
    differently_delayed_clips, monkeypatch,
):
    import json
    from types import SimpleNamespace

    from bot.web import media

    src, out = differently_delayed_clips
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media.job_control, "active", None)
    monkeypatch.setattr(media, "upload_pipeline", SimpleNamespace(active_context=None))

    media.remember_pair(SimpleNamespace(dl=src, out=out, input_duration=12.0))
    response = await media.compare(SimpleNamespace(query={}))
    images = json.loads(response.text)
    assert images["before"].startswith("data:image/jpeg;base64,")
    assert images["before"] == images["after"]


async def test_clamped_quality_windows_reuse_score_with_original_weighting(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value={"duration": 6}))
    comparison = AsyncMock(side_effect=["SSIM All:0.90 PSNR average:30", "SSIM All:0.75 PSNR average:24"])
    monkeypatch.setattr(quality_utils, "run", comparison)

    result = await quality_utils.metrics("source", "output", 6)

    assert comparison.await_count == 2
    assert result == {"ssim": 0.8, "psnr": 25.247}


async def test_optional_quality_windows_reuse_aligned_scores_without_extra_runs(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value={"duration": 6}))
    comparison = AsyncMock(side_effect=["SSIM All:0.90 PSNR average:30", "SSIM All:0.75 PSNR average:24"])
    monkeypatch.setattr(quality_utils, "run", comparison)

    result = await quality_utils.metrics("source", "output", 6, include_windows=True)
    assert comparison.await_count == 2
    assert result == {"ssim": 0.8, "psnr": 25.247,
                      "ssim_windows": ((0.9, 5.0, 0.9), (1.0, 5.0, 0.75))}


async def test_psnr_with_perfect_and_imperfect_windows_is_finite(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value={"duration": 20}))
    comparison = AsyncMock(side_effect=[
        "SSIM All:1.0 PSNR average:inf",
        "SSIM All:0.889343 PSNR average:27.200119",
        "SSIM All:1.0 PSNR average:inf",
    ])
    monkeypatch.setattr(quality_utils, "run", comparison)
    result = await quality_utils.metrics("source", "output", 20, include_windows=True)
    assert result["ssim"] == .963114
    assert result["psnr"] == 31.971
    assert result["ssim_windows"] == ((3.0, 5, 1.0), (10.0, 5, .889343), (15.0, 5, 1.0))
    assert comparison.await_count == 3


def test_equivalent_psnr_all_perfect_or_very_high_finite():
    assert quality_utils._equivalent_psnr([(1, float("inf"))] * 3) == float("inf")
    assert quality_utils._equivalent_psnr([(1, 1000), (1, float("inf"))]) == pytest.approx(1003.0102999566)


@pytest.mark.parametrize(
    "duration,completed,planned",
    [(20, 0, 3), (20, 1, 3), (20, 2, 3), (6, 1, 2), (4, 0, 1)],
)
async def test_quality_timeout_reports_distinct_completed_windows(monkeypatch, duration, completed, planned):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value={"duration": duration}))
    comparison = AsyncMock(
        side_effect=["SSIM All:0.90 PSNR average:30"] * completed
        + [TimeoutError("untrusted source path")]
    )
    monkeypatch.setattr(quality_utils, "run", comparison)
    with pytest.raises(quality_utils.QualityComparisonTimeout) as exc:
        await quality_utils.metrics("source", "output", duration, include_windows=True)
    assert f"{completed}/{planned} distinct windows completed; window deadline" in str(exc.value)
    assert "20s/window, 60s total budget" in str(exc.value)
    assert "untrusted" not in str(exc.value)
    assert comparison.await_count == completed + 1


async def test_quality_total_deadline_and_external_cancellation_are_distinct(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value={"duration": 20}))
    monkeypatch.setattr(quality_utils, "run", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await quality_utils.metrics("source", "output", 20)

    async def delayed(*args, **kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(quality_utils, "run", delayed)
    monkeypatch.setattr(
        quality_utils, "asyncio",
        SimpleNamespace(gather=asyncio.gather, timeout=lambda _: asyncio.timeout(0)),
    )
    with pytest.raises(quality_utils.QualityComparisonTimeout, match="0/3 distinct windows completed; total deadline"):
        await quality_utils.metrics("source", "output", 20)
