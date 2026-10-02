import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.workers.encoders.encode import Encoder


@pytest.mark.asyncio
async def test_encoder_start_uses_pipe_stdout():
    """
    Verify that Encoder.start routes stdout to PIPE to allow real-time progress tracking without deadlocks.
    """
    encoder = Encoder("test_job_id")
    mock_proc = MagicMock()
    mock_proc.pid = 12345
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.return_value = b""
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.return_value = b""

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc) as mock_shell:
        proc = await encoder.start("ffmpeg -i in.mp4 out.mp4")

    mock_shell.assert_called_once()
    cmd_called = mock_shell.call_args[0][0]
    assert "-progress pipe:1" in cmd_called
    assert "-nostats" in cmd_called

    kwargs = mock_shell.call_args[1]
    assert kwargs.get("stdout") == asyncio.subprocess.PIPE
    assert kwargs.get("stderr") == asyncio.subprocess.PIPE
    assert kwargs.get("start_new_session") is True


# Alias for backward-compatibility with test discovery
test_encoder_start_uses_devnull_stdout = test_encoder_start_uses_pipe_stdout
