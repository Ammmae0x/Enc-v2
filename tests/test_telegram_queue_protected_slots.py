from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.workers.handlers import queue


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "args", "expected"),
    [
        ("sort_queue", "name asc", ["head", "a", "active", "m", "upload", "y", "z"]),
        ("move_queue", "5 1", ["head", "a", "active", "z", "upload", "y", "m"]),
        ("move_queue", "1 5", ["head", "y", "active", "a", "upload", "z", "m"]),
    ],
)
async def test_telegram_queue_reordering_keeps_every_protected_slot(
    monkeypatch, handler_name, args, expected
):
    jobs = {name: [f"{name}.mkv"] for name in ("head", "z", "active", "y", "upload", "a", "m")}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(queue.einfo, "queue_id", "active")
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", lambda: {"upload"})
    monkeypatch.setattr(queue, "user_is_allowed", lambda _user: True)
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    monkeypatch.setattr(queue, "bump_queue_version", Mock())
    persisted = []

    async def save():
        persisted.append(list(jobs))
        return True

    monkeypatch.setattr(queue, "save2db", save)
    monkeypatch.setattr("bot.workers.downloaders.dl_helpers.cancel_prefetch", Mock())
    await getattr(queue, handler_name)(SimpleNamespace(sender_id=101), args)
    assert list(jobs) == expected
    assert persisted == [expected]
