"""A delayed button press from an older preview must not affect the current one."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import batch_utils


@pytest.mark.parametrize(("old_chat", "old_message"), [(-100123, 21), (-100111, 22)])
async def test_same_operator_old_cancel_does_not_cancel_new_preview(monkeypatch, old_chat, old_message):
    chat_id, message_id = -100123, 22
    files, selection = [], {}
    monkeypatch.setattr(_bot, "batch_ing", [])
    monkeypatch.setattr(batch_utils, "get_preview", lambda list=False: files if list else selection)
    monkeypatch.setattr(batch_utils, "user_is_owner", lambda _: True)
    answer = AsyncMock()
    monkeypatch.setattr(batch_utils, "safe_callback_answer", answer)
    monkeypatch.setattr(batch_utils, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    def button(chat, message, action):
        return SimpleNamespace(
            sender_id=101, data=f"preview {action}".encode(),
            message=SimpleNamespace(chat_id=chat, id=message),
        )

    async def activate_buttons(*args, **kwargs):
        selection[0] = 1
        await batch_utils.preview_actions(button(old_chat, old_message, "cancel"))
        await batch_utils.preview_actions(button(chat_id, message_id, "done"))
        await batch_utils.preview_actions(button(chat_id, message_id, "cancel"))

    monkeypatch.setattr(batch_utils, "edit_message", AsyncMock(side_effect=activate_buttons))
    event = SimpleNamespace(
        sender_id=101,
        reply=AsyncMock(return_value=SimpleNamespace(chat_id=chat_id, id=message_id, delete=AsyncMock())),
    )
    torrent = SimpleNamespace(file_list=["Movie.mkv"])
    result = await batch_utils.batch_preview(event, torrent, chat_id, 2, "", "", defer_save=True)
    assert result == [torrent, {0: 1}]
    assert answer.await_args_list[0].args[1] == "Batch preview expired or finished."
    assert answer.await_args_list[1].args[1] == "done…"
    assert answer.await_args_list[2].args[1] == "Batch preview expired or finished."
