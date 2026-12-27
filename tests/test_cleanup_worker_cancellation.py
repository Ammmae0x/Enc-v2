"""Workspace cleanup admission survives cancellation of its owning coroutine."""

import asyncio
import threading

import pytest

from bot.config import _bot
from bot.utils import os_utils
from bot.web import ops
from bot.workers.auto import maintenance


@pytest.mark.parametrize("entry", ["dashboard", "scheduled"])
@pytest.mark.parametrize("stage", ["workspace", "temporary"])
@pytest.mark.parametrize("repeat", [False, True])
async def test_cancelled_cleanup_keeps_admission(monkeypatch, entry, stage, repeat):
    entered = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()
    lock = asyncio.Lock()
    calls = []
    monkeypatch.setattr(maintenance, "_cleanup_lock", lock)
    monkeypatch.setattr(_bot, "orphan_cleanup_interval_hours", 6)

    def worker(name):
        calls.append(name)
        if name == stage:
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(5)
            finally:
                finished.set()
        return 1, 1024

    monkeypatch.setattr(
        os_utils, "clean_inactive_workspace_dirs", lambda **kwargs: worker("workspace")
    )
    monkeypatch.setattr(
        os_utils, "cleanup_safe_temp_files", lambda age: worker("temporary")
    )
    operation = (
        ops.ops_action("cleanup", {}) if entry == "dashboard" else maintenance.cleanup()
    )
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        if repeat:
            task.cancel()
            await asyncio.sleep(0)
        assert lock.locked(), (
            "cancelled cleanup released admission while worker still running"
        )
        assert not task.done()
        # Both entry points must reject a second scan while the first thread lives.
        with pytest.raises(ops.APIError) as exc:
            await ops.ops_action("cleanup", {})
        assert exc.value.status == 409
        await maintenance.cleanup()
        assert calls == (
            ["workspace"] if stage == "workspace" else ["workspace", "temporary"]
        )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert task.cancelled()
    assert not lock.locked()
    # Cancellation must not start the next phase if the first was interrupted.
    assert calls == (
        ["workspace"] if stage == "workspace" else ["workspace", "temporary"]
    )
    result = await ops.ops_action("cleanup", {})
    assert result["files_removed"] == 2
    assert result["reclaimed_bytes"] == 2048
