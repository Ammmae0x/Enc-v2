"""Briefly busy media probes should not needlessly skip visual classification."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from bot.utils import nsfw_visual


@pytest.fixture
def scan(tmp_path, monkeypatch):
    source = tmp_path / "media.mp4"
    source.touch()
    profile = {"duration": 60, "width": 1920, "height": 1080,
               "video_streams": [{"duration": "60"}]}
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual, "_SLOT", asyncio.Lock())
    monkeypatch.setattr(nsfw_visual, "_MEDIA_SLOT", asyncio.Semaphore(1))
    monkeypatch.setattr(nsfw_visual, "_MEDIA_SLOT_WAIT", 0.2)
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda required: True)
    async def model(*args):
        assert nsfw_visual._MEDIA_SLOT.locked()
        return [0.96]
    worker = AsyncMock(side_effect=model)
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    return source, profile, worker


async def test_scan_can_wait_for_short_probe_without_overlap(scan):
    source, profile, worker = scan
    await nsfw_visual._MEDIA_SLOT.acquire()
    task = asyncio.create_task(nsfw_visual.visual_score(source, profile, "balanced"))
    await asyncio.sleep(0.02)
    worker.assert_not_awaited()
    assert nsfw_visual.scan_status() is None
    nsfw_visual._MEDIA_SLOT.release()
    assert await asyncio.wait_for(task, 1) == 0.96
    worker.assert_awaited_once()
    assert not nsfw_visual._MEDIA_SLOT.locked()


async def test_long_probe_skips_with_no_lingering_cooldown(scan, monkeypatch):
    source, profile, worker = scan
    monkeypatch.setattr(nsfw_visual, "_MEDIA_SLOT_WAIT", 0.03)
    async with nsfw_visual._MEDIA_SLOT:
        assert await asyncio.wait_for(nsfw_visual.visual_score(source, profile, "balanced"), 0.5) is None
        worker.assert_not_awaited()
    assert nsfw_visual._failed_until == {}
    assert await nsfw_visual.visual_score(source, profile, "balanced") == 0.96


async def test_memory_is_rechecked_after_waiting(scan, monkeypatch):
    source, profile, worker = scan
    free = [True]
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda required: free[0])
    await nsfw_visual._MEDIA_SLOT.acquire()
    task = asyncio.create_task(nsfw_visual.visual_score(source, profile, "balanced"))
    await asyncio.sleep(0.02)
    assert nsfw_visual._SLOT.locked()
    free[0] = False
    nsfw_visual._MEDIA_SLOT.release()
    assert await asyncio.wait_for(task, 1) is None
    worker.assert_not_awaited()
    assert not nsfw_visual._MEDIA_SLOT.locked()
    assert nsfw_visual._failed_until == {}


async def test_cancelling_while_waiting_leaves_other_sampler_owned(scan):
    source, profile, worker = scan
    async with nsfw_visual._MEDIA_SLOT:
        task = asyncio.create_task(nsfw_visual.visual_score(source, profile, "thorough"))
        await asyncio.sleep(0.02)
        assert nsfw_visual._SLOT.locked()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert nsfw_visual._MEDIA_SLOT.locked()
        assert not nsfw_visual._SLOT.locked()
        worker.assert_not_awaited()
    assert await nsfw_visual.visual_score(source, profile, "thorough") == 0.96
