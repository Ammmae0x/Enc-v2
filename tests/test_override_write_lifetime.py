"""Local preset override rollback must finish before its caller releases ownership."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import preset_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_exists", [False, True])
async def test_repeated_cancel_during_write_restores_previous_value(tmp_path, monkeypatch, previous_exists):
    target = tmp_path / "override.txt"
    if previous_exists:
        target.write_bytes(b"original")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    lock = asyncio.Lock()
    save = AsyncMock(return_value=True)

    def write(path, value):
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5)
            Path(path).write_text(value)
            return True
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(preset_utils, "atomic_write_text", write)

    async def owned():
        async with lock:
            return await preset_utils.persist_override(str(target), "candidate", "ffmpeg", save)

    task = asyncio.create_task(owned())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert lock.locked()
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 5)
        with pytest.raises(asyncio.CancelledError):
            await task
    save.assert_not_awaited()
    assert not lock.locked()
    if previous_exists:
        assert target.read_bytes() == b"original"
    else:
        assert not target.exists()


@pytest.mark.asyncio
async def test_cancel_during_rollback_keeps_lock_until_original_restored(tmp_path, monkeypatch):
    target = tmp_path / "override.txt"
    target.write_bytes(b"original")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    lock = asyncio.Lock()

    def rollback(path, previous):
        assert previous == b"original"
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5)
            Path(path).write_bytes(previous)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(preset_utils, "atomic_write_bytes", rollback)
    save = AsyncMock(return_value=False)

    async def owned():
        async with lock:
            return await preset_utils.persist_override(str(target), "candidate", "ffmpeg", save)

    task = asyncio.create_task(owned())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert target.read_bytes() == b"candidate\n"
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert lock.locked()
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 5)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not lock.locked() and target.read_bytes() == b"original"


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [False, True])
@pytest.mark.parametrize("previous_exists", [False, True])
async def test_normal_preset_save_preserves_commit_or_rollback(tmp_path, success, previous_exists):
    target = tmp_path / "override.txt"
    if previous_exists:
        target.write_bytes(b"original")
    save = AsyncMock(return_value=success)
    result = await preset_utils.persist_override(str(target), "candidate", "ffmpeg", save)
    assert result is success
    save.assert_awaited_once_with("candidate", "ffmpeg")
    if success:
        assert target.read_bytes() == b"candidate\n"
    elif previous_exists:
        assert target.read_bytes() == b"original"
    else:
        assert not target.exists()
