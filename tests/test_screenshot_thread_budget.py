"""Each concurrent screenshot must honor its decoder and filter budget."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import screenshot_utils


@pytest.mark.parametrize("threads", [1, 2])
async def test_screenshot_caps_decoder_filter_and_encoder(monkeypatch, tmp_path, threads):
    calls = []

    class Process:
        returncode = 0

        def __init__(self):
            self.stdout = AsyncMock()
            self.stdout.read.return_value = b""
            self.stderr = AsyncMock()
            self.stderr.read.return_value = b""

        async def wait(self):
            return self.returncode

    async def process(*args, **kwargs):
        calls.append(args)
        Path(args[-2]).write_bytes(b"fixture")
        return Process()

    monkeypatch.setattr(screenshot_utils, "_helper_screenshot_threads_and_conc", lambda: (threads, 2))
    monkeypatch.setattr(screenshot_utils, "_wrap_screenshot_ffmpeg_priority", lambda args: args)
    monkeypatch.setattr(screenshot_utils.asyncio, "create_subprocess_exec", process)
    output = tmp_path / "frame.jpg"
    assert await screenshot_utils._extract_frame("clip.mp4", 0.5, str(output))
    argv, = calls
    i = argv.index("-i")
    before, after = argv[:i], argv[i + 2:]
    assert before[before.index("-threads") + 1] == str(threads)
    assert before[before.index("-filter_threads") + 1] == str(threads)
    assert after[after.index("-threads") + 1] == str(threads)
    assert output.read_bytes() == b"fixture"
