"""Compare the available encoded portion if its provisional metadata is unreadable."""

import asyncio
import shutil
from types import SimpleNamespace as NS

import pytest

from bot.utils import media_profile, media_sampling
from bot.web import media


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
async def test_active_comparison_falls_back_to_encoded_progress(monkeypatch, tmp_path):
    source, output = tmp_path / "source.mkv", tmp_path / "partial.mkv"
    for path, duration in ((source, 4), (output, 1)):
        await media_sampling.run(
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=64x64:r=10:d={duration}",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            str(path),
        )
    encoder = NS(_progress_state=NS(get_processed_seconds=lambda: 0.8))
    job = NS(dl=str(source), out=str(output), input_duration=4, encode=encoder)
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    # An in-progress container may not yet expose duration/stream metadata.
    async def no_cached_profile(*_):
        return None

    async def unreadable(*_):
        raise ValueError("provisional container metadata unavailable")

    monkeypatch.setattr(media_profile, "cached_media_profile", no_cached_profile)
    monkeypatch.setattr(media_profile, "inspect_local_media", unreadable)
    real_frame = media.timed_frame
    timestamps = []

    async def measured(path, seconds):
        timestamps.append(seconds)
        return await real_frame(path, seconds)

    monkeypatch.setattr(media, "timed_frame", measured)
    response = await media.compare(NS(query={}))
    assert response.status == 200
    assert timestamps == [0.4, 0.4]
