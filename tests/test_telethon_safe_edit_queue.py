"""
Regression tests for Telethon message detection in TelegramGate.safe_edit_message
and non-silent error logging in queue.listqueue.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.utils.pyro_compat import Button
from bot.utils.tg_gate import TelegramGate
from bot.workers.handlers import queue as queue_handler


class _TelethonLikeMessage:
    """Simulates Telethon Message: exposes ._client and .edit(text, buttons=...) while rejecting reply_markup."""

    def __init__(self, chat_id=None, msg_id=None):
        self._client = object()
        self.chat_id = chat_id
        self.id = msg_id
        self.calls = []

    async def edit(self, text, *args, **kwargs):
        if "reply_markup" in kwargs:
            raise TypeError("Message.edit() got an unexpected keyword argument 'reply_markup'")
        self.calls.append((text, args, kwargs))
        return self


@pytest.mark.asyncio
async def test_safe_edit_message_telethon_with_internal_client_uses_buttons_both_branches():
    """Telethon messages (even with _client) must receive buttons= and never reply_markup= in both branches."""
    gate = TelegramGate(max_concurrent=2, min_interval=0.0, jitter=0.0, edit_min_interval=0.0)
    tele_buttons = [
        [
            Button.inline("<<", data="status prev"),
            Button.inline("1/2 (18)", data="status info"),
            Button.inline(">>", data="status next"),
        ]
    ]

    # 1. Keyed branch (chat_id + id present)
    keyed_msg = _TelethonLikeMessage(chat_id=-100123456, msg_id=99)
    res_keyed = await gate.safe_edit_message(keyed_msg, "Queue page 1", buttons=tele_buttons, force=True)
    assert res_keyed is keyed_msg
    assert len(keyed_msg.calls) == 1
    assert keyed_msg.calls[0][2]["buttons"] == tele_buttons
    assert "reply_markup" not in keyed_msg.calls[0][2]

    # 2. Keyless else-branch (no chat_id / id)
    keyless_msg = _TelethonLikeMessage(chat_id=None, msg_id=None)
    res_keyless = await gate.safe_edit_message(keyless_msg, "Queue page 1", buttons=tele_buttons, force=True)
    assert res_keyless is keyless_msg
    assert len(keyless_msg.calls) == 1
    assert keyless_msg.calls[0][2]["buttons"] == tele_buttons
    assert "reply_markup" not in keyless_msg.calls[0][2]

    # 3. Un-specced MagicMock configured like Telethon (_client + .edit)
    mock_calls = []

    async def _strict_tele_edit(text, *args, **kwargs):
        if "reply_markup" in kwargs:
            raise TypeError("Message.edit() got an unexpected keyword argument 'reply_markup'")
        mock_calls.append(kwargs)
        return "ok"

    mock_msg = MagicMock()
    mock_msg._client = object()
    mock_msg.chat_id = -100555
    mock_msg.id = 88
    mock_msg.edit = _strict_tele_edit
    assert await gate.safe_edit_message(mock_msg, "Queue", buttons=tele_buttons, force=True) == "ok"
    assert mock_calls[0]["buttons"] == tele_buttons

    # 4. Pyrogram InlineKeyboardMarkup passed against a Telethon target converts cleanly to buttons=
    try:
        from wzgram.types import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Next", callback_data="status next")]])
    markup_msg = _TelethonLikeMessage(chat_id=-100777, msg_id=55)
    assert await gate.safe_edit_message(markup_msg, "Converted", buttons=markup, force=True) is markup_msg
    assert "reply_markup" not in markup_msg.calls[0][2]
    assert isinstance(markup_msg.calls[0][2]["buttons"], list)


@pytest.mark.asyncio
async def test_listqueue_19_items_edits_with_buttons_and_logs_unexpected_exceptions():
    """/queue with 19 items must edit paginated Telethon message without TypeError and log any unexpected error."""
    orig_queue = dict(_bot.queue)
    try:
        _bot.queue.clear()
        for idx in range(1, 20):
            _bot.queue[(-1001, idx)] = [
                f"Episode_{idx:02d}.mkv",
                (123456789, None),
                ("v1", None, ("tg", "None"), None, (True, None)),
            ]

        event = SimpleNamespace(sender_id=123456789, is_channel=False, is_group=False)
        event2 = _TelethonLikeMessage(chat_id=-1001, msg_id=700)
        gate = TelegramGate(max_concurrent=2, min_interval=0.0, jitter=0.0, edit_min_interval=0.0)

        sleep_calls = 0

        async def _controlled_sleep(_sec):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                # Raise on the post-edit sleep iteration to verify logger() captures loop exceptions
                raise RuntimeError("boom during /queue refresh")

        fake_user = SimpleNamespace(first_name="Owner")
        with (
            patch.object(queue_handler, "user_is_allowed", return_value=True),
            patch.object(queue_handler, "reply_message", AsyncMock(return_value=event2)),
            patch.object(queue_handler, "queue_status", AsyncMock()),
            patch.object(queue_handler, "q_dup_check", AsyncMock(return_value=False)),
            patch.object(queue_handler, "try_delete", AsyncMock()),
            patch.object(queue_handler, "tg_gate", gate),
            patch("bot.utils.queue_utils.tg_gate.get_cached_user", AsyncMock(return_value=fake_user)),
            patch.object(queue_handler.asyncio, "sleep", side_effect=_controlled_sleep),
            patch.object(queue_handler, "logger", AsyncMock()) as m_logger,
        ):
            await queue_handler.listqueue(event, None, None)

        # First edit succeeded cleanly with pagination buttons (19 items > STATUS_LIMIT=10)
        assert len(event2.calls) == 1
        edited_text, _, edited_kwargs = event2.calls[0]
        assert "Episode_02.mkv" in edited_text
        assert "buttons" in edited_kwargs and edited_kwargs["buttons"] is not None
        assert "reply_markup" not in edited_kwargs

        # Subsequent unexpected exception inside loop was logged via logger(exc), not silently swallowed
        m_logger.assert_awaited_once()
        logged_exc = m_logger.await_args.args[0]
        assert isinstance(logged_exc, RuntimeError)
        assert "boom during /queue refresh" in str(logged_exc)
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_queue)
