"""Regression tests for Batch 2 reliability fixes (P0-06, P0-08, P1-03, P1-05, P2-01)."""

import asyncio
import inspect
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram import errors as pyro_errors
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from telethon import errors as tele_errors

from bot.config import _bot
from bot.utils.callback_protocol import (
    _BOOT_EPOCH,
    make_callback_data,
    register_job_token,
    validate_callback_data,
)
from bot.utils.tg_gate import (
    PRIORITY_CRITICAL,
    PRIORITY_P2_NORMAL,
    TelegramGate,
)
from bot.workers.downloaders.download import Downloader
from bot.workers.uploaders.upload import Uploader


# ---------------------------------------------------------------------------
# P0-06: Client-matched FloodWait raising & dual-exception catches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_06_tg_gate_raises_client_matched_flood_error():
    gate = TelegramGate(max_concurrent=2, min_interval=0.0)
    await gate.record_flood_wait(5.0, method="edit", chat_id=-1001, msg_id=10)

    class _FakeTelethonMsg:
        __module__ = "telethon.tl.custom.message"

        async def edit(self, *args, **kwargs):
            return None

    tele_msg = _FakeTelethonMsg()
    with pytest.raises(tele_errors.FloodWaitError) as exc_info:
        await gate.execute(
            tele_msg.edit,
            "hi",
            max_wait=0.1,
            raise_on_flood=True,
            chat_id=-1001,
            msg_id=10,
            method="edit",
        )
    assert exc_info.value.seconds >= 5

    # Default AsyncMock / Pyrogram callables still raise pyro_errors.FloodWait
    pyro_callable = AsyncMock()
    with pytest.raises(pyro_errors.FloodWait):
        await gate.execute(
            pyro_callable,
            max_wait=0.1,
            raise_on_flood=True,
            chat_id=-1001,
            msg_id=10,
            method="edit",
        )


@pytest.mark.asyncio
async def test_p0_06_listqueue_handles_both_telethon_and_pyrogram_floodwait():
    from bot.workers.handlers import queue as queue_handler

    event = MagicMock()
    event.sender_id = 123456789
    event.chat_id = -1001
    event.id = 55
    event.is_channel = False
    event.is_group = False
    event2 = MagicMock()
    event2.id = 56
    event2.delete = AsyncMock()

    calls = 0

    async def fake_safe_edit(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise tele_errors.FloodWaitError(request=None, capture=1)
        if calls == 2:
            raise pyro_errors.FloodWait(value=1)
        raise RuntimeError("stop loop")

    with (
        patch.object(queue_handler, "user_is_allowed", return_value=True),
        patch.object(queue_handler, "get_queue", return_value={(1, 1): ["file.mkv", 1, ["", "", ["dl.", ""], "0", ""]]}),
        patch.object(queue_handler, "reply_message", AsyncMock(return_value=event2)),
        patch.object(queue_handler, "queue_status", AsyncMock()),
        patch.object(queue_handler, "q_dup_check", AsyncMock(return_value=False)),
        patch.object(queue_handler, "get_queue_msg", AsyncMock(return_value=("Queue", None))),
        patch.object(queue_handler, "try_delete", AsyncMock()),
        patch.object(queue_handler.tg_gate, "safe_edit_message", side_effect=fake_safe_edit),
        patch.object(queue_handler.tg_gate, "record_flood_wait", AsyncMock()) as rec_fw,
        patch.object(queue_handler.asyncio, "sleep", AsyncMock()),
    ):
        await queue_handler.listqueue(event, None, None)

    assert calls == 3
    assert rec_fw.await_count == 2


# ---------------------------------------------------------------------------
# P0-08: Single authoritative callback dispatcher for status* and preview*
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_08_no_duplicate_telethon_handlers_and_routing_preserved():
    from bot.utils import batch_utils, queue_utils
    from bot.workers.handlers.e_callbacks import dispatch_telethon_callback

    qu_src = inspect.getsource(queue_utils)
    bu_src = inspect.getsource(batch_utils)
    assert "tele.add_event_handler" not in qu_src
    assert "tele.add_event_handler" not in bu_src

    ev_status = SimpleNamespace(
        data=b"status next",
        sender_id=123456789,
        chat_id=-1001,
        message_id=10,
        id=10,
        query=SimpleNamespace(user_id=123456789),
        answer=AsyncMock(),
    )
    ev_preview = SimpleNamespace(
        data=b"preview done",
        sender_id=123456789,
        chat_id=-1001,
        message_id=11,
        id=11,
        query=SimpleNamespace(user_id=123456789),
        answer=AsyncMock(),
    )

    with (
        patch("bot.workers.handlers.e_callbacks.turn_page_callback", AsyncMock()) as m_turn,
        patch("bot.workers.handlers.e_callbacks.preview_actions_callback", AsyncMock()) as m_prev,
    ):
        await dispatch_telethon_callback(ev_status)
        await dispatch_telethon_callback(ev_preview)

    m_turn.assert_awaited_once()
    m_prev.assert_awaited_once()


# ---------------------------------------------------------------------------
# P1-03: Progress editing handles Telethon messages & preserves self.message
# ---------------------------------------------------------------------------


class _FakeTelethonMessage:
    __module__ = "telethon.tl.custom.message"

    def __init__(self):
        self.chat_id = -100123
        self.id = 77
        self.photo = False
        self.edit = AsyncMock(return_value=self)


@pytest.mark.asyncio
async def test_p1_03_telethon_progress_edit_and_preserve_self_message():
    tele_msg = _FakeTelethonMessage()
    dl = Downloader(sender=123456)
    dl.message = tele_msg
    dl.time = time.time() - 10

    start_ts = time.time() - 2.0
    await dl.progress_for_pyrogram(
        current=50 * 1024 * 1024,
        total=100 * 1024 * 1024,
        app=MagicMock(),
        ud_type="Downloading",
        message=tele_msg,
        start=start_ts,
    )
    assert tele_msg.edit.await_count == 1
    assert "buttons" in tele_msg.edit.await_args.kwargs

    # Simulate throttled gate returning None: self.message must remain intact
    with patch("bot.workers.downloaders.download.edit_progress_message", AsyncMock(return_value=None)):
        await dl.progress_for_pyrogram(
            current=100 * 1024 * 1024,
            total=100 * 1024 * 1024,
            app=MagicMock(),
            ud_type="Downloading",
            message=tele_msg,
            start=start_ts,
        )
    assert dl.message is tele_msg

    # Uploader progress also supports Telethon Message without edit_text
    tele_up_msg = _FakeTelethonMessage()
    up = Uploader(sender=123456)
    await up.progress_for_pyrogram(
        current=100 * 1024 * 1024,
        total=100 * 1024 * 1024,
        app=MagicMock(),
        ud_type="Uploading",
        message=tele_up_msg,
        start=start_ts,
        file_info="video.mkv",
    )
    assert tele_up_msg.edit.await_count == 1


# ---------------------------------------------------------------------------
# P1-05: Pacing preemption, non-blocking waits, bounded caches, safe resize
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_05_critical_priority_preempts_normal_backlog():
    gate = TelegramGate(max_concurrent=2, min_interval=2.0, jitter=0.0)
    # Seed a large normal-priority backlog in _next_allowed_time
    gate._next_allowed_time = time.monotonic() + 5.0
    gate._last_request_time = time.monotonic() - 1.0

    t0 = time.monotonic()
    res = await gate.execute(AsyncMock(return_value="urgent"), priority=PRIORITY_CRITICAL)
    elapsed = time.monotonic() - t0
    assert res == "urgent"
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_p1_05_execute_does_not_hold_semaphore_during_flood_sleep():
    gate = TelegramGate(max_concurrent=1, min_interval=0.0, jitter=0.0)
    await gate.record_flood_wait(0.4, method="send", chat_id=-100555)

    order = []

    async def slow_send():
        order.append("flooded_send")
        return "sent"

    async def other_call():
        order.append("unflooded_call")
        return "ok"

    t_flooded = asyncio.create_task(
        gate.execute(slow_send, chat_id=-100555, method="send", priority=PRIORITY_P2_NORMAL)
    )
    await asyncio.sleep(0.02)
    t_other = asyncio.create_task(
        gate.execute(other_call, method="delete", priority=PRIORITY_CRITICAL)
    )

    r_other = await t_other
    r_flooded = await t_flooded
    assert r_other == "ok"
    assert r_flooded == "sent"
    assert order[0] == "unflooded_call"


@pytest.mark.asyncio
async def test_p1_05_progress_cancel_evicts_and_media_gate_preserves_semaphore():
    gate = TelegramGate(max_concurrent=2, min_interval=0.0, edit_min_interval=0.5, progress_min_interval=0.5)
    msg = MagicMock()
    msg.chat_id = -10077
    msg.id = 88
    msg.edit = AsyncMock(return_value=msg)

    await gate.publish_progress(msg, "Step 10%", percentage=10.0, job_id="job_mem")
    await gate.publish_progress(msg, "Step 20%", percentage=20.0, job_id="job_mem")
    assert "job_mem" in gate.progress_publisher._states

    gate.cancel_progress("job_mem")
    assert "job_mem" not in gate.progress_publisher._states

    # Bounded _message_states
    gate._max_cache_size = 5
    for idx in range(10):
        m = MagicMock()
        m.chat_id = -1001
        m.id = idx + 1
        m.edit = AsyncMock(return_value=m)
        await gate.safe_edit_message(m, f"Msg {idx}", min_interval=0.0)
    assert len(gate._message_states) <= 5

    # Semaphore identity preserved across configure()
    old_dl_sem = gate.media_gate._dl_semaphore
    gate.media_gate.configure(download_concurrency=4, getfile_min_interval=0.05)
    assert gate.media_gate._dl_semaphore is old_dl_sem

    # _getfile_lock is not held while sleeping in getfile_slot
    async def enter_and_check():
        async with gate.media_gate.getfile_slot():
            return gate.media_gate._getfile_lock.locked()

    results = await asyncio.gather(enter_and_check(), enter_and_check())
    assert all(locked is False for locked in results)


# ---------------------------------------------------------------------------
# P2-01: Boot-epoch scoped callback tokens and folder control token
# ---------------------------------------------------------------------------


def test_p2_01_epoch_scoped_tokens_and_aliases():
    tok = register_job_token("-100999:123")
    assert tok.startswith(f"{_BOOT_EPOCH}_")
    cb = make_callback_data("skip", "-100999:123")
    assert cb == f"skip{tok}"
    assert len(cb.encode("utf-8")) <= 64

    oversized = "very_long_callback_" + ("x" * 80)
    alias = validate_callback_data(oversized)
    assert alias.startswith(f"cbo_{_BOOT_EPOCH}_")
    assert len(alias.encode("utf-8")) <= 64

    from bot.workers.handlers import rebut

    upload_src = inspect.getsource(rebut.en_upload)
    assert 'data="skip0"' not in upload_src
    assert 'make_callback_data("skip"' in upload_src
