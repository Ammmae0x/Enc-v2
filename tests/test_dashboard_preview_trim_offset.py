"""Live preview seeks the original picture corresponding to encoded progress."""
import asyncio
import shutil
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from bot.utils import media_sampling
from bot.web import media


def set_preview(monkeypatch, path, *, job_path=None, owner=True):
    encoder = NS(
        dashboard_preview_id="attempt", _input_file=str(path),
        _progress_state=NS(get_processed_seconds=lambda: 1.4),
    )
    job = NS(
        dl=str(job_path or path), encode=encoder if owner else NS(),
        decisions={"source_offset": 4.5},
    )
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    return encoder, job


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
async def test_live_preview_seeks_trimmed_source_offset(monkeypatch, tmp_path):
    source = tmp_path / "source.mkv"
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10:d=8",
        "-c:v", "libx264", "-threads", "1", str(source),
    )
    set_preview(monkeypatch, source)
    timestamps = []
    real_frame = media.frame

    async def measured(path, seconds):
        timestamps.append(seconds)
        return await real_frame(path, seconds)

    monkeypatch.setattr(media, "frame", measured)
    response = await media.preview(NS(query={"preview_id": "attempt"}))
    assert response.body.startswith(b"\xff\xd8")
    assert timestamps == [5.5]
    assert response.headers["X-Frame-Seconds"] == "5.5"


@pytest.mark.parametrize("case", ["unrelated", "mux"])
async def test_preview_does_not_use_other_jobs_trim_offset(monkeypatch, tmp_path, case):
    source, intermediate = tmp_path / "source.mkv", tmp_path / "encoded.mkv"
    set_preview(
        monkeypatch, intermediate if case == "mux" else source,
        job_path=source, owner=case != "unrelated",
    )
    frame = AsyncMock(return_value=b"jpeg")
    monkeypatch.setattr(media, "frame", frame)
    response = await media.preview(NS(query={}))
    frame.assert_awaited_once_with(str(intermediate if case == "mux" else source), 1)
    assert response.headers["X-Frame-Seconds"] == "1"


async def test_changed_trim_offset_during_preview_is_not_cached(monkeypatch, tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"synthetic file")
    _, job = set_preview(monkeypatch, source)

    async def changed(path, timestamp):
        job.decisions["source_offset"] = 6
        return b"old-frame"

    monkeypatch.setattr(media, "frame", changed)
    with pytest.raises(web.HTTPConflict):
        await media.preview(NS(query={}))
    assert media.preview_cache is None


async def test_fresh_preview_does_not_reuse_frame_from_previous_trim(monkeypatch, tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"synthetic file")
    _, job = set_preview(monkeypatch, source)
    frame = AsyncMock(side_effect=[b"first", b"second"])
    monkeypatch.setattr(media, "frame", frame)
    assert (await media.preview(NS(query={}))).body == b"first"
    job.decisions["source_offset"] = 6
    response = await media.preview(NS(query={"fresh": "1"}))
    assert response.body == b"second"
    assert response.headers["X-Frame-Seconds"] == "7"
