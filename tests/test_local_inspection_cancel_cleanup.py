"""Bounded FFprobe inspection cannot outlive cancelled media ownership."""
import asyncio
import sys

import pytest

from bot.utils import media_profile


async def test_repeated_local_inspection_cancel_waits_for_pipe_cleanup(monkeypatch):
    started = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()
    slot = asyncio.Lock()
    spawn = asyncio.create_subprocess_exec
    children = []

    async def tracked_spawn(*args, **kwargs):
        proc = await spawn(
            sys.executable, "-u", "-c",
            "import time; print('ready', flush=True); time.sleep(60)",
            **kwargs,
        )
        exact, read = proc.stdout.readexactly, proc.stdout.read
        children.append((proc, read))

        async def tracked_exact(size):
            started.set()
            return await exact(size)

        async def delayed_read(size=-1):
            draining.set()
            await release.wait()
            return await read(size)

        proc.stdout.readexactly = tracked_exact
        proc.stdout.read = delayed_read
        return proc

    async def inspect():
        async with slot:
            return await media_profile.inspect_local_media("synthetic.mkv")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    task = asyncio.create_task(inspect())
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(draining.wait(), 5)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        done, _ = await asyncio.wait({task}, timeout=0.05)
        assert not done, "cancel released local probe ownership before pipe cleanup"
        assert slot.locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children[0][0].returncode is not None
        assert children[0][0].stdout.at_eof()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        for proc, read in children:
            if proc.returncode is None:
                proc.kill()
            while await read(65536):
                pass
            await proc.wait()
    assert not slot.locked()
