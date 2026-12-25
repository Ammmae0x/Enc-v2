"""Pause-after-current must not start another local job while delivery drains."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot, conf
from bot.startup import after, before
from bot.utils import queue_utils
from bot.utils.tg_gate import tg_gate
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers


@pytest.mark.parametrize("disarm", [False, True])
async def test_armed_worker_waits_at_job_boundary(monkeypatch, disarm):
    monkeypatch.setattr(_bot, "pause_after_current", True)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "shutting_down", False)
    monkeypatch.setattr(_bot, "abtest_active", False, raising=False)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(conf, "OWNER", "")  # no owner notifications in local test
    pause = Mock()
    monkeypatch.setattr(before.entime, "pause_indefinitely", pause)

    delivery_active = True
    sleeps = []

    async def wait(seconds):
        nonlocal delivery_active
        sleeps.append(seconds)
        delivery_active = False
        if disarm:
            _bot.pause_after_current = False
        elif len(sleeps) >= 2:
            _bot.shutting_down = True

    async def process_next():
        _bot.shutting_down = True

    worker = AsyncMock(side_effect=process_next)
    monkeypatch.setattr(after, "thing", worker)
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: delivery_active)
    monkeypatch.setattr(tg_gate, "get_flood_wait_remaining", lambda: 0)
    monkeypatch.setattr(transcode, "get_next_processable_job", lambda _queue: ((1, 2), None))
    monkeypatch.setattr(after, "asyncio", SimpleNamespace(
        sleep=wait, current_task=asyncio.current_task, CancelledError=asyncio.CancelledError,
    ))

    await after.something()
    assert sleeps and sleeps[0] == 1, "the next job must wait while the current delivery is active"
    if disarm:
        worker.assert_awaited_once()
        pause.assert_not_called()
        assert not _bot.paused
    else:
        worker.assert_not_awaited()
        pause.assert_called_once()
        assert 0 in _bot.paused
        assert not _bot.pause_after_current
