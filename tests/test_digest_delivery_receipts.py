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


@pytest.mark.parametrize("quiet", [True, False])
@pytest.mark.parametrize("failure", [None, OSError("not delivered")])
async def test_final_recap_preserves_counts_until_delivery_is_confirmed(monkeypatch, quiet, failure):
    monkeypatch.setattr(_bot, "quiet_mode", quiet)
    monkeypatch.setattr(_bot, "quiet_stats", {"ok": 3, "failed": 1})
    monkeypatch.setattr(_bot, "run_session", {"completed_count": 3, "failed_count": 1})
    monkeypatch.setattr(transcode, "get_queue", lambda: {})
    send = AsyncMock(side_effect=[failure, NS(id=12)])
    monkeypatch.setattr(transcode.tg_gate, "execute", send)
    handler = transcode._maybe_send_quiet_digest if quiet else transcode._maybe_send_run_recap

    assert not await handler(123456)
    assert _bot.run_session["completed_count"] == 3
    if quiet:
        assert _bot.quiet_stats["failed"] == 1

    await handler(123456)
    assert _bot.run_session["completed_count"] == 0
    if quiet:
        assert _bot.quiet_stats["failed"] == 0
    await handler(123456)
    assert send.await_count == 2


async def test_final_recap_is_not_sent_twice_while_acknowledgement_is_pending(monkeypatch):
    monkeypatch.setattr(_bot, "quiet_mode", False)
    monkeypatch.setattr(_bot, "run_session", {"completed_count": 3})
    monkeypatch.setattr(transcode, "get_queue", lambda: {})
    entered, finish = asyncio.Event(), asyncio.Event()

    async def send(*_args, **_kwargs):
        entered.set()
        await finish.wait()
        return NS(id=13)

    sender = AsyncMock(side_effect=send)
    monkeypatch.setattr(transcode.tg_gate, "execute", sender)
    first = asyncio.create_task(transcode._maybe_send_run_recap(123456))
    try:
        await entered.wait()
        assert await asyncio.wait_for(transcode._maybe_send_run_recap(123456), 0.2) is False
    finally:
        finish.set()
        assert await first is True
    sender.assert_awaited_once()


def test_mission_recap_reports_growth_instead_of_zero_savings():
    html, _ = transcode._build_mission_recap_card(
        title="Run", ok_cnt=3, fail_cnt=0, started_ts=transcode.time.time(),
        total_in_b=16 * 1024, total_out_b=24 * 1024, saved_b=0,
    )
    assert "<b>Storage Growth:</b> <code>8.0 KB</code> (<code>50.0%</code>)" in html
