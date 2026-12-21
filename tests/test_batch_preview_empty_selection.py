"""Confirming a new interactive batch without files must not enqueue a no-op."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

from bot.config import _bot
from bot.utils import batch_utils


async def test_done_with_no_selected_files_does_not_stage_batch(monkeypatch):
    files, selection = [], {}
    monkeypatch.setattr(_bot, "batch_ing", [])
    monkeypatch.setattr(batch_utils, "get_preview", lambda list=False: files if list else selection)
    monkeypatch.setattr(batch_utils, "user_is_owner", lambda _: True)
    monkeypatch.setattr(batch_utils, "extract_callback_identity", lambda _: (101, 1, 1, "preview done"))
    monkeypatch.setattr(batch_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(batch_utils, "save2db", AsyncMock())
    monkeypatch.setattr(batch_utils, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    async def confirm(*args, **kwargs):
        await batch_utils.preview_actions(SimpleNamespace())

    monkeypatch.setattr(batch_utils, "edit_message", AsyncMock(side_effect=confirm))
    reply = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    event = SimpleNamespace(sender_id=101, reply=reply)
    torrent = SimpleNamespace(file_list=["Movie.mkv", "notes.txt"])
    result = await batch_utils.batch_preview(event, torrent, 1, 2, "", "", defer_save=True)
    assert result is None
    assert reply.await_args_list == [
        call("…"),
        call("No video files were selected. Batch not added."),
    ]
    batch_utils.save2db.assert_not_awaited()
    assert not files and not selection and not _bot.batch_ing
