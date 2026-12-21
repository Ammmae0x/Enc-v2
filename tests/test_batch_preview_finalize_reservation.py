"""A batch still owns its preview data until finalization has copied it."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import batch_utils


@pytest.mark.parametrize("choice", ["done", "cancel"])
async def test_preview_finalize_reserves_data_until_cleanup(monkeypatch, choice):
    files, selection = [], {}
    shown, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(_bot, "batch_ing", [])
    monkeypatch.setattr(batch_utils, "get_preview", lambda list=False: files if list else selection)
    monkeypatch.setattr(batch_utils, "user_is_owner", lambda _: True)
    monkeypatch.setattr(batch_utils, "extract_callback_identity", lambda _: (101, 1, 1, f"preview {choice}"))
    monkeypatch.setattr(batch_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(batch_utils, "edit_message", AsyncMock())
    monkeypatch.setattr(batch_utils, "logger", AsyncMock())

    async def wait_after_render(delay):
        if asyncio.current_task().get_name() != "first-preview":
            raise RuntimeError("A second preview should have been refused before starting.")
        if delay == 5:
            selection[0] = 1
            shown.set()
            await release.wait()

    monkeypatch.setattr(batch_utils, "asyncio", SimpleNamespace(sleep=wait_after_render))
    first = SimpleNamespace(sender_id=101, reply=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    second = SimpleNamespace(sender_id=101, reply=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    original = SimpleNamespace(file_list=["original.mkv"])
    replacement = SimpleNamespace(file_list=["second.mkv"])
    first_task = asyncio.create_task(
        batch_utils.batch_preview(first, original, 1, 1, "", "", defer_save=True),
        name="first-preview",
    )
    try:
        await asyncio.wait_for(shown.wait(), timeout=2)
        await batch_utils.preview_actions(SimpleNamespace())
        assert await batch_utils.batch_preview(second, replacement, 1, 2, "", "", defer_save=True) is None
    finally:
        release.set()
        result = await asyncio.wait_for(first_task, timeout=2)
    second.reply.assert_awaited_once_with("`Cannot edit two batches simultaneously.`")
    assert result == ([original, {0: 1}] if choice == "done" else None)
    assert not files and not selection and not _bot.batch_ing
