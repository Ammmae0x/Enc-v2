"""STT cancellation gives its local supervisor time to reap its own worker."""
import asyncio
import os
import sys
from pathlib import Path

import psutil
import pytest

from bot.utils.sample_utils import run_subprocess_exec

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker sessions")


@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_cancel_cooperating_stt_supervisor_reaps_detached_worker(tmp_path, repeat_cancel):
    pidfile = tmp_path / "worker.pid"
    started_cleanup = tmp_path / "cleaning"
    cleaned = tmp_path / "cleaned"
    script = tmp_path / "supervisor.py"
    script.write_text(
        """import os, signal, subprocess, sys, time
from pathlib import Path
pidfile, started, cleaned = map(Path, sys.argv[1:])
worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                          start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def stop(*_):
    started.touch()
    time.sleep(0.15)
    worker.terminate()
    worker.wait()
    cleaned.touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
pidfile.write_text(str(worker.pid))
while True:
    time.sleep(0.05)
"""
    )
    task = asyncio.create_task(run_subprocess_exec(
        [sys.executable, str(script), str(pidfile), str(started_cleanup), str(cleaned)],
        timeout=20, graceful_stop_s=3,
    ))
    worker = None
    try:
        async with asyncio.timeout(5):
            while not pidfile.exists():
                await asyncio.sleep(0.02)
        worker = psutil.Process(int(pidfile.read_text()))
        task.cancel()
        if repeat_cancel:
            async with asyncio.timeout(5):
                while not started_cleanup.exists():
                    await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleaned.exists(), "supervisor exited before worker cleanup"
        assert not worker.is_running()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if worker is not None and worker.is_running():
            worker.kill()  # exact synthetic worker only; no other process
