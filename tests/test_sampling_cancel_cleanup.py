import asyncio
import sys

import pytest

from bot.utils import media_sampling


@pytest.mark.asyncio
@pytest.mark.parametrize("already_exited", [False, True])
async def test_repeated_cancel_waits_for_sampling_process_cleanup(monkeypatch, already_exited):
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()
    cleanup_completed = asyncio.Event()
    slot = asyncio.Semaphore(1)

    class Process:
        returncode = 0 if already_exited else None

        @property
        def stdout(self):
            return self

        async def read(self, _):
            started.set()
            await asyncio.Future()

        def kill(self):
            assert not already_exited

        async def communicate(self):
            cleanup_started.set()
            await finish_cleanup.wait()
            self.returncode = -9
            cleanup_completed.set()
            return b"", b""

    proc = Process()

    async def spawn(*_args, **_kwargs):
        return proc

    monkeypatch.setattr(media_sampling, "_SLOT", slot)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(media_sampling.run(required=True))
    try:
        await started.wait()
        task.cancel()
        await cleanup_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert slot.locked(), "another sampler could start before reaping the first"
        assert not task.done()
    finally:
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cleanup_completed.is_set()
    assert not slot.locked()



@pytest.mark.asyncio
async def test_sampling_cancel_reaps_real_child(monkeypatch):
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    slot = asyncio.Semaphore(1)
    spawn = asyncio.create_subprocess_exec
    children = []

    async def tracked_spawn(*_args, **kwargs):
        proc = await spawn(
            sys.executable, "-u", "-c",
            "import time; print('started'); time.sleep(60)",
            **kwargs,
        )
        children.append(proc)
        communicate = proc.communicate

        async def tracked_communicate():
            cleanup_started.set()
            await cleanup_release.wait()
            return await communicate()

        proc.communicate = tracked_communicate
        started.set()
        return proc

    monkeypatch.setattr(media_sampling, "_SLOT", slot)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    task = asyncio.create_task(media_sampling.run(required=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        assert slot.locked()
        assert not task.done()
    finally:
        cleanup_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(children) == 1 and children[0].returncode is not None
    assert children[0].stdout.at_eof()
    assert not slot.locked()
