"""Extra video-packet verification shares the existing local media tool limit."""
import asyncio

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
async def test_trim_packet_probe_waits_for_existing_media_tool_slot(monkeypatch):
    entered = asyncio.Event()

    async def run_probe(*args, **kwargs):
        entered.set()
        return 0, "1.0,1.0,1024\n", ""

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", run_probe)
    async with sample_utils.get_media_tool_semaphore():
        pending = asyncio.create_task(sample_utils._output_has_video_packet("synthetic.mkv"))
        await asyncio.sleep(0)
        assert not entered.is_set()
    assert await pending is True
    assert entered.is_set()
