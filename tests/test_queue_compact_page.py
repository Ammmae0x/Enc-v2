"""Long details must not hide jobs between the pages of /queue."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import queue_utils


@pytest.mark.asyncio
async def test_long_queue_page_keeps_all_indices_and_can_still_page(monkeypatch):
    queue = {
        (100, idx): [
            f'Episode {idx:02d} ' + ('Research & Development "Behind the Scenes" ' * 2),
            (123, None),
            ("v1", 'Title & Notes "Production Copy" ' * 3, ("1", "Single."), None, (True, "")),
        ]
        for idx in range(1, 13)
    }
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(queue_utils, "PAGE_NO", 1)
    monkeypatch.setattr(queue_utils, "PAGES", 1)
    monkeypatch.setattr(queue_utils, "STATUS_START", 1)
    monkeypatch.setattr(
        queue_utils.tg_gate, "get_cached_user",
        AsyncMock(return_value=SimpleNamespace(first_name='Production & Editorial "Night Crew"' * 2)),
    )
    first, buttons = await queue_utils.get_queue_msg(page=1)
    assert buttons
    assert all(f"<b>{i}.</b>" in first for i in range(1, 11))
    assert "<b>11.</b>" not in first
    assert len(first.encode("utf-16-le")) // 2 < 4096
    assert "&amp;" in first

    last, _ = await queue_utils.get_queue_msg(page=2)
    assert "<b>11.</b>" in last
