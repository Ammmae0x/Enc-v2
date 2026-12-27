"""Local screenshot subprocesses must bound noisy diagnostics and reap on cancel."""
import asyncio
import sys
from unittest.mock import Mock

import pytest

from bot.utils import screenshot_utils as shots


async def test_noisy_local_frame_failure_retains_only_diagnostic_tail(tmp_path, monkeypatch):
    output = tmp_path / "frame.jpg"
    output.write_bytes(b"previous frame")
    warning = Mock()
    monkeypatch.setattr(shots.LOGS, "warning", warning)
    script = (
        "import sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_bytes(b'partial'); "
        "sys.stderr.buffer.write(b'X' * (8 * 1024 * 1024) + b'FINAL_DIAGNOSTIC'); "
        "sys.exit(1)"
    )
    monkeypatch.setattr(shots, "_wrap_screenshot_ffmpeg_priority",
                        lambda argv: [sys.executable, "-c", script, argv[-2]])
    assert not await shots._extract_frame(str(tmp_path / "fixture.mkv"), 0, str(output))
    warning.assert_called_once()
    message = warning.call_args.args[0]
    assert message.endswith("FINAL_DIAGNOSTIC")
    assert len(message) < 66 * 1024
    assert output.read_bytes() == b"previous frame"
    assert list(tmp_path.iterdir()) == [output]


async def test_live_local_frame_worker_reaped_on_cancel(tmp_path, monkeypatch):
    output = tmp_path / "frame.jpg"
    output.write_bytes(b"previous frame")
    actual_spawn = asyncio.create_subprocess_exec
    children = []
    script = (
        "import sys,time; from pathlib import Path; "
        "Path(sys.argv[1]).write_bytes(b'partial'); "
        "sys.stderr.buffer.write(b'X' * (512 * 1024)); "
        "sys.stderr.buffer.flush(); time.sleep(60)"
    )

    async def spawn(*args, **kwargs):
        proc = await actual_spawn(*args, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(shots, "_wrap_screenshot_ffmpeg_priority",
                        lambda argv: [sys.executable, "-c", script, argv[-2]])
    monkeypatch.setattr(shots.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(shots._extract_frame(str(tmp_path / "fixture.mkv"), 0, str(output)))
    try:
        async with asyncio.timeout(5):
            while not list(tmp_path.glob(".shot_*.jpg")):
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert children and children[0].returncode is not None
        assert output.read_bytes() == b"previous frame"
        assert list(tmp_path.iterdir()) == [output]
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for proc in children:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()
