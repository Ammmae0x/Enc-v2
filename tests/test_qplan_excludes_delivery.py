"""The queue plan must not forecast a second encode for already encoded jobs."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from bot.config import _bot
from bot.workers.auto import job_control
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.handlers import media_tools


async def test_qplan_excludes_delivery_before_applying_limit(monkeypatch):
    delivered, inline, first, second = (1, 1), (1, 2), (1, 3), (1, 4)
    monkeypatch.setattr(_bot, "queue", {
        delivered: ["already uploading"], inline: ["inline delivery"],
        first: ["first pending"], second: ["second pending"],
    })
    monkeypatch.setattr(_bot, "queue_meta", {
        delivered: {"size_bytes": 20_000_000_000, "media_seconds": 4000},
        inline: {"size_bytes": 10_000_000_000, "media_seconds": 2000},
        first: {"size_bytes": 1_000_000_000, "media_seconds": 60},
        second: {"size_bytes": 2_000_000_000, "media_seconds": 120},
    })
    monkeypatch.setattr(upload_pipeline, "_in_flight_qids", {delivered})
    monkeypatch.setattr(job_control, "delivery_qids", lambda: frozenset({inline}))
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "reply_message", reply)
    await media_tools.qplan_cmd(NS(sender_id=42), "1 detail")
    message = reply.await_args.args[1]
    assert "1 jobs" in message and "Download 1.00 GB" in message
    assert "first pending" in message and "already uploading" not in message
    assert "2 encoded job(s) awaiting delivery" in message
    assert len(_bot.queue) == 4

    await media_tools.qplan_cmd(NS(sender_id=42), "all")
    message = reply.await_args.args[1]
    assert "2 jobs" in message and "Download 3.00 GB" in message


async def test_qplan_upload_only_is_not_an_empty_queue(monkeypatch):
    qid = (1, 2)
    monkeypatch.setattr(_bot, "queue", {qid: ["uploading"]})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {"size_bytes": 1000}})
    monkeypatch.setattr(upload_pipeline, "_in_flight_qids", {qid})
    monkeypatch.setattr(job_control, "delivery_qids", frozenset)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "reply_message", reply)
    await media_tools.qplan_cmd(NS(sender_id=42), "all")
    message = reply.await_args.args[1]
    assert "No jobs awaiting encoding" in message
    assert "1 encoded job(s) awaiting delivery" in message
    assert qid in _bot.queue
