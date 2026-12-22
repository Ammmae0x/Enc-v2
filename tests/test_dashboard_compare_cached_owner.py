"""Do not return a stale cached compare after the active pair switches."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from aiohttp import web

from bot.web import media


@pytest.mark.parametrize("cache_type", ["live", "report"])
async def test_cached_compare_rechecks_owner_after_fingerprint(monkeypatch, tmp_path, cache_type):
    source, output = tmp_path / "source.mkv", tmp_path / "output.mkv"
    source.write_bytes(b"source")
    output.write_bytes(b"output")
    job = NS(dl=str(source), out=str(output), input_duration=2)
    successor = NS(dl=str(tmp_path / "next.mkv"), out=str(tmp_path / "next-out.mkv"), input_duration=2)
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    fp = await media._pair_fingerprint(job.dl, job.out)
    old_images = {"before": "old-source", "after": "old-output"}
    if cache_type == "live":
        media.live_comparison = ((job.dl, job.out, 2, fp, None), old_images)
    else:
        media.comparison = ((job.dl, job.out, 2, fp, "report"), old_images)

    async def switch_while_fingerprinting(*_):
        media.job_control.active = NS(stage="encode", job=successor)
        return fp

    monkeypatch.setattr(media, "_pair_fingerprint", switch_while_fingerprinting)
    with pytest.raises(web.HTTPConflict):
        await media.compare(NS(query={}))
