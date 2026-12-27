"""A stopped crop probe must finish draining its child before returning."""

import asyncio
import sys

import pytest

from bot.utils import os_utils, video_filters


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["timeout", "cancel", "repeated"])
async def test_crop_probe_drains_full_stderr(monkeypatch, interruption):
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    release = asyncio.Event()
    children = []
    reads = []

    async def tracked_spawn(*args, **kwargs):
        # Use a local synthetic producer to force deterministic backpressure.
        proc = await spawn(
            sys.executable, "-u", "-c",
            "import os,time; os.write(2,b'x'*1048576); time.sleep(60)",
            **kwargs, limit=1024,
        )
        children.append(proc)
        original_read = proc.stderr.read
        reads.append(original_read)

        async def delayed_read(n=-1):
            started.set()
            await release.wait()
            return await original_read(n)

        proc.stderr.read = delayed_read
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    monkeypatch.setattr(os_utils, "_wrap_helper_ffmpeg_priority", lambda argv: argv)
    task = asyncio.create_task(video_filters._probe_crop_at_timestamp(
        "neutral.mkv", 0, timeout=1 if interruption == "timeout" else 60,
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        proc = children[0]
        async with asyncio.timeout(5):
            while len(proc.stderr._buffer) < 2048:
                await asyncio.sleep(.01)
        if interruption != "timeout":
            task.cancel()
        async with asyncio.timeout(5):
            while proc.returncode is None:
                await asyncio.sleep(.01)
        if interruption == "repeated":
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), "second cancellation abandoned child cleanup"
        release.set()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done, "stopped crop probe waited on an undrained full pipe"
        if interruption == "timeout":
            assert await task is None
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        assert proc.stderr.at_eof()
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.sleep(0)
        await asyncio.gather(task, return_exceptions=True)
        for proc, original_read in zip(children, reads):
            if not proc.stderr.at_eof():
                await original_read(-1)
            if proc.returncode is None:
                proc.kill()
            await proc.wait()


@pytest.mark.asyncio
async def test_crop_probe_keeps_early_votes(monkeypatch):
    spawn = asyncio.create_subprocess_exec

    async def tracked_spawn(*args, **kwargs):
        script = (
            "import os; os.write(2, b'crop=640:352:0:4\\n'*3 + "
            "b'x'*131072 + b'\\ncrop=640:320:0:20\\n'*2)"
        )
        return await spawn(sys.executable, "-u", "-c", script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    monkeypatch.setattr(os_utils, "_wrap_helper_ffmpeg_priority", lambda argv: argv)
    assert await video_filters._probe_crop_at_timestamp("neutral.mkv", 0) == (640, 352, 0, 4)
