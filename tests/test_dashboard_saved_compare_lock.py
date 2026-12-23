"""Saved comparisons do not wait for a new FFmpeg frame extraction."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from bot.web import media


@pytest.mark.parametrize("available", [True, False])
async def test_saved_comparison_is_independent_of_busy_frame_lock(monkeypatch, available):
    lock = asyncio.Lock()
    monkeypatch.setattr(media, "frame_lock", lock)
    saved = {"before": "before-frame", "after": "after-frame"}
    monkeypatch.setattr(media, "comparison", (("report",), saved) if available else None)
    request = SimpleNamespace(query={"saved": "1"})
    # A live preview/compare may hold the lock during several seconds of
    # FFmpeg work. A memory-only saved read must not join that queue.
    async with lock:
        if available:
            response = await asyncio.wait_for(media.compare(request), 0.2)
            assert json.loads(response.text) == saved
            assert response.headers["Cache-Control"] == media.NO_CACHE_HEADERS["Cache-Control"]
        else:
            with pytest.raises(web.HTTPNotFound):
                await asyncio.wait_for(media.compare(request), 0.2)
