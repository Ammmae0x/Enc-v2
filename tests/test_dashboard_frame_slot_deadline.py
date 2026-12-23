"""Busy dashboard frame requests do not queue obsolete work indefinitely."""
import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web

from bot.web import media


@pytest.mark.parametrize("endpoint,probe,query,expected_kwargs", [
    ("preview", "get_all_active_encoders", {}, {}),
    ("compare", "_current_comparison_pair", {}, {"live": False}),
    ("compare", "_current_comparison_pair", {"live": "1"}, {"live": True}),
])
async def test_waiting_frame_request_expires_without_running(
    monkeypatch, endpoint, probe, query, expected_kwargs,
):
    lock = asyncio.Lock()
    monkeypatch.setattr(media, "frame_lock", lock)
    monkeypatch.setattr(media, "FRAME_SLOT_TIMEOUT", 0.015, raising=False)
    calls = []

    def probe_current(**kwargs):
        calls.append((probe, kwargs))
        return [] if endpoint == "preview" else (None, "last")

    monkeypatch.setattr(media, probe, probe_current)
    handler = getattr(media, endpoint)
    request = SimpleNamespace(query=query)
    async with lock:
        with pytest.raises(web.HTTPServiceUnavailable) as caught:
            await asyncio.wait_for(handler(request), 0.15)
        assert caught.value.headers["Retry-After"] == "1"
        assert lock.locked(), "timing out a waiter cannot release its owner's lock"
        assert not calls, "expired request never touches the active source"

    with pytest.raises(web.HTTPNotFound):
        await handler(request)
    assert calls == [(probe, expected_kwargs)]
    assert not lock.locked(), "normal exception releases admitted slot"


async def test_cancelled_frame_waiter_does_not_release_owner(monkeypatch):
    lock = asyncio.Lock()
    monkeypatch.setattr(media, "frame_lock", lock)
    async with lock:
        waiting = asyncio.create_task(media.preview(SimpleNamespace(query={})))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert lock.locked()
    assert not lock.locked()
