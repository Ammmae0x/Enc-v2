"""Live-frame extraction must not release its slot before draining FFmpeg."""
import asyncio
import sys

import pytest

from bot.web import media


@pytest.mark.asyncio
@pytest.mark.parametrize("measured", [False, True])
async def test_repeated_frame_cancel_waits_for_real_child_cleanup(monkeypatch, measured):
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

    async def preview():
        async with slot:
            return await (media.timed_frame if measured else media.frame)(__file__, 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    task = asyncio.create_task(preview())
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(draining.wait(), 5)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        done, _ = await asyncio.wait({task}, timeout=0.05)
        assert not done, "cancel released the live frame slot before pipe cleanup"
        assert slot.locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children[0][0].returncode is not None
        assert children[0][0].stdout.at_eof()
        if measured:
            assert children[0][0].stderr.at_eof()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        for proc, read in children:
            if proc.returncode is None:
                proc.kill()
            while await read(65536):
                pass
            await proc.wait()
    assert task.cancelled()
    assert len(children) == 1 and children[0][0].stdout.at_eof()
    assert not slot.locked()


@pytest.mark.asyncio
async def test_frame_timeout_reaps_descendant_holding_stdout(monkeypatch):
    import os
    import time

    spawn = asyncio.create_subprocess_exec
    descendant_pids = []

    async def spawn_with_descendant(*args, **kwargs):
        proc = await spawn(
            sys.executable, "-I", "-u", "-c",
            (
                "import subprocess, sys, time; "
                "c = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(10)']); "
                "print(f'GC={c.pid}', flush=True); time.sleep(10)"
            ),
            **kwargs,
        )
        return proc

    orig_readexactly = asyncio.StreamReader.readexactly

    async def capture_and_hang(self, n):
        line = await self.readline()
        if line.startswith(b"GC="):
            descendant_pids.append(int(line[3:].strip()))
        return await orig_readexactly(self, n)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_with_descendant)
    monkeypatch.setattr(asyncio.StreamReader, "readexactly", capture_and_hang)

    t0 = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await media.timed_frame(__file__, 0)
        elapsed = time.monotonic() - t0
        assert descendant_pids, "descendant process was not spawned"
        assert elapsed < 2.0, f"frame cancel stalled waiting for descendant pipe ({elapsed:.2f}s)"
        poll_deadline = time.monotonic() + 1.0
        for pid in descendant_pids:
            while os.path.exists(f"/proc/{pid}") and time.monotonic() < poll_deadline:
                await asyncio.sleep(0.02)
            assert not os.path.exists(f"/proc/{pid}"), f"descendant pid {pid} leaked"
    finally:
        import signal

        for pid in descendant_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
