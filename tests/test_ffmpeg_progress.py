import pytest
import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
from bot.workers.encoders.encode import Encoder

@pytest.mark.asyncio
async def test_progress_parsing():
    encoder = Encoder("test_id")
    encoder.process = MagicMock()

    # Create a mock stdout that reads our fragmented inputs
    mock_stdout = AsyncMock()
    # Simulate fragmented input:
    # frame=100
    # fps=30.0
    # and so on
    mock_stdout.read.side_effect = [
        b"frame=100\nfps=30.0\n",
        b"total_size=1234567\nout_time_us=5000000\n",
        b"speed=1.50x\nprogress=con",
        b"tinue\n",
        b"" # EOF
    ]
    encoder.process.stdout = mock_stdout

    await encoder._read_stdout_stream()

    assert encoder._progress_state["frame"] == "100"
    assert encoder._progress_state["fps"] == "30.0"
    assert encoder._progress_state["total_size"] == "1234567"
    assert encoder._progress_state["out_time_us"] == "5000000"
    assert encoder._progress_state["speed"] == "1.50x"
    assert encoder._progress_state["progress"] == "continue"

@pytest.mark.asyncio
async def test_progress_updater_throttle():
    encoder = Encoder("test_id")
    encoder.process = MagicMock()
    encoder.process.returncode = None
    encoder._start_time = time.time()
    encoder._total_duration = 10.0

    encoder._progress_state = {
        "out_time_us": "5000000",
        "speed": "2.0x",
        "fps": "60",
        "frame": "300",
        "bitrate": "1000kbs"
    }

    mock_event = MagicMock()
    mock_event.edit = AsyncMock()

    # We want the loop to run once then exit
    def simulate_exit(*args, **kwargs):
        encoder.process.returncode = 0
        return True

    with patch('asyncio.sleep', new_callable=AsyncMock) as mock_sleep:
        mock_sleep.side_effect = simulate_exit
        await encoder._progress_updater("out.mp4", "Msg", 0, [], mock_event, "src.mp4")

    assert mock_event.edit.call_count >= 1
    call_args = mock_event.edit.call_args[0][0]

    assert "out.mp4" in call_args
    assert "Progress: 50.0%" in call_args
    assert "Speed: 2.0x" in call_args
