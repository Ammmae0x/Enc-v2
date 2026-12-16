"""
Comprehensive regression tests for dual-client callback navigation, interactive menu
edit throttling, CallbackQuery key extraction, and complete inline button route coverage.
"""

import ast
import asyncio
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery as PyroCallbackQuery
from pyrogram.types import Chat as PyroChat
from pyrogram.types import InlineKeyboardMarkup
from pyrogram.types import Message as PyroMessage
from pyrogram.types import User as PyroUser
from telethon import events
from telethon.tl.types import PeerChannel, UpdateBotCallbackQuery
from telethon.utils import get_peer_id

from bot import pyro
from bot.config import conf
from bot.utils.bot_utils import code, decode
from bot.utils.callback_protocol import (
    _overflow_table,
    extract_callback_identity,
    normalize_callback_data,
    validate_callback_data,
)
from bot.utils.msg_utils import extract_chat_id, extract_message_id
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import get_button_data
from bot.workers.handlers import e_callbacks


@pytest.fixture(autouse=True)
def _reset_callback_state():
    e_callbacks._handled_query_ids.clear()
    e_callbacks._recent_client_callbacks.clear()
    yield
    e_callbacks._handled_query_ids.clear()
    e_callbacks._recent_client_callbacks.clear()


class _DummyTelethonClient:
    """Minimal Telethon-like client supporting CallbackQuery.Event edit/answer without unawaited coroutine warnings."""

    def __init__(self, loop, peer):
        self.loop = loop
        self._peer = peer
        self._mb_entity_cache = {}
        self.edit_message = AsyncMock(return_value=True)
        self.rpc_calls = []

    async def __call__(self, request):
        self.rpc_calls.append(request)
        return True

    async def get_input_entity(self, _entity):
        return self._peer


def _make_pyro_message(chat_id=-1000000123456, msg_id=42):
    msg = PyroMessage(
        id=msg_id,
        chat=PyroChat(id=chat_id, type=ChatType.SUPERGROUP),
    )
    msg.edit = AsyncMock(return_value=msg)
    msg.edit_text = msg.edit
    return msg


def _make_pyro_query(data: str, query_id: str, message: PyroMessage, user_id=123456789, first_name="Ammar"):
    q = PyroCallbackQuery(
        id=str(query_id),
        from_user=PyroUser(id=user_id, is_bot=False, first_name=first_name),
        message=message,
        chat_instance="111222333",
        data=data,
    )
    q.answer = AsyncMock(return_value=True)
    return q


def _make_tele_event(data: bytes, query_id: int, peer_id=999888, msg_id=42, user_id=123456789, first_name="Ammar"):
    peer = PeerChannel(peer_id)
    chat_id = get_peer_id(peer)
    upd = UpdateBotCallbackQuery(
        query_id=query_id,
        user_id=user_id,
        peer=peer,
        msg_id=msg_id,
        chat_instance=111222333,
        data=data,
    )
    ev = events.CallbackQuery.Event(upd, peer=peer, msg_id=msg_id)
    tele_client = _DummyTelethonClient(asyncio.get_running_loop(), peer)
    ev._set_client(tele_client)
    ev._sender_id = user_id
    ev._sender = SimpleNamespace(id=user_id, first_name=first_name)
    ev._chat_id = chat_id
    ev._input_chat = peer
    return ev, tele_client


async def _dispatch_pyro_groups(query):
    """Simulate Pyrogram Dispatcher across Group 0 and Group 99."""
    for group_num in (0, 99):
        for handler in pyro.dispatcher.groups.get(group_num, []):
            if await handler.check(pyro, query):
                await handler.callback(pyro, query)


@pytest.mark.asyncio
async def test_rapid_help_commands_back_back_pyrogram_real_types():
    """
    Rapid (<1s) Help -> Commands -> Back -> Back navigation on real Pyrogram CallbackQuery
    must edit every screen even with a 30s TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL and never
    trigger Group 99 fallback_callback_handler or misidentify the owner as unauthorized.
    """
    orig_interval = conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL
    orig_edit_min = tg_gate._edit_min_interval
    conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = 30.0
    tg_gate.configure(min_interval=0.0, jitter=0.0, edit_min_interval=30.0)
    try:
        chat_id = -1000000123456
        msg = _make_pyro_message(chat_id=chat_id, msg_id=42)
        clicks = [
            ("ihelp", "700000000000000001"),
            ("icommands", "700000000000000002"),
            ("ihelp", "700000000000000003"),
            ("beck", "700000000000000004"),
        ]
        queries = []
        for cb_data, qid in clicks:
            q = _make_pyro_query(cb_data, qid, msg, user_id=int(conf.OWNER.split()[0]), first_name="Ammar")
            queries.append(q)
            await _dispatch_pyro_groups(q)

        # All 4 interactive edits executed without being throttled by the 30s window
        assert msg.edit.await_count == 4

        # Step 1: Help screen
        help_call = msg.edit.await_args_list[0]
        assert "Video Encoder Bot" in help_call.args[0]
        help_markup = help_call.kwargs["reply_markup"]
        assert isinstance(help_markup, InlineKeyboardMarkup)
        assert [b.callback_data for row in help_markup.inline_keyboard for b in row] == ["icommands", "beck"]

        # Step 2: Commands screen (tabbed category keyboard + Back -> ihelp)
        cmd_call = msg.edit.await_args_list[1]
        assert "All above commands" in cmd_call.args[0]
        cmd_markup = cmd_call.kwargs["reply_markup"]
        assert isinstance(cmd_markup, InlineKeyboardMarkup)
        assert [b.callback_data for row in cmd_markup.inline_keyboard for b in row] == [
            "icmd_queue",
            "icmd_media",
            "icmd_config",
            "icmd_admin",
            "icmd_all",
            "ihelp",
        ]

        # Step 3: Back to Help
        assert "Video Encoder Bot" in msg.edit.await_args_list[2].args[0]

        # Step 4: Back to Start (recognizes Pyrogram from_user and owner permission)
        start_text = msg.edit.await_args_list[3].args[0]
        assert "Hi Ammar" in start_text
        assert "ready to encode videos" in start_text
        assert "not allowed" not in start_text

        # Message state keyed by (chat_id, message_id), never by query_id
        assert (chat_id, 42) in tg_gate._message_states
        for _, qid in clicks:
            assert (chat_id, int(qid)) not in tg_gate._message_states

        # fallback_callback_handler must NEVER have fired
        for q in queries:
            for call in q.answer.await_args_list:
                ans_txt = call.args[0] if call.args else call.kwargs.get("text", "")
                assert "Action unrecognized or expired." not in str(ans_txt)
    finally:
        conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = orig_interval
        tg_gate.configure(edit_min_interval=orig_edit_min)


@pytest.mark.asyncio
async def test_rapid_help_commands_back_back_telethon_real_event():
    """
    Rapid (<1s) Help -> Commands -> Back -> Back navigation on real Telethon CallbackQuery.Event
    must edit every screen using message_id=42 (not query_id) and never hit fallback.
    """
    orig_interval = conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL
    orig_edit_min = tg_gate._edit_min_interval
    conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = 30.0
    tg_gate.configure(min_interval=0.0, jitter=0.0, edit_min_interval=30.0)
    try:
        owner_id = int(conf.OWNER.split()[0])
        canon_chat_id = get_peer_id(PeerChannel(999888))
        clicks = [
            (b"ihelp", 800000000000000001),
            (b"icommands", 800000000000000002),
            (b"ihelp", 800000000000000003),
            (b"beck", 800000000000000004),
        ]
        clients = []
        for cb_data, qid in clicks:
            ev, tele_client = _make_tele_event(cb_data, query_id=qid, peer_id=999888, msg_id=42, user_id=owner_id)
            clients.append((ev, tele_client))
            await e_callbacks.dispatch_telethon_callback(ev)

        assert all(c.edit_message.await_count == 1 for _, c in clients)

        # Verify each edit targeted msg_id=42 and never query_id
        for ev, tele_client in clients:
            edit_args = tele_client.edit_message.await_args.args
            assert edit_args[1] == 42
            assert edit_args[1] != ev.id

        # Verify icommands passed 2D tabbed button rows with ihelp Back button
        cmd_kwargs = clients[1][1].edit_message.await_args.kwargs
        assert isinstance(cmd_kwargs["buttons"], list)
        assert isinstance(cmd_kwargs["buttons"][0], list)
        assert [get_button_data(b) for row in cmd_kwargs["buttons"] for b in row] == [
            b"icmd_queue",
            b"icmd_media",
            b"icmd_config",
            b"icmd_admin",
            b"icmd_all",
            b"ihelp",
        ]

        # Verify beck rendered Start text for owner
        beck_text = clients[3][1].edit_message.await_args.args[2]
        assert "Hi Ammar" in beck_text
        assert "ready to encode videos" in beck_text

        # State key uses canonical (chat_id, 42), never query_id
        assert (canon_chat_id, 42) in tg_gate._message_states
        for _, qid in clicks:
            assert (canon_chat_id, qid) not in tg_gate._message_states
    finally:
        conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = orig_interval
        tg_gate.configure(edit_min_interval=orig_edit_min)


@pytest.mark.asyncio
async def test_dual_client_same_64bit_query_id_deduplicated_no_fallback():
    """
    When Telegram delivers the same 64-bit query_id to both Telethon and Pyrogram,
    the callback runs exactly once regardless of arrival order and Group 99 never fires.
    """
    tg_gate.configure(min_interval=0.0, jitter=0.0, edit_min_interval=30.0)
    owner_id = int(conf.OWNER.split()[0])
    canon_chat_id = get_peer_id(PeerChannel(555666))

    # Order A: Telethon first, Pyrogram second
    qid_a = 910000000000000001
    ev_a, tele_client_a = _make_tele_event(b"ihelp", query_id=qid_a, peer_id=555666, msg_id=77, user_id=owner_id)
    pyro_msg_a = _make_pyro_message(chat_id=canon_chat_id, msg_id=77)
    pyro_q_a = _make_pyro_query("ihelp", str(qid_a), pyro_msg_a, user_id=owner_id)

    await e_callbacks.dispatch_telethon_callback(ev_a)
    await _dispatch_pyro_groups(pyro_q_a)

    assert tele_client_a.edit_message.await_count == 1
    assert pyro_msg_a.edit.await_count == 0
    assert pyro_q_a.answer.await_count == 0

    # Order B: Pyrogram first, Telethon second
    qid_b = 910000000000000002
    pyro_msg_b = _make_pyro_message(chat_id=canon_chat_id, msg_id=78)
    pyro_q_b = _make_pyro_query("ihelp", str(qid_b), pyro_msg_b, user_id=owner_id)
    ev_b, tele_client_b = _make_tele_event(b"ihelp", query_id=qid_b, peer_id=555666, msg_id=78, user_id=owner_id)

    await _dispatch_pyro_groups(pyro_q_b)
    await e_callbacks.dispatch_telethon_callback(ev_b)

    assert pyro_msg_b.edit.await_count == 1
    assert tele_client_b.edit_message.await_count == 0
    assert len(pyro_q_b.answer.await_args_list) == 1


def _collect_ast_callback_samples():
    """Scan every Button.inline / InlineKeyboardButton / make_callback_data call in bot/."""
    samples = set()
    bot_root = pathlib.Path("bot")
    for py_file in sorted(bot_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

        # Map self.<attr> string constants (e.g. self.callback_data = "cancel_download")
        self_attrs = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        self_attrs[target.attr] = node.value.value

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = ""
            if isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            elif isinstance(node.func, ast.Name):
                func_name = node.func.id

            target_expr = None
            if func_name in ("inline", "InlineKeyboardButton", "ui_button", "_styled_ikb"):
                for kw in node.keywords:
                    if kw.arg in ("data", "callback_data"):
                        target_expr = kw.value
                        break
                if target_expr is None and len(node.args) >= 2 and func_name != "ui_button":
                    target_expr = node.args[1]
            elif func_name == "make_callback_data":
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    samples.add(f"{node.args[0].value}tok_1")
                    continue

            if target_expr is None:
                continue

            if isinstance(target_expr, ast.Constant):
                if isinstance(target_expr.value, bytes):
                    samples.add(target_expr.value.decode("utf-8"))
                elif isinstance(target_expr.value, str):
                    samples.add(target_expr.value)
            elif (
                isinstance(target_expr, ast.Attribute)
                and isinstance(target_expr.value, ast.Name)
                and target_expr.value.id == "self"
                and target_expr.attr in self_attrs
            ):
                samples.add(self_attrs[target_expr.attr])
            elif isinstance(target_expr, ast.JoinedStr):
                parts = []
                for val in target_expr.values:
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        parts.append(val.value)
                    else:
                        parts.append("sample123")
                samples.add("".join(parts))

    # Include protocol utility/overflow samples and known dynamic forms
    samples.add("noop")
    samples.add("cancel_dl 12345")
    return sorted(samples)


@pytest.mark.asyncio
async def test_ast_all_inline_buttons_match_group0_and_telethon_dispatcher():
    """
    Programmatic audit: every inline button callback string defined in bot/ must match
    both Pyrogram Group 0 regex filters and dispatch_telethon_callback routing.
    """
    samples = _collect_ast_callback_samples()
    assert len(samples) >= 20
    for expected in (
        "ihelp",
        "icommands",
        "beck",
        "back",
        "dl_info",
        "more 0",
        "more 1",
        "cancel_download",
        "cancel_upload",
        "qpage_sample123",
        "qm_open_1",
        "preview done",
        "stats0",
        "stats1",
        "stats2",
    ):
        assert expected in samples

    msg = _make_pyro_message()
    group0_handlers = pyro.dispatcher.groups.get(0, [])
    assert len(group0_handlers) >= 19

    for idx, cb_str in enumerate(samples):
        q = _make_pyro_query(cb_str, f"920000000{idx}", msg)
        matched_group0 = [h for h in group0_handlers if await h.check(pyro, q)]
        assert matched_group0, f"Callback {cb_str!r} matched NO Pyrogram Group 0 handler"

        resolved = e_callbacks._resolve_callback_handler(normalize_callback_data(cb_str))
        assert resolved is not None, f"Callback {cb_str!r} has NO route in dispatch_telethon_callback"

    # Overflow alias cbo_* from validate_callback_data routes in both Group 0 and Telethon
    oversized = "skip" + ("9" * 80)
    alias = validate_callback_data(oversized)
    assert alias.startswith("cbo_")
    try:
        q_alias = _make_pyro_query(alias, "92999999999", msg, user_id=int(conf.OWNER.split()[0]))
        matched_alias = [h for h in group0_handlers if await h.check(pyro, q_alias)]
        assert len(matched_alias) == 1
        assert matched_alias[0].callback is e_callbacks.overflow_callback_router

        with patch("bot.workers.handlers.e_callbacks.clean_old_message", AsyncMock()) as m_clean:
            await _dispatch_pyro_groups(q_alias)
            m_clean.assert_awaited_once()
        # Real skip answered once with stale job alert and Group 99 fallback NEVER fired
        assert q_alias.answer.await_count == 1
        ans_text = q_alias.answer.await_args.args[0]
        assert "Action unrecognized or expired." not in ans_text
        assert "Job not found" in ans_text
    finally:
        _overflow_table.pop(alias, None)


@pytest.mark.asyncio
async def test_safe_edit_message_and_identity_key_extraction_callback_query_vs_message():
    """
    Verify CallbackQuery.id (query_id) is never mistaken for message_id in key extraction,
    extract_callback_identity, or Telethon download/encode job lookups.
    """
    tg_gate.configure(min_interval=0.0, jitter=0.0, edit_min_interval=0.0)
    canon_chat_id = get_peer_id(PeerChannel(555))

    # 1. Pyrogram CallbackQuery with huge numeric query.id and message.id=42
    pyro_msg = _make_pyro_message(chat_id=canon_chat_id, msg_id=42)
    pyro_q = _make_pyro_query("ihelp", "987654321012345", pyro_msg)
    assert extract_chat_id(pyro_q) == canon_chat_id
    assert extract_message_id(pyro_q) == 42
    uid, cid, mid, data = extract_callback_identity(pyro_q)
    assert (uid, cid, mid, data) == (123456789, canon_chat_id, 42, "ihelp")

    await tg_gate.safe_edit_message(pyro_q, "Updated via query")
    assert (canon_chat_id, 42) in tg_gate._message_states
    assert (canon_chat_id, 987654321012345) not in tg_gate._message_states

    # 2. Pyrogram Message directly
    await tg_gate.safe_edit_message(pyro_msg, "Updated via message")
    assert (canon_chat_id, 42) in tg_gate._message_states

    # 3. Telethon CallbackQuery.Event with ev.id=987654321012345 and ev.message_id=42
    ev, tele_client = _make_tele_event(b"more 0", query_id=987654321012345, peer_id=555, msg_id=42, user_id=123456789)
    assert extract_chat_id(ev) == canon_chat_id
    assert extract_message_id(ev) == 42
    assert extract_callback_identity(ev) == (123456789, canon_chat_id, 42, "more 0")

    job_id = f"{canon_chat_id}:42"
    mock_dl = MagicMock()
    mock_dl.sender = 123456789
    mock_dl.is_cancelled = False
    mock_dl.display_dl_info = False
    mock_dl.path = "/tmp/video.mkv"
    mock_dl.file_name = "video.mkv"
    mock_dl.time = 1000.0
    mock_dl.uri = None
    code(mock_dl, index=job_id)

    try:
        # more 0 / dl_info / back / cancel_download on Telethon must find job_id instead of query_id
        with patch("bot.workers.handlers.e_callbacks.file_exists", return_value=False), \
             patch("bot.workers.handlers.e_callbacks.clean_old_message", AsyncMock()) as m_clean:
            await e_callbacks.dispatch_telethon_callback(ev)
            assert m_clean.await_count == 0
            assert len(tele_client.rpc_calls) == 1
            req = tele_client.rpc_calls[0]
            assert "Download not found" not in req.message
            assert "video.mkv" in req.message

            ev_info, _ = _make_tele_event(b"dl_info", query_id=987654321012346, peer_id=555, msg_id=42)
            await e_callbacks.dispatch_telethon_callback(ev_info)
            assert mock_dl.display_dl_info is True
            assert m_clean.await_count == 0

            ev_back, _ = _make_tele_event(b"back", query_id=987654321012347, peer_id=555, msg_id=42)
            await e_callbacks.dispatch_telethon_callback(ev_back)
            assert mock_dl.display_dl_info is False
            assert m_clean.await_count == 0

            ev_cancel, _ = _make_tele_event(b"cancel_download", query_id=987654321012348, peer_id=555, msg_id=42)
            await e_callbacks.dispatch_telethon_callback(ev_cancel)
            assert mock_dl.is_cancelled is True
            assert m_clean.await_count == 0
    finally:
        decode(job_id, pop=True)


@pytest.mark.asyncio
async def test_icommands_tabs_length_cleanliness_and_main_command_wiring():
    """
    Verify tabbed icommands() pages stay safely under 4096 chars, switch cleanly on rapid
    clicks, contain zero ghost commands/duplicates, and /ping uses command(['ping']).
    """
    from bot.workers.handlers.stuff import build_icommands_view

    for tab in ("queue", "media", "config", "admin", "all"):
        text, buttons = build_icommands_view(tab=tab, suffix="_suffix")
        assert len(text) < 3500
        low = text.lower()
        for ghost in ("bash_suffix", "eval_suffix", "peval_suffix", "/mreset"):
            assert ghost not in low
        assert get_button_data(buttons[-1][-1]) == b"ihelp"

    all_text, _ = build_icommands_view(tab="all", suffix="")
    assert all_text.count("groupenc") == 1
    for cmd_name in ("sample", "crftest", "trim", "split", "tracks", "history", "top", "pause", "nuke", "clean", "mset", "mget", "ping"):
        assert cmd_name in all_text

    # Rapid tab switches on Pyrogram bypass 30s throttle
    orig_interval = conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL
    conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = 30.0
    tg_gate.configure(min_interval=0.0, jitter=0.0, edit_min_interval=30.0)
    try:
        owner_id = int(conf.OWNER.split()[0])
        msg = _make_pyro_message(chat_id=-1000000123456, msg_id=99)
        for idx, cb in enumerate(("icmd_media", "icmd_config", "icmd_admin", "icmd_all")):
            q = _make_pyro_query(cb, f"930000000{idx}", msg, user_id=owner_id)
            await _dispatch_pyro_groups(q)
        assert msg.edit.await_count == 4
        assert "Media Utility" in msg.edit.await_args_list[0].args[0]
        assert "Presets, Filters" in msg.edit.await_args_list[1].args[0]
        assert "RSS, Anime &amp; Admin" in msg.edit.await_args_list[2].args[0]
        assert "All Commands" in msg.edit.await_args_list[3].args[0]
    finally:
        conf.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = orig_interval

    # AST verification of bot/__main__.py command wiring
    main_src = pathlib.Path("bot/__main__.py").read_text(encoding="utf-8")
    assert 'pattern="/ping"' not in main_src
    assert 'command(["ping"])' in main_src
    for new_cmd in ('"sample"', '"crftest"', '"trim"', '"split"', '"tracks"', '"history"'):
        assert new_cmd in main_src
