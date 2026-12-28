import asyncio
import sys
from types import SimpleNamespace

import pytest

from bot.utils import sample_utils
from bot.utils.os_utils import enshell


@pytest.mark.asyncio
@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
@pytest.mark.parametrize("runner", ["sample", "shell"])
@pytest.mark.parametrize("interruption", ["cancel", "repeated", "timeout"])
async def test_interruption_with_full_pipe_reaps_and_drains_child(monkeypatch, pipe, interruption, runner):
    children = []
    read_started = asyncio.Event()
    release_reader = asyncio.Event()
    pipe_full = asyncio.Event()
    timeout_calls = []
    real_wait_for = asyncio.wait_for
    spawn = asyncio.create_subprocess_exec
    original_reads = []

    async def tracked_spawn(*args, **kwargs):
        # Small stream-reader limit makes backpressure deterministic.
        proc = await spawn(*args, **kwargs, limit=1024)
        children.append(proc)
        stream = getattr(proc, pipe)
        original_read = stream.read
        original_reads.append(original_read)

        async def delayed_read(n):
            read_started.set()
            await release_reader.wait()
            return await original_read(n)

        stream.read = delayed_read
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    descriptor = 1 if pipe == "stdout" else 2
    command = [
        sys.executable, "-u", "-c",
        f"import os,time; os.write({descriptor},b'x'*1048576); time.sleep(60)"
    ]
    async def timeout_after_backpressure(waiter, timeout):
        # Exercise a REAL asyncio deadline after the pipe is demonstrably
        # full, not after a fixed two-second guess about scheduling speed.
        timeout_calls.append(timeout)
        await real_wait_for(pipe_full.wait(), timeout=5)
        return await real_wait_for(waiter, timeout=0.05)

    async def timed_shell():
        shell_task = asyncio.create_task(enshell(command))
        try:
            return await timeout_after_backpressure(shell_task, 2)
        finally:
            if not shell_task.done():
                shell_task.cancel()
                await asyncio.gather(shell_task, return_exceptions=True)

    if runner == "shell":
        operation = timed_shell() if interruption == "timeout" else enshell(command)
    else:
        if interruption == "timeout":
            # Only the sample helper's wait_for is adapted; the real
            # timeout/cancellation, subprocess, pipes and reaping all run.
            monkeypatch.setattr(
                sample_utils, "asyncio",
                SimpleNamespace(**{**vars(asyncio), "wait_for": timeout_after_backpressure}),
            )
        operation = sample_utils.run_subprocess_exec(
            command, timeout=2 if interruption == "timeout" else 300
        )
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(read_started.wait(), timeout=5)
        proc = children[0]
        # Let the actual child fill the small reader buffer and block on its pipe.
        async with asyncio.timeout(5):
            while len(getattr(proc, pipe)._buffer) < 2048:
                await asyncio.sleep(.01)
        if interruption == "timeout":
            pipe_full.set()
            async with asyncio.timeout(5):
                while proc.returncode is None:
                    await asyncio.sleep(.01)
        else:
            task.cancel()
            await asyncio.sleep(.05)
            if interruption == "repeated":
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
        release_reader.set()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done, "canceled reader left the child wait blocked on a full pipe"
        with pytest.raises(TimeoutError if interruption == "timeout" else asyncio.CancelledError):
            await task
        assert proc.returncode is not None
        assert timeout_calls == ([2] if interruption == "timeout" else [])
        assert proc.stdout.at_eof()
        assert proc.stderr.at_eof()
    finally:
        release_reader.set()
        for proc, original_read in zip(children, original_reads):
            if not task.done():
                await original_read(-1)
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
