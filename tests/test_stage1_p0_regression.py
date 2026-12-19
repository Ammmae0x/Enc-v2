"""Regression tests for Stage 1 fixes: P0-A1, P0-A2, P0-A3, NEW-01, NEW-02."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import dl_pause, queue_lock
from bot.config import _bot
from bot.utils import bot_utils
from bot.utils.bot_utils import (
    acquire_pause_lease,
    get_pause_status,
    release_pause_lease_now,
)
from bot.utils.tg_gate import TelegramGate
from bot.workers.handlers import manage
from bot.workers.handlers import queue as queue_handler


@pytest.fixture(autouse=True)
def _clean_stage1_state():
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    bot_utils._PAUSE_LEASES.clear()
    _bot.queue_status.clear()
    yield
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    bot_utils._PAUSE_LEASES.clear()
    _bot.queue_status.clear()


# ---------------------------------------------------------------------------
# P0-A1: pencode() -> save2db() must NOT deadlock on queue_lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_a1_pencode_with_unmocked_save2db_no_deadlock():
    """Calling pencode() with real save2db() (only storage I/O stubbed) completes within timeout."""
    msg = MagicMock()
    msg.chat.id = 12345
    msg.from_user.id = 123456789
    msg.id = 1001
    msg.document = None
    msg.video = MagicMock()
    msg.reply = AsyncMock()

    saved_calls = []

    def fake_save_lcl(db, snap, meta_snap=None):
        saved_calls.append((db, dict(snap)))
        return True

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True), \
         patch("bot.workers.handlers.queue.get_var", return_value=True), \
         patch("bot.workers.handlers.queue.get_filename", return_value="ep01.mkv"), \
         patch("bot.workers.handlers.queue.add_multi", AsyncMock()), \
         patch("bot.utils.db_utils.database", None), \
         patch("bot.utils.db_utils.save2db_lcl", side_effect=fake_save_lcl):
        await asyncio.wait_for(queue_handler.pencode(msg), timeout=2.0)

    assert not queue_lock.locked()
    assert (12345, 1001) in _bot.queue
    assert len(saved_calls) == 1
    assert saved_calls[0][0] == "queue"
    assert (12345, 1001) in saved_calls[0][1]


@pytest.mark.asyncio
async def test_p0_a1_pencode_duplicate_does_not_persist_and_concurrent_safe():
    """Concurrent pencode calls for same file serialize cleanly, persist once, and do not deadlock."""
    def make_msg(mid):
        m = MagicMock()
        m.chat.id = 12345
        m.from_user.id = 123456789
        m.id = mid
        m.document = None
        m.video = MagicMock()
        m.reply = AsyncMock(return_value=m)
        m.edit = AsyncMock(return_value=m)
        return m

    saved_calls = []

    def fake_save_lcl(db, snap, meta_snap=None):
        saved_calls.append((db, dict(snap)))
        return True

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True), \
         patch("bot.workers.handlers.queue.get_var", return_value=True), \
         patch("bot.workers.handlers.queue.get_filename", return_value="same.mkv"), \
         patch("bot.workers.handlers.queue.add_multi", AsyncMock()), \
         patch("bot.workers.handlers.queue.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(edit=AsyncMock()))), \
         patch("bot.workers.handlers.queue.tg_gate.execute", AsyncMock()), \
         patch("bot.utils.db_utils.database", None), \
         patch("bot.utils.db_utils.save2db_lcl", side_effect=fake_save_lcl):
        await asyncio.wait_for(
            asyncio.gather(
                queue_handler.pencode(make_msg(2001)),
                queue_handler.pencode(make_msg(2002)),
            ),
            timeout=2.0,
        )

    assert len(_bot.queue) == 1
    assert len(saved_calls) == 1
    assert not queue_lock.locked()


# ---------------------------------------------------------------------------
# P0-A2: listqueue() -> get_queue_msg() must NOT deadlock on queue_lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_a2_listqueue_with_unmocked_get_queue_msg_no_deadlock():
    """listqueue() calls unmocked get_queue_msg() cleanly without self-deadlocking queue_lock."""
    _bot.queue[(1, 1)] = ["Active.mkv", (123, None), ("1", "none", ("tg", "none"), None, (True, None))]
    _bot.queue[(1, 2)] = ["Pending.mkv", (123, None), ("1", "none", ("tg", "none"), None, (True, None))]

    ev = MagicMock()
    ev.sender_id = 123456789
    ev.chat_id = 1
    ev.id = 50
    ev.is_channel = False
    ev.is_group = False

    status_reply = MagicMock()
    status_reply.id = 51
    status_reply.chat_id = 1
    status_reply.delete = AsyncMock()

    rendered_texts = []

    async def stop_after_render(msg, text, **kwargs):
        rendered_texts.append(text)
        raise RuntimeError("exit loop cleanly")

    with patch.object(queue_handler, "user_is_allowed", return_value=True), \
         patch.object(queue_handler, "reply_message", AsyncMock(return_value=status_reply)), \
         patch.object(queue_handler, "queue_status", AsyncMock()), \
         patch.object(queue_handler, "q_dup_check", AsyncMock(return_value=False)), \
         patch.object(queue_handler, "try_delete", AsyncMock()), \
         patch("bot.utils.queue_utils.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Alice"))), \
         patch.object(queue_handler.tg_gate, "safe_edit_message", side_effect=stop_after_render), \
         patch.object(queue_handler.asyncio, "sleep", AsyncMock()):
        await asyncio.wait_for(queue_handler.listqueue(ev, None, None), timeout=2.0)

    assert len(rendered_texts) == 1
    assert "Pending.mkv" in rendered_texts[0]
    assert not queue_lock.locked()


@pytest.mark.asyncio
async def test_p0_a2_enleech_single_does_not_return_raw_task():
    """enleech/enleech2 must track listqueue background tasks and not return a raw Task object."""
    _bot.queue[(1, 10)] = ["Head.mkv", (123, None), ("1", "none", ("tg", "none"), None, (True, None))]

    ev = MagicMock()
    ev.sender_id = 123456789
    ev.chat_id = 1
    ev.id = 20
    ev.is_reply = False
    ev.reply_to = None
    ev.client = MagicMock()
    ev.reply = AsyncMock(return_value=MagicMock(id=21, chat_id=1))

    fake_dl = SimpleNamespace(error=None, name="ep2.mkv", count=1, file_list=["ep2.mkv"])

    with patch.object(_bot, "sas", True), \
         patch.object(queue_handler, "user_is_allowed", return_value=True), \
         patch.object(queue_handler, "get_leech_name", AsyncMock(return_value=fake_dl)), \
         patch.object(queue_handler, "save2db", AsyncMock()), \
         patch.object(queue_handler, "listqueue", AsyncMock()):
        ret = await asyncio.wait_for(
            queue_handler.enleech(ev, "https://example.com/ep2.mkv", ev.client),
            timeout=2.0,
        )

    assert ret is None
    await asyncio.sleep(0)
    assert (1, 20) in _bot.queue


# ---------------------------------------------------------------------------
# P0-A3: dl_pause ownership, exit paths, cancellation & /pause off distinction
# ---------------------------------------------------------------------------


def _make_multi_reply_event(messages):
    rep = MagicMock()
    rep.id = messages[0].id
    rep.file = None
    ev = MagicMock()
    ev.sender_id = 123456789
    ev.chat_id = 1
    ev.id = 99
    ev.is_reply = True
    ev.reply_to = None
    ev.reply_to_msg_id = rep.id
    ev.get_reply_message = AsyncMock(return_value=rep)
    ev.reply = AsyncMock(return_value=ev)
    ev.client = MagicMock()
    ev.client.get_messages = AsyncMock(side_effect=messages)
    return ev


@pytest.mark.asyncio
async def test_p0_a3_enleech_and_enleech2_release_dl_pause_on_empty_and_cancel():
    """Empty uri in multi-reply and task cancellation must both release dl_pause cleanly."""
    for is_qbit in (False, True):
        _bot.queue.clear()
        _bot.paused.clear()
        bot_utils._PAUSE_LEASES.clear()

        m1 = MagicMock(id=100, empty=False, text="https://example.com/ep1.mkv", reply=AsyncMock())
        m2 = MagicMock(id=101, empty=False, text="", reply=AsyncMock())
        ev = _make_multi_reply_event([m1, m2])
        fake_dl = SimpleNamespace(error=None, name="ep1.mkv", count=1, file_list=["ep1.mkv"])

        if not is_qbit:
            with patch.object(_bot, "sas", True), \
                 patch.object(queue_handler, "user_is_allowed", return_value=True), \
                 patch.object(queue_handler, "get_leech_name", AsyncMock(return_value=fake_dl)), \
                 patch.object(queue_handler, "save2db", AsyncMock()), \
                 patch.object(queue_handler.asyncio, "sleep", AsyncMock()):
                await queue_handler.enleech(ev, "2", ev.client)
        else:
            with patch.object(_bot, "sqs", True), \
                 patch.object(queue_handler, "user_is_allowed", return_value=True), \
                 patch.object(queue_handler, "get_torrent", AsyncMock(return_value=fake_dl)), \
                 patch.object(queue_handler, "save2db", AsyncMock()), \
                 patch.object(queue_handler.asyncio, "sleep", AsyncMock()):
                await queue_handler.enleech2(ev, "2", ev.client)

        assert dl_pause not in _bot.paused
        assert not bot_utils._PAUSE_LEASES

    # Cancellation during second iteration must still clean up dl_pause synchronously
    m1 = MagicMock(id=100, empty=False, text="https://example.com/ep1.mkv", reply=AsyncMock())
    m2 = MagicMock(id=101, empty=False, text="https://example.com/ep2.mkv", reply=AsyncMock())
    ev = _make_multi_reply_event([m1, m2])
    fake_dl = SimpleNamespace(error=None, name="ep1.mkv", count=1, file_list=["ep1.mkv"])

    async def fake_get_leech_name(uri):
        if "ep2" in uri:
            raise asyncio.CancelledError()
        return fake_dl

    with patch.object(_bot, "sas", True), \
         patch.object(queue_handler, "user_is_allowed", return_value=True), \
         patch.object(queue_handler, "get_leech_name", side_effect=fake_get_leech_name), \
         patch.object(queue_handler, "save2db", AsyncMock()), \
         patch.object(queue_handler.asyncio, "sleep", AsyncMock()):
        with pytest.raises(asyncio.CancelledError):
            await queue_handler.enleech(ev, "2", ev.client)

    assert dl_pause not in _bot.paused
    assert not bot_utils._PAUSE_LEASES


@pytest.mark.asyncio
async def test_p0_a3_concurrent_leases_and_user_pause_isolation():
    """Concurrent dl_pause holders do not clear each other prematurely and preserve user pause 0."""
    # Genuine user pause active first
    bot_utils.pause(status=0)
    tok1 = acquire_pause_lease(dl_pause)
    tok2 = acquire_pause_lease(dl_pause)

    assert _bot.paused == [0, dl_pause]
    assert get_pause_status() == 0

    # Releasing tok1 keeps dl_pause because tok2 still owns it
    assert release_pause_lease_now(tok1) is True
    assert dl_pause in _bot.paused
    assert 0 in _bot.paused

    # Releasing tok2 clears dl_pause ONLY, preserving user pause 0
    assert release_pause_lease_now(tok2) is True
    assert dl_pause not in _bot.paused
    assert _bot.paused == [0]

    # /pause distinguishes genuine user pause vs active/stale dl_pause
    ev = MagicMock(sender_id=123456789)
    ev.reply = AsyncMock()
    _bot.paused.clear()
    tok3 = acquire_pause_lease(dl_pause)
    with patch.object(manage, "user_is_owner", return_value=True):
        await manage.pause(ev, None, None)
        assert "dl_pause" in ev.reply.await_args.args[0]
        await manage.pause(ev, "off", None)
        assert "Cannot unpause" in ev.reply.await_args.args[0]
        assert dl_pause in _bot.paused
    release_pause_lease_now(tok3)

    # Simulate orphaned dl_pause without active lease -> /pause off clears stale state cleanly
    _bot.paused.append(dl_pause)
    with patch.object(manage, "user_is_owner", return_value=True):
        await manage.pause(ev, "off", None)
        assert dl_pause not in _bot.paused


# ---------------------------------------------------------------------------
# NEW-01 & NEW-02: TelegramGate reliability & media FloodWait isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new01_tg_gate_early_sleep_wakeup_and_concurrent_extension_no_drop():
    """
    Simulate early timer wakeups & concurrent FloodWait re-arming.
    Requests must execute reliably and NEVER silently drop returning None with raise_on_flood=True.
    """
    gate = TelegramGate(max_concurrent=4, min_interval=0.0)
    await gate.record_flood_wait(0.08, method="send")

    orig_sleep = asyncio.sleep
    woken_early = False

    async def jittery_sleep(sec):
        nonlocal woken_early
        if not woken_early and sec > 0.02:
            woken_early = True
            await orig_sleep(sec * 0.4)
            return
        await orig_sleep(sec)

    call_count = 0

    async def rpc():
        nonlocal call_count
        call_count += 1
        return "executed"

    with patch("bot.utils.tg_gate.asyncio.sleep", side_effect=jittery_sleep):
        res = await asyncio.wait_for(
            gate.execute(rpc, method="send", max_retries=1, raise_on_flood=True),
            timeout=2.0,
        )

    assert res == "executed"
    assert call_count == 1


@pytest.mark.asyncio
async def test_new01_tg_gate_exhausted_cooldown_raises_with_raise_on_flood():
    """If cooldown wait budget is exceeded while raise_on_flood=True, must raise FloodWait, never None."""
    gate = TelegramGate(max_concurrent=2, min_interval=0.0)
    await gate.record_flood_wait(0.05, method="send")

    async def always_bump(*args, **kwargs):
        await gate.record_flood_wait(0.2, method="send")
        return True

    from pyrogram import errors as pyro_errors
    called = 0

    async def never_should_run():
        nonlocal called
        called += 1
        return "ok"

    with patch.object(gate, "wait_if_flooded", side_effect=always_bump):
        with pytest.raises(pyro_errors.FloodWait):
            await gate.execute(never_should_run, method="send", raise_on_flood=True)

    assert called == 0


@pytest.mark.asyncio
async def test_new01_tg_gate_20x_shared_floodwait_stress():
    """Execute 20 consecutive shared-FloodWait calls to confirm 0 intermittent None drops."""
    gate = TelegramGate(max_concurrent=5, min_interval=0.0)
    for i in range(20):
        gate.reset()
        await gate.record_flood_wait(0.05, method="send")

        async def ok(idx=i):
            return f"done-{idx}"

        res = await gate.execute(ok, method="send")
        assert res == f"done-{i}"


@pytest.mark.asyncio
async def test_new02_media_floodwait_isolated_from_control_plane():
    """download_media / reply_video / upload_media cooldowns must stay scoped to media only."""
    gate = TelegramGate(max_concurrent=2, min_interval=1.0, jitter=0.0)

    await gate.record_flood_wait(120.0, method="download_media")
    await gate.record_flood_wait(60.0, method="reply_document")
    await gate.record_flood_wait(90.0, method="upload_media")

    assert gate.is_flooded(method="media") is True
    assert gate.is_flooded(method="download_media") is True
    assert gate.is_flooded(method="reply_video") is True
    # Control plane & global floodwait remain completely unblocked
    assert gate.is_flooded() is False
    assert gate.get_flood_wait_remaining() == 0.0
    assert gate.is_flooded(method="send") is False
    assert gate.is_flooded(method="edit") is False
    # Control pacer interval must not escalate due to media chunk flow-control waits
    assert gate._current_interval == 1.0

    # Unknown method still sets global cooldown cleanly
    await gate.record_flood_wait(5.0)
    assert gate.is_flooded() is True
