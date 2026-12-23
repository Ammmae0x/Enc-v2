"""Clear commands should evaluate protection once per non-yielding scan."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils import backup_utils
from bot.workers.handlers import queue


@pytest.fixture
def clear_context(monkeypatch):
    user = 123456789
    keys = [(91, i) for i in range(925)]
    monkeypatch.setattr(_bot, "queue", {
        key: [f"job-{key[1]}.mkv", (user, None), ("", "", ("tg", "None"), None, (True, None))]
        for key in keys
    })
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(queue.einfo, "queue_id", None)
    monkeypatch.setattr(queue, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue, "user_is_owner", lambda _: True)
    monkeypatch.setattr(queue, "_remove_jobs_locked", AsyncMock(return_value=True))
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    monkeypatch.setattr(queue, "try_delete", AsyncMock())
    monkeypatch.setattr(queue.asyncio, "sleep", AsyncMock())
    event = SimpleNamespace(sender_id=user, chat_id=91, reply=AsyncMock())
    return keys, event


async def test_large_clear_range_snapshots_protection_once(monkeypatch, clear_context):
    keys, event = clear_context
    inflight = Mock(return_value={keys[10]})
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", inflight)
    await queue.clearqueue(event, "0-924", None)
    removed = queue._remove_jobs_locked.await_args.args[0]
    assert removed == [key for key in keys if key not in {keys[0], keys[10]}]
    inflight.assert_called_once()


async def test_clear_all_preview_snapshots_protection_once(monkeypatch, clear_context):
    keys, event = clear_context
    inflight = Mock(return_value={keys[10]})
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", inflight)
    monkeypatch.setattr(queue, "create_confirmation_token", Mock(return_value="token"))
    monkeypatch.setattr(queue, "build_confirm_keyboard", Mock(return_value=[]))
    await queue.clearqueue(event, "all", None)
    assert "<code>923</code>" in queue.reply_message.await_args.args[1]
    inflight.assert_called_once()
    queue._remove_jobs_locked.assert_not_awaited()


async def test_clear_all_rechecks_protection_after_awaited_backup(monkeypatch, clear_context):
    keys, event = clear_context
    current_uploads = {keys[1]}
    inflight = Mock(side_effect=lambda: set(current_uploads))
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", inflight)
    monkeypatch.setattr(backup_utils, "sanitize_queue_snapshot", lambda q: dict(q))
    monkeypatch.setattr(backup_utils, "build_backup_payload", Mock(return_value={}))

    def backup(**kwargs):
        current_uploads.clear()
        current_uploads.add(keys[2])
        queue.einfo.queue_id = keys[5]
        return None, None

    monkeypatch.setattr(backup_utils, "save_pre_clear_backup", backup)
    await queue.clearqueue(event, "all -y", None)
    removed = queue._remove_jobs_locked.await_args.args[0]
    assert removed == [key for key in keys if key not in {keys[2], keys[5]}]
    assert inflight.call_count == 2
