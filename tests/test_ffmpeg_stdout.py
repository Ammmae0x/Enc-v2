import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.workers.encoders.encode import Encoder, unregister_encoder


def _make_mock_proc(pid: int = 12345) -> MagicMock:
    mock_proc = MagicMock()
    mock_proc.pid = pid
    mock_proc.returncode = None
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.return_value = b""
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.return_value = b""
    return mock_proc


async def _cleanup_encoder_tasks(encoder: Encoder) -> None:
    for task_attr in ("_watchdog_task", "_stdout_task", "_stderr_task"):
        task = getattr(encoder, task_attr, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    unregister_encoder(encoder.enc_id)


@pytest.mark.asyncio
async def test_encoder_start_uses_pipe_stdout():
    """
    Verify that Encoder.start routes stdout/stderr to PIPE and stdin to DEVNULL
    to allow real-time progress tracking without deadlocks.
    """
    encoder = Encoder("test_job_id")
    mock_proc = _make_mock_proc(pid=12345)

    try:
        with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc) as mock_shell:
            proc = await encoder.start("ffmpeg -i in.mp4 out.mp4")

        assert proc is mock_proc
        mock_shell.assert_called_once()
        cmd_called = mock_shell.call_args[0][0]
        assert "-progress pipe:1" in cmd_called
        assert "-nostats" in cmd_called

        kwargs = mock_shell.call_args[1]
        assert kwargs.get("stdin") == asyncio.subprocess.DEVNULL
        assert kwargs.get("stdout") == asyncio.subprocess.PIPE
        assert kwargs.get("stderr") == asyncio.subprocess.PIPE
        assert kwargs.get("start_new_session") is True
    finally:
        await _cleanup_encoder_tasks(encoder)


@pytest.mark.asyncio
async def test_encoder_start_uses_devnull_stdout():
    """Verify argv list execution uses create_subprocess_exec with stdin=DEVNULL and PIPE stdout/stderr."""
    encoder = Encoder("test_job_exec_id")
    mock_proc = _make_mock_proc(pid=23456)

    try:
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_proc) as mock_exec:
            proc = await encoder.start(["ffmpeg", "-i", "in.mp4", "out.mp4"])

        assert proc is mock_proc
        mock_exec.assert_called_once()
        exec_args = mock_exec.call_args[0]
        assert "-progress" in exec_args
        assert "pipe:1" in exec_args
        assert "-nostats" in exec_args

        kwargs = mock_exec.call_args[1]
        assert kwargs.get("stdin") == asyncio.subprocess.DEVNULL
        assert kwargs.get("stdout") == asyncio.subprocess.PIPE
        assert kwargs.get("stderr") == asyncio.subprocess.PIPE
        assert kwargs.get("start_new_session") is True
    finally:
        await _cleanup_encoder_tasks(encoder)
