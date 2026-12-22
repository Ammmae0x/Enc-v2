"""Inspect the exact ready cache receipt rather than ambiguous display names."""
import asyncio
import shutil
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import media_profile, media_sampling
from bot.web import api
from bot.workers.downloaders import dl_helpers


@pytest.fixture
def cached_job(monkeypatch, tmp_path):
    first, second = (1, 1), (1, 2)
    name = "Episode.mkv"
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(_bot, "queue", {first: [name], second: [name]})
    monkeypatch.setattr(_bot, "queue_meta", {second: {"width": 1920, "height": 1080}})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", list)
    path = tmp_path / "queue-id.ready"
    return manager, first, second, name, path


async def test_ready_cache_inspection_uses_exact_queue_receipt(cached_job):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    manager, first, second, name, path = cached_job
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=128x96:r=10:d=2",
        "-c:v", "libx264", "-threads", "1", "-f", "matroska", str(path),
    )
    manager.register_ready(second, str(path), str(path.parent / name), path.stat().st_size)

    data = await api.inspect_queue_job({"id": api.identity(second)})
    assert data["probed"] is True
    assert data["inspection"]["video"]["resolution"] == "128x96"
    assert (await api.inspect_queue_job({"id": api.identity(first)}))["probed"] is False
    assert str(path) not in str(data)
    assert path.exists() and second in manager.ready


async def test_ready_receipt_discarded_during_probe_falls_back(monkeypatch, cached_job):
    manager, _, second, name, path = cached_job
    path.write_bytes(b"ready")
    manager.register_ready(second, str(path), str(path.parent / name), 5)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def probe(*_args, **_kwargs):
        entered.set()
        await resume.wait()
        return {"video": {"resolution": "128x96"}}

    monkeypatch.setattr(media_profile, "build_media_inspection", probe)
    task = asyncio.create_task(api.inspect_queue_job({"id": api.identity(second)}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        manager._promoting[second] = object()
    finally:
        resume.set()
        data = await task
    assert not data["probed"]
    assert data["inspection"]["video"]["resolution"] == "1920x1080"


async def test_mismatched_size_or_promoting_receipt_is_not_probed(monkeypatch, cached_job):
    manager, _, second, name, path = cached_job
    path.write_bytes(b"ready")
    manager.register_ready(second, str(path), str(path.parent / name), 99)
    probe = AsyncMock()
    monkeypatch.setattr(media_profile, "build_media_inspection", probe)
    assert not (await api.inspect_queue_job({"id": api.identity(second)}))["probed"]
    manager.register_ready(second, str(path), str(path.parent / name), 5)
    manager._promoting[second] = object()
    assert not (await api.inspect_queue_job({"id": api.identity(second)}))["probed"]
    probe.assert_not_awaited()


async def test_replaced_receipt_with_same_file_does_not_return_old_probe(monkeypatch, cached_job):
    manager, _, second, name, path = cached_job
    path.write_bytes(b"ready")
    manager.register_ready(second, str(path), str(path.parent / name), 5)

    async def probe(*_args, **_kwargs):
        # The file still has its original stat identity, but the receipt no
        # longer belongs to the inspected snapshot.
        manager.register_ready(second, str(path), str(path.parent / name), 5)
        return {"video": {"resolution": "128x96"}}

    monkeypatch.setattr(media_profile, "build_media_inspection", probe)
    data = await api.inspect_queue_job({"id": api.identity(second)})
    assert not data["probed"]
    assert data["inspection"]["video"]["resolution"] == "1920x1080"
