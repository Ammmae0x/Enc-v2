"""Visual inference/cache workers must finish cleanup before another can start."""
import asyncio
import os

import pytest

from bot.utils import nsfw_visual


@pytest.mark.skipif(os.name != "posix", reason="Linux process groups")
@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["visual", "cache"])
async def test_repeated_cancel_keeps_worker_slot_until_child_reaped(monkeypatch, tmp_path, operation):
    script = tmp_path / "synthetic-worker.py"
    script.write_text("import time; print('ready', flush=True); time.sleep(60)")
    source = tmp_path / "synthetic.mkv"
    source.touch()
    slot = asyncio.Lock()
    media_slot = asyncio.Semaphore(1)
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_SLOT", slot)
    monkeypatch.setattr(nsfw_visual, "_MEDIA_SLOT", media_slot)
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)

    started, killed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    kill = nsfw_visual._stop_group
    children = []

    async def tracked_spawn(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        original = proc.communicate
        children.append((proc, original))

        read = proc.stdout.read

        async def delayed_read(size=-1):
            started.set()
            await release.wait()
            return await read(size)

        proc.stdout.read = delayed_read
        return proc

    def tracked_kill(proc):
        kill(proc)
        killed.set()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    monkeypatch.setattr(nsfw_visual, "_stop_group", tracked_kill)
    if operation == "visual":
        job = nsfw_visual.visual_score(source, {"width": 360, "height": 640, "duration": 60}, "balanced")
    else:
        job = nsfw_visual.warm_visual_model("balanced")
    task = asyncio.create_task(job)
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        await asyncio.wait_for(killed.wait(), timeout=5)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=.05)
        assert not done, "a second cancellation released the worker slot before pipe cleanup"
        assert slot.locked()
        if operation == "visual":
            assert media_slot.locked()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        for proc, original in children:
            if proc.returncode is None:
                kill(proc)
            if not proc.stdout.at_eof():
                await original()
            await proc.wait()
    assert task.cancelled()
    assert all(proc.returncode is not None and proc.stdout.at_eof() for proc, _ in children)
    assert not slot.locked() and not media_slot.locked()
