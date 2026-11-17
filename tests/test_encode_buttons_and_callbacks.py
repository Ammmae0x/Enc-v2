"""Regression tests for encode card buttons, 200-char callback truncation, HandlerTask non-blocking dispatch, and multi-button menu conversion."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery as PyroCallbackQuery
from pyrogram.types import Chat as PyroChat
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram.types import Message as PyroMessage
from pyrogram.types import User as PyroUser
from telethon import Button, events
from telethon.tl.types import PeerChannel, UpdateBotCallbackQuery
from telethon.utils import get_peer_id

from bot import pyro
from bot.config import Config, _bot, conf
from bot.utils.bot_utils import code, decode, encode_job as ejob, get_queue
from bot.utils.callback_protocol import (
    _overflow_table,
    safe_callback_answer,
    validate_callback_data,
)
from bot.utils.msg_utils import convert_buttons_to_pyrogram
from bot.utils.tg_gate import tg_gate
from bot.workers.encoders.encode import (
    Encoder,
    _buttons_signature,
    register_encoder,
    unregister_encoder,
)
from bot.workers.handlers import e_callbacks, queue as queue_handler


@pytest.fixture(autouse=True)
def _reset_state():
    e_callbacks._handled_query_ids.clear()
    e_callbacks._recent_client_callbacks.clear()
    _overflow_table.clear()
    tg_gate.reset()
    yield
    e_callbacks._handled_query_ids.clear()
    e_callbacks._recent_client_callbacks.clear()
    _overflow_table.clear()
    tg_gate.reset()


def _make_pyro_msg(chat_id=-100777888999, msg_id=101):
    msg = PyroMessage(
        id=msg_id,
        chat=PyroChat(id=chat_id, type=ChatType.SUPERGROUP),
    )
    msg.edit = AsyncMock(return_value=msg)
    msg.edit_text = msg.edit
    msg.delete = AsyncMock(return_value=True)
    return msg


def _make_pyro_query(data: str, qid: str, msg, user_id: int):
    q = PyroCallbackQuery(
        id=str(qid),
        from_user=PyroUser(id=user_id, is_bot=False, first_name="Owner"),
        message=msg,
        chat_instance="444555666",
        data=data,
    )
    q.answer = AsyncMock(return_value=True)
    return q


def _make_tele_query(data: bytes, query_id: int, peer_id: int = 777888999, msg_id: int = 101, user_id: int = 123456789):
    peer = PeerChannel(peer_id)
    chat_id = get_peer_id(peer)
    upd = UpdateBotCallbackQuery(
        query_id=query_id,
        user_id=user_id,
        peer=peer,
        msg_id=msg_id,
        chat_instance=444555666,
        data=data,
    )
    ev = events.CallbackQuery.Event(upd, peer=peer, msg_id=msg_id)

    class _DummyTele:
        def __init__(self):
            self.loop = asyncio.get_running_loop()
            self._mb_entity_cache = {}
            self.edit_message = AsyncMock(return_value=True)

        async def __call__(self, req):
            return True

        async def get_input_entity(self, _e):
            return peer

    tc = _DummyTele()
    ev._set_client(tc)
    ev._sender_id = user_id
    ev._sender = SimpleNamespace(id=user_id, first_name="Owner")
    ev._chat_id = chat_id
    ev._input_chat = peer
    return ev, tc


async def _dispatch_pyro(query):
    for grp in (0, 99):
        for h in pyro.dispatcher.groups.get(grp, []):
            if await h.check(pyro, query):
                await h.callback(pyro, query)


@pytest.mark.asyncio
async def test_all_encode_card_and_log_buttons_work_end_to_end(tmp_path):
    """Every button on both main card and log card works cleanly on active Encoder jobs."""
    owner_id = int(conf.OWNER.split()[0])
    chat_id = get_peer_id(PeerChannel(777888999))
    msg_id = 301
    log_cid = -100666555444
    log_mid = 901
    enc_id = f"{chat_id}:{msg_id}"
    log_enc_id = f"{log_cid}:{log_mid}"

    dl_file = tmp_path / "src_episode.mkv"
    out_dir = tmp_path / "encode"
    out_dir.mkdir()
    out_file = out_dir / "out_episode.mkv"
    dl_file.write_bytes(b"a" * 2048)
    out_file.write_bytes(b"b" * 1024)

    ev_msg = _make_pyro_msg(chat_id=chat_id, msg_id=msg_id)
    log_msg = _make_pyro_msg(chat_id=log_cid, msg_id=log_mid)

    enc = Encoder(_id=enc_id, sender=SimpleNamespace(id=owner_id, first_name="Owner"), event=ev_msg, log=log_msg, sjob=True, duration=120.0)
    proc = MagicMock(pid=88881, returncode=None)
    proc.kill = MagicMock()
    proc.terminate = MagicMock()
    proc._encoder = enc
    enc.process = proc
    enc._monotonic_start = time.monotonic() - 10.0
    enc._start_time = time.time() - 10.0
    enc._input_file = str(dl_file)
    enc._output_file = str(out_file)
    enc._dl_name = dl_file.name
    enc._out_name = out_file.name
    enc._progress_state.out_time_us = 30_000_000
    enc._progress_state.speed_factor = 1.5
    enc._progress_state.speed_str = "1.5x"
    enc._progress_state.fps = 36.0
    enc._progress_state.frame = 720
    enc._progress_state.bitrate = "1200kbits/s"

    code(proc, str(dl_file), f"encode/{out_file.name}", owner_id, enc._start_time, index=enc_id)
    code(proc, str(dl_file), f"encode/{out_file.name}", owner_id, enc._start_time, index=log_enc_id)
    register_encoder(enc_id, enc)
    register_encoder(log_enc_id, enc)
    token = enc.compact_id

    orig_ejob_id = ejob.id
    ejob.id = enc_id
    try:
        # 1. pres
        q_pres = _make_pyro_query(f"pres{token}", "9001", ev_msg, owner_id)
        await _dispatch_pyro(q_pres)
        q_pres.answer.assert_awaited_once()
        assert q_pres.answer.await_args.kwargs["show_alert"] is True

        # 2. stats0, stats1 on ev_msg and stats2 on log_msg
        q_s0 = _make_pyro_query("stats0", "9002", ev_msg, owner_id)
        await _dispatch_pyro(q_s0)
        assert "25.0%" in q_s0.answer.await_args.args[0]

        q_s1 = _make_pyro_query("stats1", "9003", ev_msg, owner_id)
        await _dispatch_pyro(q_s1)
        assert "CPU:" in q_s1.answer.await_args.args[0]

        q_s2 = _make_pyro_query("stats2", "9004", log_msg, owner_id)
        await _dispatch_pyro(q_s2)
        assert "25.0%" in q_s2.answer.await_args.args[0]

        # Also test tokenized stats fallback when decode(wrong_msg_id) misses but enc matches or token resolves
        q_s0_tok = _make_pyro_query(f"stats0_{token}", "9005", _make_pyro_msg(chat_id=chat_id, msg_id=99999), owner_id)
        await _dispatch_pyro(q_s0_tok)
        assert "25.0%" in q_s0_tok.answer.await_args.args[0]

        # 3. epause and eresume toggle + refresh both event & log messages
        root_proc = MagicMock()
        root_proc.children.return_value = []
        with patch("bot.workers.encoders.encode.psutil.Process", return_value=root_proc):
            q_pause = _make_pyro_query(f"epause{token}", "9006", ev_msg, owner_id)
            await _dispatch_pyro(q_pause)
            assert enc._is_paused is True
            assert "paused" in q_pause.answer.await_args.args[0].lower()
            assert ev_msg.edit.await_count >= 1
            assert log_msg.edit.await_count >= 1

            q_resume = _make_pyro_query(f"eresume{token}", "9007", log_msg, owner_id)
            await _dispatch_pyro(q_resume)
            assert enc._is_paused is False
            assert "resumed" in q_resume.answer.await_args.args[0].lower()

        # 4. skip & jskip (both Pyrogram and Telethon)
        q_skip = _make_pyro_query(f"skip{token}", "9008", ev_msg, owner_id)
        await _dispatch_pyro(q_skip)
        assert "Cancelling" in q_skip.answer.await_args.args[0]
        assert proc.kill.called

        q_jskip = _make_pyro_query(f"jskip{token}", "9009", ev_msg, owner_id)
        await _dispatch_pyro(q_jskip)
        assert "pending jobs" in q_jskip.answer.await_args.args[0]

        ev_tele_stat, _ = _make_tele_query(b"stats0", query_id=9010, peer_id=777888999, msg_id=msg_id, user_id=owner_id)
        ev_tele_stat.answer = AsyncMock(return_value=True)
        await e_callbacks.dispatch_telethon_callback(ev_tele_stat)
        assert "25.0%" in ev_tele_stat.answer.await_args.args[0]
    finally:
        ejob.id = orig_ejob_id
        unregister_encoder(enc_id)
        unregister_encoder(log_enc_id)
        decode(enc_id, pop=True)
        decode(log_enc_id, pop=True)


@pytest.mark.asyncio
async def test_skip_jobs_not_double_wrapped():
    """skip_jobs must execute _skip_impl once without re-entering wrap_callback_handler."""
    owner_id = int(conf.OWNER.split()[0])
    enc_id = "-100112233:77"
    token = validate_callback_data  # unused; register directly below
    from bot.utils.callback_protocol import register_job_token

    token = register_job_token(enc_id)
    ev_msg = _make_pyro_msg(chat_id=-100112233, msg_id=77)
    proc = MagicMock(pid=77771, returncode=None)
    code(proc, "downloads/a.mkv", "encode/a.mkv", owner_id, time.time(), index=enc_id)

    orig_ejob_id = ejob.id
    ejob.id = enc_id
    try:
        q = _make_pyro_query(f"jskip{token}", "9101", ev_msg, owner_id)
        with patch("bot.workers.handlers.e_callbacks._skip_impl", AsyncMock(wraps=e_callbacks._skip_impl)) as m_impl, \
             patch("bot.workers.handlers.e_callbacks.LOGS") as m_logs:
            await _dispatch_pyro(q)
            m_impl.assert_awaited_once()
            assert m_impl.await_args.kwargs.get("skip_jobs") is True
            received_logs = [c for c in m_logs.info.call_args_list if "[CALLBACK RECEIVED]" in str(c)]
            assert len(received_logs) == 1
    finally:
        ejob.id = orig_ejob_id
        decode(enc_id, pop=True)


@pytest.mark.asyncio
async def test_safe_callback_answer_truncates_over_200_chars():
    """safe_callback_answer strictly truncates ASCII and emoji strings to <= 200 UTF-16 units."""
    msg = _make_pyro_msg()
    q_pyro = _make_pyro_query("pres0", "9201", msg, int(conf.OWNER.split()[0]))
    long_ascii = "A" * 260
    ok = await safe_callback_answer(q_pyro, long_ascii, show_alert=True)
    assert ok is True
    sent = q_pyro.answer.await_args.args[0]
    assert len(sent) <= 200
    assert sent.endswith("...")

    # Multi-byte supplementary emojis count as 2 UTF-16 code units each on Telegram
    long_emoji = "🎬" * 150
    q_pyro2 = _make_pyro_query("stats0", "9202", msg, int(conf.OWNER.split()[0]))
    await safe_callback_answer(q_pyro2, long_emoji, show_alert=True)
    sent_emoji = q_pyro2.answer.await_args.args[0]
    assert len(sent_emoji.encode("utf-16-le")) // 2 <= 200
    assert sent_emoji.endswith("...")

    # Telethon query truncation too
    ev_tele, _ = _make_tele_query(b"pres0", 9203)
    ev_tele.answer = AsyncMock(return_value=True)
    await safe_callback_answer(ev_tele, long_ascii, show_alert=True)
    sent_tele = ev_tele.answer.await_args.args[0]
    assert len(sent_tele) <= 200 and sent_tele.endswith("...")


@pytest.mark.asyncio
async def test_pres_fast_timeout_fallback_on_slow_anilist():
    """pres falls back to ani=False promptly if qparse/AniList stalls, instead of timing out CallbackQuery."""
    owner_id = int(conf.OWNER.split()[0])
    enc_id = "-100334455:55"
    ev_msg = _make_pyro_msg(chat_id=-100334455, msg_id=55)
    proc = MagicMock(pid=3333, returncode=None)
    code(proc, "downloads/ep1.mkv", "encode/ep1.mkv", owner_id, time.time(), index=enc_id)

    queue = get_queue()
    orig_queue = dict(queue)
    queue.clear()
    queue[(100, 1)] = ["ep1.mkv", (owner_id, None), ("v2", "f", ("tg", "None"), None, (True, None))]
    queue[(100, 2)] = ["ep2_slow_anilist.mkv", (owner_id, None), ("v2", "f", ("tg", "None"), None, (True, None))]

    async def _slow_then_fast_qparse(name, ver=None, fil=None, rdir=None, ani=True):
        if ani:
            await asyncio.sleep(5.0)
        return f"Local-{name}"

    try:
        q = _make_pyro_query("pres", "9301", ev_msg, owner_id)
        t0 = time.monotonic()
        with patch("bot.workers.handlers.e_callbacks.qparse", side_effect=_slow_then_fast_qparse):
            await e_callbacks.pres(None, q)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        ans = q.answer.await_args.args[0]
        assert "Local-ep2_slow_anilist.mkv" in ans
    finally:
        queue.clear()
        queue.update(orig_queue)
        decode(enc_id, pop=True)


@pytest.mark.asyncio
async def test_encoder_resume_failure_keeps_paused_and_updater_heals_buttons():
    """Encoder.resume() returns False if live process cannot resume, and _progress_updater syncs stale buttons."""
    owner_id = int(conf.OWNER.split()[0])
    enc_id = "-100556677:88"
    ev_msg = _make_pyro_msg(chat_id=-100556677, msg_id=88)
    enc = Encoder(_id=enc_id, sender=SimpleNamespace(id=owner_id, first_name="Owner"), event=ev_msg, duration=100.0)
    enc.process = MagicMock(pid=65432, returncode=None)
    enc._is_paused = True
    enc._pause_started_at = time.monotonic() - 5.0
    enc._init_buttons(enc.compact_id)
    register_encoder(enc_id, enc)

    try:
        # 1. Live process resume failure returns False and keeps _is_paused=True
        with patch.object(enc, "_signal_process_tree", return_value=False):
            q_res = _make_pyro_query(f"eresume{enc.compact_id}", "9401", ev_msg, owner_id)
            await e_callbacks.eresume_callback(None, q_res)
            assert enc._is_paused is True
            assert "could not resume" in q_res.answer.await_args.args[0].lower()

        # 2. If event text matches cached _last_event_text, _progress_updater STILL updates when button signature changes
        event_text, _ = enc._format_progress_messages()
        enc._last_event_text = event_text
        # Simulate stale card still showing "⏸ Pause" while encoder is paused ("▶️ Resume")
        stale_btn = [[Button.inline("⏸ Pause", data=f"epause{enc.compact_id}")]]
        enc._last_event_buttons_sig = _buttons_signature(stale_btn)
        enc._progress_interval = 0.01

        sleep_calls = 0

        async def _short_sleep(_s):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                enc.process.returncode = 0

        with patch("bot.workers.encoders.encode.asyncio.sleep", side_effect=_short_sleep):
            await enc._progress_updater()

        assert ev_msg.edit.await_count >= 1
        assert enc._last_event_buttons_sig == _buttons_signature(enc._event_buttons)
    finally:
        unregister_encoder(enc_id)


@pytest.mark.asyncio
async def test_icommands_active_tab_feedback_and_large_button_grid_conversion():
    """icommands gives immediate toast feedback on active tab clicks, and convert_buttons_to_pyrogram never drops buttons."""
    owner_id = int(conf.OWNER.split()[0])
    msg = _make_pyro_msg(chat_id=-100889900, msg_id=12)

    q_active = _make_pyro_query("icmd_queue", "9501", msg, owner_id)
    await _dispatch_pyro(q_active)
    q_active.answer.assert_awaited_once()
    assert "Queue" in q_active.answer.await_args.args[0]

    # Large 6-row grid (e.g., 12 tracks + action row + close row) + Button wrapper + InlineKeyboardMarkup
    grid = []
    for row_idx in range(6):
        grid.append([
            Button.inline(f"✅ A{row_idx * 2}", data=f"trk_t_abc_{row_idx * 2}"),
            Button.inline(f"⬜ A{row_idx * 2 + 1}", data=f"trk_t_abc_{row_idx * 2 + 1}"),
        ])
    grid.append([Button.inline("✂️ Remux", data="trk_m_abc"), Button.inline("❌ Close", data="trk_x_abc")])

    markup = convert_buttons_to_pyrogram(grid)
    assert isinstance(markup, InlineKeyboardMarkup)
    assert len(markup.inline_keyboard) == 7
    flat_cb = [b.callback_data for r in markup.inline_keyboard for b in r]
    assert "noop" not in flat_cb
    assert len(flat_cb) == 14

    # Passing existing InlineKeyboardMarkup (including non-callback switch_inline_query) preserves action without becoming "noop"
    mixed = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Switch", switch_inline_query="anime"),
            InlineKeyboardButton("Tab", callback_data="icmd_media"),
        ]
    ])
    markup2 = convert_buttons_to_pyrogram(mixed)
    assert markup2.inline_keyboard[0][0].switch_inline_query == "anime"
    assert markup2.inline_keyboard[0][0].callback_data is None
    assert markup2.inline_keyboard[0][1].callback_data == "icmd_media"

    res = await tg_gate.safe_edit_message(msg, "Tracks menu", buttons=grid, force=True, min_interval=0.0)
    assert res is not None
    assert isinstance(msg.edit.await_args.kwargs["reply_markup"], InlineKeyboardMarkup)


@pytest.mark.asyncio
async def test_handler_task_non_blocking_pencode_and_partial_dedup():
    """Default WORKERS >= 8, add_multi does not sleep synchronously, enqueue_pencode preserves FIFO without blocking, and dual-client dedup handles message=None."""
    # 1. Default WORKERS bumped cleanly when env WORKERS not explicitly pinned
    with patch.dict("os.environ", {"APP_ID": "123", "API_HASH": "abc", "BOT_TOKEN": "123:abc", "OWNER": "123"}, clear=True):
        fresh_cfg = Config()
        assert fresh_cfg.WORKERS >= 8

    # 2. enqueue_pencode_message returns immediately and executes in strict FIFO arrival order
    processed_order = []

    async def _fake_pencode(msg):
        await asyncio.sleep(0.02)
        processed_order.append(msg.id)

    m1 = SimpleNamespace(id=1)
    m2 = SimpleNamespace(id=2)
    m3 = SimpleNamespace(id=3)
    with patch.object(queue_handler, "pencode", side_effect=_fake_pencode):
        t0 = time.monotonic()
        queue_handler.enqueue_pencode_message(m1)
        queue_handler.enqueue_pencode_message(m2)
        queue_handler.enqueue_pencode_message(m3)
        assert time.monotonic() - t0 < 0.05
        await asyncio.sleep(0.15)
    assert processed_order == [1, 2, 3]

    # 3. add_multi schedules delayed task without blocking caller for 3s
    media_next = SimpleNamespace(empty=False, document=object(), video=None)
    parent_msg = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        id=10,
        _client=SimpleNamespace(get_messages=AsyncMock(return_value=media_next)),
    )
    spawned = []
    orig_track = queue_handler.track_background_task

    def _capture_task(coro, name=None):
        t = orig_track(coro, name=name)
        spawned.append(t)
        return t

    t1 = time.monotonic()
    with patch.object(queue_handler, "track_background_task", side_effect=_capture_task), \
         patch.object(queue_handler, "pencode", AsyncMock()):
        await queue_handler.add_multi(parent_msg, "2", 123456789, None)
    assert time.monotonic() - t1 < 0.2
    assert len(spawned) == 1
    for t in spawned:
        if not t.done():
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

    loop = asyncio.get_running_loop()
    worker = queue_handler._pencode_workers.pop(loop, None)
    if worker and not worker.done():
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass

    # 4. Dual-client 64-bit query_id dedup handles Pyrogram query with unhydrated message=None
    owner_id = int(conf.OWNER.split()[0])
    qid = 950000000000000099
    ev_tele, tele_c = _make_tele_query(b"ihelp", query_id=qid, peer_id=555666, msg_id=77, user_id=owner_id)
    pyro_q_unhydrated = PyroCallbackQuery(
        id=str(qid),
        from_user=PyroUser(id=owner_id, is_bot=False, first_name="Owner"),
        message=None,
        chat_instance="444",
        data="ihelp",
    )
    pyro_q_unhydrated.answer = AsyncMock(return_value=True)

    await e_callbacks.dispatch_telethon_callback(ev_tele)
    await _dispatch_pyro(pyro_q_unhydrated)
    assert tele_c.edit_message.await_count == 1
    assert pyro_q_unhydrated.answer.await_count == 0
