"""A corrupt combined ETA should remain unknown, not hide queue controls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bot.config import _bot
from bot.utils import queue_query, queue_utils
from bot.utils.bot_utils import encode_info
from bot.workers.handlers import queue


def _jobs(monkeypatch):
    qids = [(1, i) for i in range(1, 5)]
    jobs = {qid: [f"neutral episode {qid[1]}.mkv"] for qid in qids}
    metadata = {qid: {"media_seconds": 1e308} for qid in qids}
    monkeypatch.setattr(_bot, "queue_meta", metadata)
    monkeypatch.setattr(_bot, "encode_history", {"records": []})
    monkeypatch.setattr(encode_info, "queue_id", None)
    monkeypatch.setattr(queue_utils, "_delivery_eta_qids", lambda: set())
    return jobs, metadata


def test_queue_totals_combined_overflow_is_unavailable(monkeypatch):
    jobs, meta = _jobs(monkeypatch)
    estimates = {}
    result = queue_utils.estimate_queue_totals(
        jobs, _precomputed=(None, 30.0, None), _estimated_jobs=estimates
    )
    assert result == {
        "job_count": 4, "eta_str": "N/A", "finish_clock": "N/A",
        "total_eta_s": None, "approx": True,
    }
    assert len(estimates) == 4
    assert all(estimate == (8.5e307, True) for estimate in estimates.values())
    assert _bot.queue_meta is meta


async def test_queue_filter_combined_overflow_keeps_matching_jobs(monkeypatch):
    jobs, meta = _jobs(monkeypatch)
    monkeypatch.setattr(queue, "get_queue", lambda: jobs)
    monkeypatch.setattr(queue, "queue_lock", asyncio.Lock())
    monkeypatch.setattr(queue, "user_is_allowed", lambda _sender: True)
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", lambda: set())
    registered = Mock(return_value="fixture")
    monkeypatch.setattr(queue_query, "register_qfilter_token", registered)
    reply = AsyncMock()
    monkeypatch.setattr(queue, "reply_message", reply)
    await queue.qfilter_cmd(SimpleNamespace(sender_id=1), "episode")
    html = reply.await_args.args[1]
    assert "3</code> match(es)" in html and "Est. Time:" in html and "N/A" in html
    assert all(f"episode {i}.mkv" in html for i in (2, 3, 4))
    assert registered.call_count == 1
    assert _bot.queue_meta is meta


async def test_queue_page_keeps_rows_after_cumulative_eta_overflow(monkeypatch):
    jobs, meta = _jobs(monkeypatch)
    rows = {
        qid: [entry[0], (123, None), ("v1", "norm", (0, "enc"), None, (True, None))]
        for qid, entry in jobs.items()
    }
    monkeypatch.setattr(_bot, "queue", rows)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(queue_utils.tg_gate, "get_cached_user", AsyncMock(
        return_value=SimpleNamespace(first_name="Fixture")
    ))
    monkeypatch.setattr(queue_utils, "logger", AsyncMock())
    message, _buttons = await queue_utils.get_queue_msg(page=1)
    assert "Queue ETA:" in message and "N/A" in message
    assert "~N/A" not in message and "All finish ~<code>N/A" not in message
    assert all(f"episode {i}.mkv" in message for i in (2, 3, 4))
    assert message.count("ETA:") >= 2
    queue_utils.logger.assert_not_awaited()
    assert _bot.queue_meta is meta
