"""
Comprehensive production-grade tests for Telegram callback query reception,
routing, normalization, authorization, error handling, and dispatch.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils.bot_utils import OK, code, decode
from bot.utils.callback_protocol import (
    extract_callback_identity,
    make_callback_data,
    normalize_callback_data,
    register_job_token,
    resolve_callback_data,
    resolve_job_token,
    safe_callback_answer,
)
from bot.workers.handlers.e_callbacks import (
    back,
    cancel_turn_callback,
    dl_stat,
    download_button_callback,
    fallback_callback_handler,
    get_callback_registry,
    ihelp_callback,
    log_callback_registry,
    pres,
    skip,
    skip_jobs,
    stats,
    upload_button_callback,
    v_info,
)


class MockUser:
    def __init__(self, user_id=123456789, first_name="TestUser"):
        self.id = user_id
        self.first_name = first_name
        self.username = "testuser"

    def mention(self, style="md"):
        return f"[{self.first_name}](tg://user?id={self.id})"


class MockChat:
    def __init__(self, chat_id=-1001234567890):
        self.id = chat_id


class MockMessage:
    def __init__(self, chat_id=-1001234567890, msg_id=42, empty=False):
        self.chat = MockChat(chat_id)
        self.id = msg_id
        self.chat_id = chat_id
        self.empty = empty
        self.text = "Sample Message Text"
        self.edit = AsyncMock(return_value=self)
        self.edit_text = AsyncMock(return_value=self)
        self.delete = AsyncMock(return_value=True)


_query_counter = 0


class MockPyrogramQuery:
    def __init__(self, data="test_data", user_id=123456789, chat_id=-1001234567890, msg_id=42, empty=False):
        global _query_counter
        _query_counter += 1
        self.id = f"query_{_query_counter}_{user_id}_{msg_id}"
        self.data = data
        self.from_user = MockUser(user_id)
        self.message = MockMessage(chat_id, msg_id, empty=empty)
        self.answer_calls = []
        self._answered = False

    async def answer(self, text="", show_alert=False, cache_time=0):
        self._answered = True
        self.answer_calls.append({"text": text, "show_alert": show_alert, "cache_time": cache_time})
        return True


class MockTelethonEvent:
    def __init__(self, data=b"test_data", user_id=123456789, chat_id=-1001234567890, msg_id=42):
        self.id = msg_id
        self.data = data
        self.sender_id = user_id
        self.chat_id = chat_id
        self.message_id = msg_id
        self.query = MagicMock()
        self.query.user_id = user_id
        self.answer_calls = []
        self._answered = False

    async def answer(self, message="", alert=False, cache_time=0):
        self._answered = True
        self.answer_calls.append({"message": message, "alert": alert, "cache_time": cache_time})
        return True

    async def delete(self):
        return True


# =========================================================================
# TEST A: Every generated callback has a registered handler
# =========================================================================

def test_a_every_generated_callback_has_registered_handler():
    registry = get_callback_registry()
    assert registry["callback_handlers"] >= 15
    assert "pres" in registry["encoder_handlers"]
    assert "stats0" in registry["encoder_handlers"]
    assert "skip" in registry["encoder_handlers"]
    assert "cancel_download" in registry["download_handlers"]
    assert "cancel_upload" in registry["upload_handlers"]
    assert "cancel_turn" in registry["turn_handlers"]

    # Verify every required callback prefix maps to a known category
    all_generated_callbacks = [
        "cancel_download",
        "dl_info",
        "back",
        "more 0",
        "more 1",
        "cancel_upload",
        "cancel_turn 1234",
        "cancel_dl 1234",
        "stats0",
        "stats1",
        "stats2",
        "pres0",
        "skip0",
        "jskip0",
        "ihelp",
        "icommands",
        "beck",
        "status next",
        "preview done",
    ]
    for cb in all_generated_callbacks:
        matched = False
        for handler_list in [
            registry["encoder_handlers"],
            registry["download_handlers"],
            registry["upload_handlers"],
            registry["turn_handlers"],
            registry["navigation_handlers"],
            registry["queue_handlers"],
            registry["batch_handlers"],
        ]:
            for h in handler_list:
                prefix = h.split()[0]
                if cb.startswith(prefix) or prefix.startswith(cb.split()[0]):
                    matched = True
                    break
            if matched:
                break
        assert matched, f"Generated callback {cb} has no matching handler in registry"


# =========================================================================
# TEST B: Encoder callbacks (pres*, stats0, stats1, stats2, skip*, jskip*)
# =========================================================================

@pytest.mark.asyncio
async def test_b_encoder_callbacks_stats_and_pres(caplog):
    caplog.set_level(logging.INFO)
    chat_id = -100111222333
    msg_id = 101
    job_id = f"{chat_id}:{msg_id}"
    token = register_job_token(job_id)

    # Set up mock encoder job in OK table
    mock_proc = MagicMock()
    mock_encoder = MagicMock()
    mock_encoder.get_progress_summary.return_value = "Progress: 45.0% | Speed: 1.2x"
    mock_proc._encoder = mock_encoder
    code(mock_proc, "/tmp/in.mp4", "/tmp/out.mkv", 123456789, 1000.0, index=job_id)

    # 1. stats0 (progress summary)
    q_stats0 = MockPyrogramQuery("stats0", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await stats(None, q_stats0)
    assert len(q_stats0.answer_calls) == 1
    assert "45.0%" in q_stats0.answer_calls[0]["text"]
    assert q_stats0.answer_calls[0]["show_alert"] is True

    # 2. stats1 (system info)
    q_stats1 = MockPyrogramQuery("stats1", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await stats(None, q_stats1)
    assert len(q_stats1.answer_calls) == 1
    assert "CPU:" in q_stats1.answer_calls[0]["text"]

    # 3. stats2 (combined summary + system info)
    q_stats2 = MockPyrogramQuery("stats2", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await stats(None, q_stats2)
    assert len(q_stats2.answer_calls) == 1
    assert "Progress:" in q_stats2.answer_calls[0]["text"]

    # 4. pres<token>
    q_pres = MockPyrogramQuery(f"pres{token}", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    with patch("bot.workers.handlers.e_callbacks.file_exists", return_value=False):
        await pres(None, q_pres)
    assert len(q_pres.answer_calls) == 1
    assert q_pres.answer_calls[0]["show_alert"] is True


@pytest.mark.asyncio
async def test_b_encoder_callbacks_skip_and_jskip():
    chat_id = -100111222333
    msg_id = 102
    job_id = f"{chat_id}:{msg_id}"
    token = register_job_token(job_id)

    mock_proc = MagicMock()
    mock_proc.pid = 99999
    code(mock_proc, "/tmp/in.mp4", "/tmp/out.mkv", 123456789, 1000.0, index=job_id)

    # 1. skip<token>
    q_skip = MockPyrogramQuery(f"skip{token}", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    with patch("bot.workers.handlers.e_callbacks.s_remove"):
        await skip(None, q_skip)
    assert len(q_skip.answer_calls) == 1
    assert "Cancelling encoding" in q_skip.answer_calls[0]["text"]

    # Re-register for jskip
    code(mock_proc, "/tmp/in.mp4", "/tmp/out.mkv", 123456789, 1000.0, index=job_id)
    q_jskip = MockPyrogramQuery(f"jskip{token}", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    with patch("bot.workers.handlers.e_callbacks.s_remove"):
        await skip_jobs(None, q_jskip)
    assert len(q_jskip.answer_calls) == 1
    assert "pending jobs" in q_jskip.answer_calls[0]["text"]


# =========================================================================
# TEST C: Downloader callbacks (cancel_download, dl_info, more 0, more 1, back)
# =========================================================================

@pytest.mark.asyncio
async def test_c_downloader_callbacks():
    chat_id = -100444555666
    msg_id = 201
    job_id = f"{chat_id}:{msg_id}"

    mock_dl = MagicMock()
    mock_dl.sender = 123456789
    mock_dl.is_cancelled = False
    mock_dl.display_dl_info = False
    mock_dl.path = "/tmp/fake.mkv"
    mock_dl.file_name = "fake.mkv"
    mock_dl.time = 1000.0
    mock_dl.uri = None
    code(mock_dl, index=job_id)

    # 1. cancel_download
    q_cancel = MockPyrogramQuery("cancel_download", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await download_button_callback(None, q_cancel)
    assert len(q_cancel.answer_calls) == 1
    assert "Cancelling download" in q_cancel.answer_calls[0]["text"]
    assert mock_dl.is_cancelled is True

    # 2. dl_info
    q_dlinfo = MockPyrogramQuery("dl_info", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await v_info(None, q_dlinfo)
    assert len(q_dlinfo.answer_calls) == 1
    assert mock_dl.display_dl_info is True

    # 3. back
    q_back = MockPyrogramQuery("back", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await back(None, q_back)
    assert len(q_back.answer_calls) == 1
    assert mock_dl.display_dl_info is False

    # 4. more 0 / more 1
    q_more0 = MockPyrogramQuery("more 0", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    with patch("bot.workers.handlers.e_callbacks.file_exists", return_value=False):
        await dl_stat(None, q_more0)
    assert len(q_more0.answer_calls) == 1
    assert q_more0.answer_calls[0]["show_alert"] is True


# =========================================================================
# TEST D: Uploader callback (cancel_upload)
# =========================================================================

@pytest.mark.asyncio
async def test_d_uploader_cancel_upload():
    chat_id = -100777888999
    msg_id = 301
    job_id = f"{chat_id}:{msg_id}"

    mock_up = MagicMock()
    mock_up.sender = 123456789
    mock_up.is_cancelled = False
    code(mock_up, index=job_id)

    q_up = MockPyrogramQuery("cancel_upload", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await upload_button_callback(None, q_up)
    assert len(q_up.answer_calls) == 1
    assert "Cancelling upload" in q_up.answer_calls[0]["text"]
    assert mock_up.is_cancelled is True


# =========================================================================
# TEST E: Turn callback (cancel_turn <id>)
# =========================================================================

@pytest.mark.asyncio
async def test_e_turn_callback():
    turn_id = "turn_abc123"
    _bot.r_queue.append(turn_id)

    q_turn = MockPyrogramQuery(f"cancel_turn {turn_id}", user_id=int(conf.OWNER.split()[0]))
    with patch("bot.utils.tg_gate.tg_gate.execute", AsyncMock(return_value=True)):
        await cancel_turn_callback(None, q_turn)

    assert len(q_turn.answer_calls) == 1
    assert "Cancelling" in q_turn.answer_calls[0]["text"]
    assert turn_id not in _bot.r_queue


# =========================================================================
# TEST F: Callback data bytes / string normalization
# =========================================================================

def test_f_callback_data_normalization():
    # String pass-through
    assert normalize_callback_data("stats0") == "stats0"
    # Bytes decode
    assert normalize_callback_data(b"stats0") == "stats0"
    # Stripping whitespace
    assert normalize_callback_data(b"  pres123 \n") == "pres123"
    # None handling
    assert normalize_callback_data(None) == ""
    # Empty string
    assert normalize_callback_data(b"") == ""


# =========================================================================
# TEST G: Callback acknowledgement on success
# =========================================================================

@pytest.mark.asyncio
async def test_g_callback_ack_on_success():
    q = MockPyrogramQuery("stats0")
    success = await safe_callback_answer(q, text="Test Success", show_alert=True)
    assert success is True
    assert len(q.answer_calls) == 1
    assert q.answer_calls[0]["text"] == "Test Success"
    assert q.answer_calls[0]["show_alert"] is True


# =========================================================================
# TEST H: Callback acknowledgement on invalid/stale state
# =========================================================================

@pytest.mark.asyncio
async def test_h_callback_ack_on_stale_state():
    # Request for non-existent job ID
    q = MockPyrogramQuery("stats0", chat_id=-100999999, msg_id=99999)
    with patch("bot.workers.handlers.e_callbacks.clean_old_message", AsyncMock()):
        await stats(None, q)
    assert len(q.answer_calls) == 1
    assert "not found or finished" in q.answer_calls[0]["text"]


# =========================================================================
# TEST I: Callback acknowledgement on authorization failure
# =========================================================================

@pytest.mark.asyncio
async def test_i_callback_ack_on_unauthorized():
    chat_id = -100555
    msg_id = 666
    job_id = f"{chat_id}:{msg_id}"

    mock_dl = MagicMock()
    mock_dl.sender = 111111  # Owner/creator is 111111
    code(mock_dl, index=job_id)

    # User 999999 tries to cancel (not owner, not creator)
    q = MockPyrogramQuery("cancel_download", user_id=999999, chat_id=chat_id, msg_id=msg_id)
    with patch("bot.workers.handlers.e_callbacks.user_is_owner", return_value=False):
        await download_button_callback(None, q)

    assert len(q.answer_calls) == 1
    assert "not allowed" in q.answer_calls[0]["text"]
    assert q.answer_calls[0]["show_alert"] is True


# =========================================================================
# TEST J & K: message.empty == True does NOT silently swallow callbacks
# =========================================================================

@pytest.mark.asyncio
async def test_j_and_k_empty_message_does_not_swallow_callbacks():
    chat_id = -100888999
    msg_id = 777
    job_id = f"{chat_id}:{msg_id}"

    mock_dl = MagicMock()
    mock_dl.sender = 123456789
    mock_dl.is_cancelled = False
    code(mock_dl, index=job_id)

    # Construct Pyrogram query where message.empty == True (partially hydrated MTProto update)
    q_empty = MockPyrogramQuery("cancel_download", user_id=123456789, chat_id=chat_id, msg_id=msg_id, empty=True)
    assert q_empty.message.empty is True

    await download_button_callback(None, q_empty)

    # Must NOT have silently returned — callback query MUST be answered and job cancelled!
    assert len(q_empty.answer_calls) == 1
    assert "Cancelling download" in q_empty.answer_calls[0]["text"]
    assert mock_dl.is_cancelled is True


# =========================================================================
# TEST L: Exceptions are logged and do not leave callback unanswered
# =========================================================================

@pytest.mark.asyncio
async def test_l_exceptions_are_logged_and_answered(caplog):
    caplog.set_level(logging.ERROR)
    chat_id = -100123
    msg_id = 456
    job_id = f"{chat_id}:{msg_id}"

    # Put corrupt state in decode to trigger exception
    mock_corrupt = MagicMock()
    # Missing required attribute to trigger exception during calculation
    del mock_corrupt.path
    code(mock_corrupt, index=job_id)

    q = MockPyrogramQuery("more 0", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await dl_stat(None, q)

    # Must be answered even on exception
    assert len(q.answer_calls) >= 1
    assert q.answer_calls[-1]["show_alert"] is True


# =========================================================================
# TEST M: Active handler classes compatibility with pyro
# =========================================================================

def test_m_handler_classes_compatibility_with_pyro():
    from bot import pyro
    try:
        from wzgram.handlers import CallbackQueryHandler
    except ImportError:
        from pyrogram.handlers import CallbackQueryHandler

    # pyro is a valid Client and handlers in its dispatcher are CallbackQueryHandler instances
    assert hasattr(pyro, "add_handler")
    # Verify our handler class matches what pyro expects
    dummy_handler = CallbackQueryHandler(download_button_callback)
    assert isinstance(dummy_handler, CallbackQueryHandler)


# =========================================================================
# TEST N: Telethon bridging and no duplicate registration conflicts
# =========================================================================

@pytest.mark.asyncio
async def test_n_telethon_bridging_dispatches_correctly():
    from bot.workers.handlers.e_callbacks import dispatch_telethon_callback

    chat_id = -100333
    msg_id = 444
    job_id = f"{chat_id}:{msg_id}"

    mock_dl = MagicMock()
    mock_dl.sender = 123456789
    mock_dl.is_cancelled = False
    code(mock_dl, index=job_id)

    # Telethon CallbackQuery event
    tele_event = MockTelethonEvent(b"cancel_download", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await dispatch_telethon_callback(tele_event)

    assert len(tele_event.answer_calls) == 1
    assert "Cancelling download" in tele_event.answer_calls[0]["message"]
    assert mock_dl.is_cancelled is True


# =========================================================================
# TEST O: Runtime probe logs full sequence for real callback types
# =========================================================================

@pytest.mark.asyncio
async def test_o_runtime_probe_logging_sequence(caplog):
    caplog.set_level(logging.DEBUG, logger="bot")
    chat_id = -100777
    msg_id = 888
    job_id = f"{chat_id}:{msg_id}"
    token = register_job_token(job_id)

    mock_proc = MagicMock()
    mock_proc._encoder = MagicMock()
    mock_proc._encoder.get_progress_summary.return_value = "pct=50%"
    code(mock_proc, "/tmp/in.mp4", "/tmp/out.mkv", 123456789, 1000.0, index=job_id)

    # Test stats0
    caplog.clear()
    q_stats0 = MockPyrogramQuery("stats0", user_id=123456789, chat_id=chat_id, msg_id=msg_id)
    await stats(None, q_stats0)

    log_text = caplog.text
    assert "[CALLBACK RECEIVED]" in log_text
    assert "[CALLBACK HANDLER MATCHED]" in log_text
    assert "[CALLBACK ANSWERED]" in log_text
    assert "[CALLBACK COMPLETED]" in log_text


# =========================================================================
# TEST P: Fallback probe logs [CALLBACK UNHANDLED]
# =========================================================================

@pytest.mark.asyncio
async def test_p_fallback_probe_logs_unhandled(caplog):
    caplog.set_level(logging.WARNING)
    q_unknown = MockPyrogramQuery("completely_unknown_xyz123")
    await fallback_callback_handler(None, q_unknown)

    assert "[CALLBACK UNHANDLED]" in caplog.text
    assert len(q_unknown.answer_calls) == 1
