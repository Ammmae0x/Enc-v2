import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.workers.encoders.encode import Encoder


@pytest.mark.asyncio
async def test_encoder_start_uses_pipe_stdout():
    """
    Verify that Encoder.start routes stdout to PIPE to allow progress tracking without deadlocks.
    """
    encoder = Encoder("test_job_id")
    mock_proc = MagicMock()
    mock_proc.pid = 12345

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc) as mock_shell:
        proc = await encoder.start("ffmpeg -i in.mp4 out.mp4")

    mock_shell.assert_called_once()
    kwargs = mock_shell.call_args[1]
    assert kwargs.get("stdout") == asyncio.subprocess.PIPE
    assert kwargs.get("stderr") == asyncio.subprocess.PIPE
    assert kwargs.get("start_new_session") is True
