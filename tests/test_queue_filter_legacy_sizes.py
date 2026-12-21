"""Queue filter results should stay available for restored jobs of unknown size."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import queue_query
from bot.workers.handlers import queue


@pytest.mark.parametrize("size", ["N/A", float("inf"), -512, True])
async def test_queue_filter_keeps_matching_jobs_without_a_known_size(monkeypatch, size):
    active, unknown, known = (1, 1), (1, 2), (1, 3)
    rows = {active: ["active.mkv"], unknown: ["episode 1.mkv"], known: ["episode 2.mkv"]}
    monkeypatch.setattr(queue, "get_queue", lambda: rows)
    monkeypatch.setattr(queue, "queue_lock", asyncio.Lock())
    monkeypatch.setattr(queue, "user_is_allowed", lambda _sender: True)
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", lambda: set())
    monkeypatch.setattr(queue_query, "register_qfilter_token", lambda *_: "fixture")
    monkeypatch.setattr(_bot, "queue_meta", {
        unknown: {"size_bytes": size}, known: {"size_bytes": str(2 << 20)},
    })
    monkeypatch.setattr(_bot, "encode_history", {"records": []})
    reply = AsyncMock()
    monkeypatch.setattr(queue, "reply_message", reply)
    monkeypatch.setattr(queue, "hbs", lambda value: f"bytes={value}")
    event = SimpleNamespace(sender_id=1)

    await queue.qfilter_cmd(event, "episode")
    html = reply.await_args.args[1]
    assert "episode 1.mkv" in html and "episode 2.mkv" in html
    assert f"<code>{queue.hbs(2 << 20)}</code>" in html

    await queue.qfilter_cmd(event, "size>1M")
    html = reply.await_args.args[1]
    assert "episode 1.mkv" not in html and "episode 2.mkv" in html
