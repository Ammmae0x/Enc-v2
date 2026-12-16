"""Regression tests for:
1. [400 REPLY_MARKUP_INVALID] on wzgram messages.EditMessage when clearing or updating buttons.
2. Elimination of wzgram `quote` parameter deprecation warnings across reply helpers and direct call sites.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from wzgram import enums as wz_enums
    from wzgram import raw as wz_raw
    from wzgram import types as wz_types
except ImportError:
    from pyrogram import enums as wz_enums
    from pyrogram import raw as wz_raw
    from pyrogram import types as wz_types

from bot.utils import msg_utils
from bot.utils.tg_gate import TelegramGate, _prepare_edit_call_kwargs
from bot.utils.ui_utils import ui_button
from bot.workers.encoders.encode import Encoder


class _DummyWriteClient:
    async def resolve_peer(self, peer):
        return peer


def _build_real_wz_message(*, msg_id: int = 101, chat_id: int = -1001234567890):
    client = MagicMock()
    client.send_message = AsyncMock(return_value="sent_msg")
    client.send_document = AsyncMock(return_value="sent_doc")
    client.send_video = AsyncMock(return_value="sent_vid")
    client.send_sticker = AsyncMock(return_value="sent_stk")
    client.edit_message_text = AsyncMock(return_value="edited_msg")
    msg = wz_types.Message(
        id=msg_id,
        chat=wz_types.Chat(id=chat_id, type=wz_enums.ChatType.SUPERGROUP),
        client=client,
    )
    return msg, client


# ======================================================================
# 1. Button clearing & wzgram ReplyInlineMarkup validity
# ======================================================================


@pytest.mark.asyncio
async def test_clearing_buttons_returns_none_and_omits_reply_markup():
    """Empty button matrices must never emit InlineKeyboardMarkup([]) / ReplyInlineMarkup(rows=[])."""
    assert msg_utils.convert_buttons_to_pyrogram([]) is None
    assert msg_utils.convert_buttons_to_pyrogram(()) is None
    assert msg_utils.convert_buttons_to_pyrogram([[], []]) is None
    assert msg_utils.convert_buttons_to_pyrogram(wz_types.InlineKeyboardMarkup([])) is None

    wz_msg, _ = _build_real_wz_message()

    args, edit_kw = _prepare_edit_call_kwargs(
        wz_msg,
        "<b>Done</b>",
        [],
        wz_msg.edit_text,
        {"parse_mode": "html", "disable_preview": True},
    )
    assert args == ("<b>Done</b>",)
    assert "reply_markup" not in edit_kw
    assert edit_kw["parse_mode"] == wz_enums.ParseMode.HTML
    assert edit_kw["disable_web_page_preview"] is True

    # Even if an empty InlineKeyboardMarkup([]) is passed directly via reply_markup=, strip it
    _, edit_kw2 = _prepare_edit_call_kwargs(
        wz_msg,
        "<b>Done</b>",
        None,
        wz_msg.edit_text,
        {"reply_markup": wz_types.InlineKeyboardMarkup([]), "parse_mode": "html"},
    )
    assert "reply_markup" not in edit_kw2


@pytest.mark.asyncio
async def test_encoder_and_styled_buttons_write_valid_mtproto_markup():
    """Styled/copy/url/callback grids serialize cleanly into non-empty ReplyInlineMarkup."""
    enc = Encoder(_id="-1001234567890:555", sjob=True, duration=120.0)
    copy_row = [ui_button("📋 Copy", copy_text="ffmpeg -i a.mkv b.mp4", style="primary")]
    url_row = [ui_button("🔗 Link", url="https://example.org", style="success")]

    for label, matrix in (
        ("event_buttons", enc._event_buttons),
        ("log_buttons", enc._log_buttons),
        ("copy_url", [copy_row, url_row]),
    ):
        markup = msg_utils.convert_buttons_to_pyrogram(matrix)
        assert isinstance(markup, wz_types.InlineKeyboardMarkup), label
        assert len(markup.inline_keyboard) > 0, label
        raw_markup = await markup.write(_DummyWriteClient())
        assert isinstance(raw_markup, wz_raw.types.ReplyInlineMarkup), label
        assert len(raw_markup.rows) > 0, label
        for row in raw_markup.rows:
            assert len(row.buttons) > 0, label


async def _direct_exec(fn, *args, **kwargs):
    for gate_kw in ("max_retries", "max_wait", "raise_on_flood", "priority", "chat_id", "msg_id", "method"):
        kwargs.pop(gate_kw, None)
    return await fn(*args, **kwargs)


@pytest.mark.asyncio
async def test_report_encode_status_and_edit_progress_clear_buttons_without_empty_markup():
    """report_encode_status and edit_progress_message clear buttons with reply_markup=None / omitted."""
    wz_msg, client = _build_real_wz_message(msg_id=88)

    proc = SimpleNamespace(returncode=0)
    with (
        patch("bot.utils.msg_utils.asyncio.sleep", AsyncMock()),
        patch.object(msg_utils.tg_gate, "execute", new=AsyncMock(side_effect=_direct_exec)),
    ):
        await msg_utils.report_encode_status(
            proc,
            "-1001234567890:88",
            b"",
            wz_msg,
            12345,
            "encode/episode_01.mkv",
            log_msg=None,
        )

    assert client.edit_message_text.await_count == 1
    call_kw = client.edit_message_text.call_args.kwargs
    assert "was successful!" in call_kw.get("text", "")
    assert call_kw.get("reply_markup") in (None, object)

    client.edit_message_text.reset_mock()
    with patch.object(msg_utils.tg_gate, "execute", new=AsyncMock(side_effect=_direct_exec)):
        await msg_utils.edit_progress_message(wz_msg, "<b>Completed</b>", reply_markup=[], parse_mode="html")

    assert client.edit_message_text.await_count == 1
    assert client.edit_message_text.call_args.kwargs.get("reply_markup") is None


# ======================================================================
# 2. Zero deprecated `quote=` parameter warnings on wzgram Message calls
# ======================================================================


@pytest.mark.asyncio
async def test_reply_message_and_gate_emit_zero_quote_deprecation_warnings(caplog):
    """reply_message (quote=True/False), send_status_message, and pyro_unquoted_send emit zero deprecation warnings."""
    wz_msg, client = _build_real_wz_message(msg_id=77, chat_id=-100999888)
    gate = TelegramGate(max_concurrent=2)

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        # 1. reply_message(quote=True) quotes message.id cleanly via ReplyParameters
        with patch.object(msg_utils.tg_gate, "execute", new=AsyncMock(side_effect=_direct_exec)):
            res_q = await msg_utils.reply_message(wz_msg, "<b>Quoted</b>", quote=True, parse_mode="html")
            assert res_q == "sent_msg"
            sm_call_q = client.send_message.call_args_list[0].kwargs
            assert getattr(sm_call_q.get("reply_parameters"), "message_id", None) == 77

            # 2. reply_message(quote=False) sends unquoted via Client.send_message without quote=False
            res_nq = await msg_utils.reply_message(wz_msg, "<b>Unquoted</b>", quote=False, parse_mode="html")
            assert res_nq == "sent_msg"
            sm_call_nq = client.send_message.call_args_list[1]
            assert sm_call_nq.kwargs.get("reply_parameters") is None
            assert sm_call_nq.args[:2] == (-100999888, "<b>Unquoted</b>")

            # 3. pyro_unquoted_send used by dumpdl sticker sends without quoting or warning
            res_stk = await msg_utils.pyro_unquoted_send(
                wz_msg, "send_sticker", "reply_sticker", "CAACAgEAAx..."
            )
            assert res_stk == "sent_stk"
            assert client.send_sticker.call_args.kwargs.get("reply_parameters") is None

            # 4. Direct wzgram reply_document / reply_video without quote= still quote msg_id via ReplyParameters
            await wz_msg.reply_document(document="error.txt")
            assert getattr(client.send_document.call_args.kwargs.get("reply_parameters"), "message_id", None) == 77

            await wz_msg.reply_video(video="out.mp4")
            assert getattr(client.send_video.call_args.kwargs.get("reply_parameters"), "message_id", None) == 77

        # 5. send_status_message quotes cleanly with zero deprecation warnings
        res_st = await gate.send_status_message(-100999888, message=wz_msg, text="`Pending…`")
        assert res_st == "sent_msg"
        assert getattr(client.send_message.call_args_list[-1].kwargs.get("reply_parameters"), "message_id", None) == 77

    dep_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if "deprecated" in rec.getMessage().lower() and "quote" in rec.getMessage().lower()
    ]
    assert dep_warnings == []


def test_no_direct_telegram_reply_calls_pass_deprecated_quote_kwarg():
    """AST guard: no .reply/.reply_text/.reply_document/.reply_video/.reply_sticker call in bot/ passes quote=."""
    reply_methods = {"reply", "reply_text", "reply_document", "reply_video", "reply_sticker", "reply_photo"}
    offenders = []
    for py_path in sorted(Path("bot").rglob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in reply_methods:
                    for kw in node.keywords:
                        if kw.arg == "quote":
                            offenders.append(f"{py_path}:{node.lineno}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
                # Catch tg_gate.execute(msg.reply*, ..., quote=...)
                if node.args and isinstance(node.args[0], ast.Attribute) and node.args[0].attr in reply_methods:
                    for kw in node.keywords:
                        if kw.arg == "quote":
                            offenders.append(f"{py_path}:{node.lineno}")
    assert offenders == []
