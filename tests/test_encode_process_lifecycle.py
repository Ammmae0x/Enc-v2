"""Exercise the real transport as well as the cancellation window before registration."""

import asyncio
import os
import signal
import sys

import pytest

from bot.utils.process_lifecycle import reap_child, spawn_child
from bot.workers.encoders.encode import Encoder

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX session isolation")


async def test_reap_resistant_group_with_saturated_pipes():
    child = await spawn_child(
        asyncio.create_subprocess_exec,
        sys.executable,
        "-I",
        "-c",
        """
import os,signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
os.write(1,b"ready\\n")
while True:
    os.write(1,b"x"*65536)
    os.write(2,b"x"*65536)
""",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 5) == b"ready\n"
        assert os.getpgid(child.pid) == child.pid
        await asyncio.sleep(0.05)
        await asyncio.wait_for(reap_child(child, grace=0.05, drain=True), 4)
        assert child.returncode == -signal.SIGKILL
        assert child.stdout.at_eof() and child.stderr.at_eof()
    finally:
        if child.returncode is None:
            child.kill()
            await child.communicate()


async def test_cancel_during_spawn():
    ready = asyncio.Event()
    release = asyncio.Event()
    children = []

    async def delayed(*args, **kwargs):
        proc = await asyncio.create_subprocess_exec(*args, **kwargs)
        children.append(proc)
        ready.set()
        await release.wait()
        return proc

    task = asyncio.create_task(
        spawn_child(delayed, sys.executable, "-I", "-c", "import time;time.sleep(30)")
    )
    await asyncio.wait_for(ready.wait(), 5)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 4)
    assert children[0].returncode is not None


async def test_encoder_abort_joins_governor():
    enc = Encoder("test-governor")
    proc = await enc.start([sys.executable, "-I", "-c", "import time;time.sleep(30)"])
    await enc.abort_unawaited(grace_timeout=0.2)
    assert proc.returncode is not None
    assert all(
        task.done()
        for task in (
            enc._ram_task,
            enc._stdout_task,
            enc._stderr_task,
            enc._watchdog_task,
        )
    )
