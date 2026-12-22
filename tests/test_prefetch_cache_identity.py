"""A filename collision must never turn an unrelated file into a cache hit."""
import asyncio

import pytest

from bot.utils import msg_utils
from bot.workers.downloaders import dl_helpers


QID = (-1001, 121)


@pytest.fixture
def manager(monkeypatch):
    pm = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", pm)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(dl_helpers, "_cache_target_qid", None)
    monkeypatch.setattr(dl_helpers, "_cache_stage_path", None)
    monkeypatch.setattr(dl_helpers, "_cache_dl_path", None)
    return pm


@pytest.mark.asyncio
async def test_exact_ready_prefetch_replaces_unrelated_existing_target(tmp_path, manager):
    target = tmp_path / "same-name.mkv"
    ready = tmp_path / "exact.ready"
    target.write_bytes(b"previous job with same name")
    ready.write_bytes(b"current queue item")
    manager.register_ready(QID, str(ready), str(target), ready.stat().st_size)

    assert await msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID)
    assert target.read_bytes() == b"current queue item"
    assert not ready.exists()


@pytest.mark.asyncio
async def test_missing_exact_prefetch_does_not_claim_unrelated_file(tmp_path, manager):
    target = tmp_path / "same-name.mkv"
    target.write_bytes(b"previous unrelated job")
    assert not await msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID)
    assert target.read_bytes() == b"previous unrelated job"


@pytest.mark.asyncio
async def test_inflight_prefetch_waits_despite_stale_destination(tmp_path, manager):
    target = tmp_path / "same-name.mkv"
    ready = tmp_path / "exact.ready"
    stage = tmp_path / "exact.part"
    target.write_bytes(b"old unrelated video")

    async def complete():
        await asyncio.sleep(.02)
        ready.write_bytes(b"new correct video")
        manager.register_ready(QID, str(ready), str(target), ready.stat().st_size)

    task = asyncio.create_task(complete())
    manager.in_flight[QID] = task
    manager.stage_paths[QID] = str(stage)
    try:
        assert await asyncio.wait_for(
            msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID), timeout=3,
        )
        assert target.read_bytes() == b"new correct video"
        assert not ready.exists()
    finally:
        await task


@pytest.mark.asyncio
async def test_failed_prefetch_claim_does_not_fall_back_to_unrelated_target(tmp_path, manager, monkeypatch):
    target = tmp_path / "same-name.mkv"
    ready = tmp_path / "exact.ready"
    target.write_bytes(b"unrelated file")
    ready.write_bytes(b"correct file")
    manager.register_ready(QID, str(ready), str(target), ready.stat().st_size)

    def fail(*args, **kwargs):
        raise OSError("move failed")

    monkeypatch.setattr(manager, "claim_ready", fail)
    assert not await msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID)
    assert target.read_bytes() == b"unrelated file"
    assert ready.exists()


@pytest.mark.asyncio
async def test_self_cache_without_queue_identity_preserves_existing_input(tmp_path, manager):
    target = tmp_path / "same-name.mkv"
    target.write_bytes(b"self cached input")
    assert await msg_utils.get_cached(str(target), None, 1, None, None)
    assert target.read_bytes() == b"self cached input"


@pytest.mark.asyncio
async def test_exact_queue_does_not_adopt_other_legacy_task_with_same_name(tmp_path, manager, monkeypatch):
    target = tmp_path / "same-name.mkv"
    target.write_bytes(b"old file")
    other = (-1001, 999)
    finish = asyncio.Event()
    task = asyncio.create_task(finish.wait())
    monkeypatch.setattr(dl_helpers, "_cache_task", task)
    monkeypatch.setattr(dl_helpers, "_cache_target_qid", other)
    monkeypatch.setattr(dl_helpers, "_cache_dl_path", str(target))
    monkeypatch.setattr(dl_helpers, "_cache_stage_path", str(target))
    try:
        assert not await asyncio.wait_for(
            msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID), timeout=0.3,
        )
        assert not task.done()
        assert target.read_bytes() == b"old file"
    finally:
        finish.set()
        await task


@pytest.mark.asyncio
async def test_legacy_direct_task_proves_its_completed_target(tmp_path, manager, monkeypatch):
    target = tmp_path / "same-name.mkv"
    target.write_bytes(b"old unrelated content")

    async def complete():
        await asyncio.sleep(.02)
        target.write_bytes(b"actual new video")
        return str(target)

    task = asyncio.create_task(complete())
    monkeypatch.setattr(dl_helpers, "_cache_task", task)
    monkeypatch.setattr(dl_helpers, "_cache_target_qid", QID)
    monkeypatch.setattr(dl_helpers, "_cache_dl_path", str(target))
    monkeypatch.setattr(dl_helpers, "_cache_stage_path", str(target))
    try:
        assert await asyncio.wait_for(
            msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID), timeout=3,
        )
        assert target.read_bytes() == b"actual new video"
    finally:
        await task
