"""Cancel direct URL inspection without leaking its owned scratch directory."""
import asyncio
import shutil
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import public_http
from bot.web import intake


async def test_probe_cancel_waits_for_new_scratch_dir_then_cleans(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=50 << 30))
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url",
                        AsyncMock(return_value="https://example.invalid/video.mp4"))
    request = AsyncMock()
    monkeypatch.setattr(public_http, "request", request)
    started, release, finished = asyncio.Event(), threading.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    original = tempfile.mkdtemp
    created = []

    def slow_create(*args, **kwargs):
        path = Path(original(*args, **kwargs)).resolve()
        created.append(path)
        loop.call_soon_threadsafe(started.set)
        try:
            if not release.wait(3):
                raise TimeoutError("synthetic directory creation did not resume")
            return str(path)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(tempfile, "mkdtemp", slow_create)
    task = asyncio.create_task(intake.probe_url({"url": "https://example.invalid/video.mp4"}))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert created[0].is_dir()
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done(), "creation result must remain owned until cleanup"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), 1)
    assert not created[0].exists()
    request.assert_not_called()
