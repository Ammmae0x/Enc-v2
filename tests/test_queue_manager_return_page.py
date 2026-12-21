"""Returning from Manage Queue restores the page of that Telegram message."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils import msg_utils, queue_utils
from bot.utils.ui_utils import get_button_data_str


@pytest.mark.asyncio
async def test_queue_manager_button_carries_its_origin_page(monkeypatch):
    queue = {
        (100, idx): [f"Episode_{idx}.mkv", (123, None), ("v1", "", ("1", "Single."), None, (True, ""))]
        for idx in range(1, 26)
    }
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(queue_utils, "PAGE_NO", 1)
    monkeypatch.setattr(queue_utils, "PAGES", 1)
    monkeypatch.setattr(queue_utils, "STATUS_START", 1)
    monkeypatch.setattr(queue_utils.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner")))
    _, buttons = await queue_utils.get_queue_msg(page=3)
    assert buttons
    assert get_button_data_str(buttons[-1][-1]) == "qm_open_1_3"


@pytest.mark.asyncio
async def test_queue_manager_back_uses_per_message_page_even_after_paging(monkeypatch):
    monkeypatch.setattr(_bot, "queue_manage_msgs", set())
    monkeypatch.setattr(_bot, "queue_manage_return_pages", {}, raising=False)
    monkeypatch.setattr(queue_utils, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue_utils, "extract_callback_identity", lambda q: (1, q.chat, q.message, q.data))
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(msg_utils, "edit_message", AsyncMock())
    render = Mock(return_value=("Manager", []))
    queue_page = AsyncMock(return_value=("Queue", []))
    monkeypatch.setattr(queue_utils, "render_queue_manager_page", render)
    monkeypatch.setattr(queue_utils, "get_queue_msg", queue_page)

    async def click(chat, data):
        await queue_utils.handle_queue_manage_callback(None, SimpleNamespace(chat=chat, message=8, data=data))

    await click(100, "qm_open_1_3")
    await click(101, "qm_open_1_2")
    await click(100, "qm_p_2")
    await click(100, "qm_back")
    await click(101, "qm_back")
    assert [call.args[0] for call in render.call_args_list] == [1, 1, 2]
    assert [call.kwargs for call in queue_page.await_args_list] == [{"page": 3}, {"page": 2}]
