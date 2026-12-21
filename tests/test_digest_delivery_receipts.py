"""Do not credit a digest delivery that Telegram did not acknowledge."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.workers.auto import schedule, transcode


@pytest.fixture
def quiet_milestone(monkeypatch):
    monkeypatch.setattr(_bot, "quiet_mode", True)
    monkeypatch.setattr(_bot, "quiet_stats", {"ok": 25, "last_milestone_total": 0})
    monkeypatch.setattr(transcode, "get_queue", lambda: {(1, 12): ["queued.mkv"]})
    monkeypatch.setattr("bot.utils.queue_utils.estimate_queue_totals", lambda _: {
        "approx": True, "eta_str": "1m", "finish_clock": "08:10",
    })


@pytest.mark.parametrize("first", [None, OSError("not delivered")])
async def test_quiet_milestone_retries_after_failed_delivery(monkeypatch, quiet_milestone, first):
    sender = AsyncMock(side_effect=[first, NS(id=12)])
    monkeypatch.setattr(transcode.tg_gate, "execute", sender)

    assert await transcode._maybe_send_quiet_milestone_digest(123456) is False
    assert _bot.quiet_stats["last_milestone_total"] == 0
    assert await transcode._maybe_send_quiet_milestone_digest(123456) is True
    assert _bot.quiet_stats["last_milestone_total"] == 25
    assert await transcode._maybe_send_quiet_milestone_digest(123456) is False
    assert sender.await_count == 2


async def test_quiet_milestone_does_not_send_twice_while_pending(monkeypatch, quiet_milestone):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def send(*_args, **_kwargs):
        entered.set()
        await finish.wait()
        return NS(id=12)

    sender = AsyncMock(side_effect=send)
    monkeypatch.setattr(transcode.tg_gate, "execute", sender)
    first = asyncio.create_task(transcode._maybe_send_quiet_milestone_digest(123456))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert await asyncio.wait_for(transcode._maybe_send_quiet_milestone_digest(123456), 1) is False
    finally:
        finish.set()
        assert await asyncio.wait_for(first, 1) is True
    sender.assert_awaited_once()


async def test_daily_digest_reports_no_acknowledgement(monkeypatch):
    sender = AsyncMock(side_effect=[None, NS(id=12)])
    monkeypatch.setattr(transcode.tg_gate, "execute", sender)
    monkeypatch.setattr(conf, "LOG_CHANNEL", 123456)
    monkeypatch.setattr(schedule, "build_daily_digest_html", lambda: "sample digest")
    assert await schedule.send_daily_digest() is False
    assert await schedule.send_daily_digest() is True
    assert sender.await_count == 2


async def test_cancelled_quiet_milestone_can_retry(monkeypatch, quiet_milestone):
    sender = AsyncMock(side_effect=[asyncio.CancelledError(), NS(id=12)])
    monkeypatch.setattr(transcode.tg_gate, "execute", sender)
    with pytest.raises(asyncio.CancelledError):
        await transcode._maybe_send_quiet_milestone_digest(123456)
    assert _bot.quiet_stats["last_milestone_total"] == 0
    assert await transcode._maybe_send_quiet_milestone_digest(123456) is True
