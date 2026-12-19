"""Stage 2 tests: HTML cards, copy_text config readouts, error cards, and 2-step confirmations."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import ButtonStyle, ParseMode
from pyrogram.parser.parser import Parser

from bot.config import _bot, conf
from bot.utils import (
    callback_protocol,
    msg_utils,
    sample_utils,
    track_utils,
    ui_utils,
)
from bot.utils.msg_utils import convert_buttons_to_pyrogram, convert_buttons_to_telethon
from bot.workers.encoders.encode import Encoder
from bot.workers.handlers import e_callbacks, manage, stuff
from bot.workers.handlers import queue as queue_handler
from tests import legacy_events as tele_html


async def _assert_valid_cross_client_html(text: str, *, expect_expandable: bool = False):
    parsed_tele, entities_tele = tele_html.parse(text)
    assert parsed_tele
    parser = Parser(None)
    parsed_pyro = await parser.parse(text, ParseMode.HTML)
    assert parsed_pyro and parsed_pyro.get("message")
    if expect_expandable:
        assert any(getattr(ent, "collapsed", False) for ent in entities_tele)
        assert any(getattr(ent, "collapsed", False) for ent in (parsed_pyro.get("entities") or []))


@pytest.mark.asyncio
async def test_encoder_html_card_buttons_and_no_clock_on_final():
    enc = Encoder(_id="-1001:42", duration=100.0)
    enc._out_name = "[SubsPlease] Show <01> & [1080p].mkv"
    enc._dl_name = "src <01>.mkv"
    enc._start_time = time.time() - 10.0
    enc._progress_state.out_time_us = 50_000_000
    enc._progress_state.speed_factor = 2.0
    enc._progress_state.speed_str = "2.00x"
    enc._progress_state.fps = 48.0
    enc._progress_state.frame = 1200

    ev_html, log_html = enc._format_progress_messages(is_final=False)
    await _assert_valid_cross_client_html(ev_html, expect_expandable=True)
    await _assert_valid_cross_client_html(log_html, expect_expandable=True)
    assert "(Ends ~" in ev_html
    assert "&lt;01&gt;" in ev_html and "&amp;" in ev_html

    # Styled buttons convert cleanly
    pyro_btns = convert_buttons_to_pyrogram(enc._event_buttons)
    assert pyro_btns.inline_keyboard[1][0].style == ButtonStyle.PRIMARY  # Pause
    assert pyro_btns.inline_keyboard[1][1].style == ButtonStyle.DANGER   # Cancel
    tele_btns = convert_buttons_to_telethon(enc._event_buttons)
    assert tele_btns[1][0].style.bg_primary is True
    assert tele_btns[1][1].style.bg_danger is True

    # Final completed card suppresses finish clock
    mock_proc = MagicMock(returncode=0)
    enc.process = mock_proc
    final_html, _ = enc._format_progress_messages(is_final=True)
    assert "(Ends ~" not in final_html
    assert "100.0%" in final_html


@pytest.mark.asyncio
async def test_config_commands_escape_html_and_emit_copy_button(tmp_path):
    owner_id = int(conf.OWNER.split()[0])
    ev = MagicMock()
    ev.sender_id = owner_id
    ev.chat_id = owner_id
    ev.id = 10

    special_cmd = 'ffmpeg -i "{}" -vf "scale=w=if(gt(iw\\,1280)\\,1280\\,iw):h=-2" -metadata title="A&B <1>" "{}"'
    ffmpeg_f = tmp_path / "ffmpeg.txt"
    ffmpeg_f.write_text(special_cmd + "\n", encoding="utf-8")

    with (
        patch.object(manage, "ffmpeg_file", str(ffmpeg_f)),
        patch.object(manage, "reply_message", AsyncMock()) as mock_reply,
    ):
        await manage.check(ev, "", None)
        sent_text = mock_reply.await_args.args[1]
        sent_btns = mock_reply.await_args.kwargs["buttons"]
        assert "class=" not in sent_text
        assert "&lt;1&gt;" in sent_text and "&amp;B" in sent_text
        await _assert_valid_cross_client_html(sent_text)
        pyro_markup = convert_buttons_to_pyrogram(sent_btns)
        assert pyro_markup.inline_keyboard[0][0].copy_text.text == special_cmd
        assert pyro_markup.inline_keyboard[0][0].style == ButtonStyle.PRIMARY


@pytest.mark.asyncio
async def test_menus_crftest_tracks_status_history_valid_html(tmp_path):
    # icommands all tabs
    for tab in ("queue", "media", "config", "admin", "all"):
        text, buttons = stuff.build_icommands_view(tab=tab, suffix="")
        await _assert_valid_cross_client_html(text)
        assert convert_buttons_to_pyrogram(buttons) is not None

    # /crftest report
    crft = sample_utils.format_crftest_report(
        {
            "vcodec": "libx265",
            "preset": "fast",
            "segments": [(10.0, 5.0)],
            "sample_duration": 5.0,
            "source_duration": 100.0,
            "source_size": 100_000_000,
            "results": [{"crf": 26, "sample_bytes": 1_000_000, "projected_bytes": 20_000_000, "est_bitrate_kbps": 1600.0, "pct_vs_source": -80.0}],
        },
        "Show <Special> & 01.mkv",
    )
    await _assert_valid_cross_client_html(crft)

    # /tracks expandable when many streams
    many_streams = [
        {"index": i, "type": "audio", "rel_index": i, "codec": "AAC", "lang": "ENG", "extra": "2ch", "selected": i < 2}
        for i in range(10)
    ]
    sess = {"display_name": "Ep & <01>.mkv", "streams": many_streams, "has_telegram_media": True, "src": "x"}
    trk_txt = track_utils.build_tracks_text(sess)
    await _assert_valid_cross_client_html(trk_txt, expect_expandable=True)
    trk_kb = track_utils.build_tracks_keyboard("abc", sess)
    assert convert_buttons_to_pyrogram(trk_kb) is not None

    # render_transfer_card
    card = ui_utils.render_transfer_card(
        title="⬇️ Downloading",
        filename="Movie <2026> & 1.mkv",
        pct=42.5,
        current_str="42MB",
        total_str="100MB",
        speed_str="5MB",
        eta_base="00:00:12",
        eta_clock=" (Ends ~3:05 PM)",
        elapsed_str="00:00:08",
    )
    await _assert_valid_cross_client_html(card)


@pytest.mark.asyncio
async def test_confirmation_token_lock_expiry_and_bypass():
    owner_id = int(conf.OWNER.split()[0])
    other_id = owner_id + 1

    called = []

    async def _act(query, entry):
        called.append(entry["action"])

    tok = callback_protocol.create_confirmation_token(
        "nuke", owner_id, -1001, on_confirm=_act, ttl=60.0
    )

    # Different user rejected
    entry, st = callback_protocol.pop_confirmation_token(tok, other_id)
    assert entry is None and st == "forbidden"

    # Original user succeeds and consumes token
    entry2, st2 = callback_protocol.pop_confirmation_token(tok, owner_id)
    assert st2 == "ok" and entry2["action"] == "nuke"
    _, st3 = callback_protocol.pop_confirmation_token(tok, owner_id)
    assert st3 == "missing"

    # Expiry behavior
    tok_exp = callback_protocol.create_confirmation_token("clean_all", owner_id, -1001, ttl=1.0)
    callback_protocol._CONFIRMATIONS[tok_exp]["expires_at"] = time.monotonic() - 1.0
    _, st_exp = callback_protocol.pop_confirmation_token(tok_exp, owner_id)
    assert st_exp == "expired"


@pytest.mark.asyncio
async def test_nuke_clean_clear_all_confirmations_and_force_bypass():
    owner_id = int(conf.OWNER.split()[0])
    ev = MagicMock()
    ev.sender_id = owner_id
    ev.chat_id = -1001
    ev.id = 55
    ev.reply = AsyncMock()
    ev.delete = AsyncMock()

    orig_q = dict(_bot.queue)
    try:
        _bot.queue.clear()
        _bot.queue[(1, 1)] = ["active.mkv", (owner_id, None), (None, None, ("tg", "None"), None, (True, None))]
        _bot.queue[(1, 2)] = ["pending.mkv", (owner_id, None), (None, None, ("tg", "None"), None, (True, None))]

        # 1. /clear all prompts confirmation instead of immediate wipe
        with (
            patch.object(queue_handler, "user_is_allowed", return_value=True),
            patch.object(queue_handler, "user_is_owner", return_value=True),
            patch.object(queue_handler, "reply_message", AsyncMock()) as m_rep,
        ):
            await queue_handler.clearqueue(ev, "all", None)
            assert (1, 2) in _bot.queue
            prompt_btns = m_rep.await_args.kwargs["buttons"]
            cb_data = ui_utils.get_button_data_str(prompt_btns[0][0])
            assert cb_data.startswith("cfmy_")

        # Clicking confirm from wrong user does not clear
        wrong_q = MagicMock()
        wrong_q.from_user = SimpleNamespace(id=owner_id + 999)
        wrong_q.message = SimpleNamespace(chat=SimpleNamespace(id=-1001), id=55)
        wrong_q.data = cb_data
        wrong_q.id = "q_wrong"
        wrong_q.answer = AsyncMock()
        with patch.object(e_callbacks, "user_is_allowed", return_value=True):
            await e_callbacks.confirm_yes_callback(None, wrong_q)
        assert (1, 2) in _bot.queue

        # Clicking confirm from requester clears (1, 2)
        ok_q = MagicMock()
        ok_q.from_user = SimpleNamespace(id=owner_id)
        ok_q.message = SimpleNamespace(chat=SimpleNamespace(id=-1001), id=55, edit=AsyncMock())
        ok_q.data = cb_data
        ok_q.id = "q_ok"
        ok_q.answer = AsyncMock()
        with (
            patch.object(e_callbacks, "user_is_allowed", return_value=True),
            patch.object(queue_handler, "save2db", AsyncMock(return_value=True)),
            patch.object(queue_handler, "save2db_queue_and_batches", AsyncMock(return_value=True)),
            patch.object(queue_handler, "clean_batch", AsyncMock()),
            patch("bot.workers.downloaders.dl_helpers.cancel_prefetch"),
        ):
            await e_callbacks.confirm_yes_callback(None, ok_q)
        assert (1, 2) not in _bot.queue
        assert (1, 1) in _bot.queue

        # 2. /clean -y bypasses confirmation immediately
        _bot.queue[(1, 3)] = ["pending2.mkv", (owner_id, None), (None, None, ("tg", "None"), None, (True, None))]
        with (
            patch.object(manage, "user_is_owner", return_value=True),
            patch.object(manage, "reply_message", AsyncMock()) as m_rep_clean,
            patch.object(manage, "save2db", AsyncMock(return_value=True)),
            patch.object(manage, "save2db_queue_and_batches", AsyncMock(return_value=True)),
            patch.object(manage, "qclean", AsyncMock()),
            patch.object(manage, "clean_all_aria2", AsyncMock()),
            patch.object(manage, "clean_all_qb", AsyncMock()),
            patch("bot.workers.downloaders.dl_helpers.cancel_prefetch"),
        ):
            await manage.clean(ev, "-y", None)
            assert len(_bot.queue) == 0
            assert "Workspace Cleaned" in m_rep_clean.await_args.args[1]

        # 3. /nuke without -y shows confirmation; does not call exit
        with (
            patch.object(manage, "user_is_owner", return_value=True),
            patch.object(manage, "reply_message", AsyncMock()) as m_rep_nuke,
        ):
            await manage.nuke(ev, "", None)
            assert "Confirm Bot Nuke" in m_rep_nuke.await_args.args[1]
            assert ui_utils.get_button_data_str(m_rep_nuke.await_args.kwargs["buttons"][0][0]).startswith("cfmy_")
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)


@pytest.mark.asyncio
async def test_report_encode_status_html_expandable_error():
    proc = SimpleNamespace(returncode=1)
    msg = MagicMock()
    msg.chat_id = -1001
    msg.id = 90
    msg.reply = AsyncMock()
    with (
        patch.object(msg_utils, "edit_message", AsyncMock()) as m_edit,
        patch.object(msg_utils, "reply_message", AsyncMock()) as m_rep,
        patch.object(msg_utils.tele, "send_message", AsyncMock()),
        patch.object(msg_utils.asyncio, "sleep", AsyncMock()),
    ):
        await msg_utils.report_encode_status(
            proc,
            "-1001:90",
            b"Error: <bad_filter> & crash\n",
            msg,
            123456789,
            file="/tmp/Show & <01>.mkv",
        )
        header_html = m_edit.await_args.args[1]
        await _assert_valid_cross_client_html(header_html)
        assert "Encoding Failed" in header_html
        err_html = m_rep.await_args.args[1]
        await _assert_valid_cross_client_html(err_html, expect_expandable=True)
