"""
Regression tests reproducing and verifying the Message.client attribute compatibility
between wzgram.types.Message, pyrogram.types.Message, Telethon messages, and Encoder.
"""

from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest

from bot.config import _bot
from bot.utils.msg_utils import (
    extract_client,
)
from bot.utils.tg_gate import tg_gate
from bot.workers.auto.transcode import _job_attempts, thing
from bot.workers.encoders.encode import Encoder
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

try:
    from wzgram.types import Chat as WzChat
    from wzgram.types import InlineKeyboardMarkup as WzMarkup
    from wzgram.types import Message as WzMessage
except ImportError:
    from pyrogram.types import Chat as WzChat
    from pyrogram.types import InlineKeyboardMarkup as WzMarkup
    from pyrogram.types import Message as WzMessage
from bot.utils.pyro_compat import Button


class StrictClientPyrogramMessage:
    """
    Message class that strictly simulates wzgram / Pyrogram Message:
    - Provides ._client (the underlying client)
    - Provides .chat.id and .id
    - Explicitly RAISES AttributeError if .client is accessed (the exact production bug)
    - Explicitly RAISES AttributeError if .chat_id is accessed
    - Provides .edit() that takes text and reply_markup (raising TypeError if buttons= is passed)
    """
    def __init__(self, chat_id: int, msg_id: int, client: Any = None):
        self._chat = WzChat(id=chat_id, type="supergroup")
        self.id = msg_id
        self._client = client or "mock_wzgram_client"
        self.edit_mock = AsyncMock()

    @property
    def chat(self):
        return self._chat

    @property
    def client(self):
        raise AttributeError("'Message' object has no attribute 'client'. Did you mean: '_client'?")

    @property
    def chat_id(self):
        raise AttributeError("'Message' object has no attribute 'chat_id'")

    async def edit(self, text, *args, **kwargs):
        if "buttons" in kwargs:
            raise TypeError("Message.edit_text() got an unexpected keyword argument 'buttons'")
        return await self.edit_mock(text, *args, **kwargs)

    async def delete(self):
        pass


class LegacyTelethonMessageWithClient:
    """Simulates Telethon message object providing .client and .chat_id directly."""
    def __init__(self, chat_id: int, msg_id: int, client: Any):
        self.chat_id = chat_id
        self.id = msg_id
        self.client = client
        self.edit_mock = AsyncMock()

    async def edit(self, text, *args, **kwargs):
        return await self.edit_mock(text, *args, **kwargs)

    async def delete(self):
        pass


# ============================================================================
# Phase 7 / Test 1: Real wzgram Message
# ============================================================================

def test_real_wzgram_message_client_compatibility():
    """Verify real wzgram.types.Message does not crash extract_client and stores _client."""
    dummy_client = MagicMock()
    wz_msg = WzMessage(id=42, client=dummy_client, chat=WzChat(id=-100123456789, type="supergroup"))

    # Confirms real wzgram Message does NOT have client attribute
    assert hasattr(wz_msg, "client") is False
    assert hasattr(wz_msg, "_client") is True
    assert wz_msg._client is dummy_client

    # extract_client safely extracts dummy_client without raising AttributeError
    resolved = extract_client(wz_msg)
    assert resolved is dummy_client


# ============================================================================
# Phase 7 / Test 2: _client fallback resolution order
# ============================================================================

def test_extract_client_resolution_order():
    """Verify resolution priority: client -> _client -> fallback -> None."""
    tele_client = "tele_client"
    pyro_client = "pyro_client"
    fallback_client = "fallback_client"

    # Telethon object with .client
    tele_obj = MagicMock(spec=["client"])
    tele_obj.client = tele_client
    assert extract_client(tele_obj) == tele_client

    # Pyrogram/wzgram object with only ._client
    pyro_obj = MagicMock(spec=["_client"])
    pyro_obj._client = pyro_client
    assert extract_client(pyro_obj) == pyro_client

    # Object with neither
    empty_obj = MagicMock(spec=[])
    assert extract_client(empty_obj, fallback=fallback_client) == fallback_client
    assert extract_client(None, fallback=fallback_client) == fallback_client
    assert extract_client(None) is None


# ============================================================================
# Phase 7 / Test 3: Strict Pyrogram-like Message raises on .client
# ============================================================================

def test_strict_pyrogram_message_client_raises_attribute_error_but_extract_succeeds():
    """Verify that StrictClientPyrogramMessage triggers AttributeError on .client but extract_client recovers _client."""
    strict_msg = StrictClientPyrogramMessage(chat_id=-100111, msg_id=222, client="bound_pyro_client")

    # Direct access MUST reproduce the production error
    with pytest.raises(AttributeError, match="has no attribute 'client'"):
        _ = strict_msg.client

    # extract_client must NOT raise and must resolve _client
    resolved = extract_client(strict_msg)
    assert resolved == "bound_pyro_client"


# ============================================================================
# Phase 7 / Test 4: Encoder initialization with strict/wzgram message
# ============================================================================

def test_encoder_initialization_succeeds_with_strict_wzgram_message():
    """Verify that Encoder.__init__ succeeds when event has only ._client and lacks .client."""
    strict_msg = StrictClientPyrogramMessage(chat_id=-100111, msg_id=222, client="engine_client")

    # 1. Default initialization (extracts from event._client)
    enc1 = Encoder(_id="job_1", event=strict_msg)
    assert enc1.client == "engine_client"

    # 2. Explicit dependency injection (client parameter takes priority)
    injected_client = "injected_pyro"
    enc2 = Encoder(_id="job_2", event=strict_msg, client=injected_client)
    assert enc2.client == injected_client

    # 3. Telethon event
    tele_msg = LegacyTelethonMessageWithClient(chat_id=-100222, msg_id=333, client="tele_client")
    enc3 = Encoder(_id="job_3", event=tele_msg)
    assert enc3.client == "tele_client"


# ============================================================================
# Phase 7 / Test 5: Full thing() regression test
# ============================================================================

def _fake_file_exists(p):
    if "mux" in str(p):
        return False
    return True


@contextmanager
def patch_transcode_pipeline(status_msg=None, upload_msg=None):
    # Storage health is outside the message compatibility contract under test.
    if upload_msg is None:
        upload_msg = MagicMock()
        upload_msg.id = 9999
        upload_msg.reply = AsyncMock()
        upload_msg.copy = AsyncMock()

    upload_stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, message=upload_msg),
        turbo=None,
    )

    encoder_mock = MagicMock()
    encoder_mock.process.returncode = 0
    encoder_mock.start = AsyncMock()
    encoder_mock.callback = AsyncMock()
    encoder_mock.await_completion = AsyncMock(return_value=(b"", b""))

    mock_dl = MagicMock()
    mock_dl.is_cancelled = False
    mock_dl.download_error = None
    mock_dl.start = AsyncMock(return_value="video.mkv")
    mock_dl.clean_download = AsyncMock()

    with patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=status_msg)), \
         patch("bot.workers.auto.transcode.get_var", return_value=False), \
         patch("bot.workers.auto.transcode.get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}), \
         patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.downloader", return_value=mock_dl), \
         patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)), \
         patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)), \
         patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=upload_stage), \
         patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.atomic_write_text", return_value=None), \
         patch("bot.workers.auto.transcode.s_remove"), \
         patch("bot.workers.auto.transcode.info", new_callable=AsyncMock, return_value="http://mediainfo"), \
         patch("bot.workers.auto.transcode.forward_", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.size_of", return_value=1000000), \
         patch("bot.workers.auto.transcode.file_exists", side_effect=_fake_file_exists), \
         patch("bot.workers.auto.transcode.ejob.pending", side_effect=["dummy_param.txt", None, None, None]), \
         patch("builtins.open", mock_open(read_data="ffmpeg -i {} -c copy {}")), \
         patch("bot.utils.screenshot_utils.generate_screenshots", new_callable=AsyncMock, return_value=[]), \
         patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", new_callable=AsyncMock, return_value=[]):
        yield {
            "dl": mock_dl,
            "upload_stage": upload_stage,
        }


@pytest.mark.asyncio
async def test_full_thing_pipeline_with_strict_wzgram_message():
    """
    CRITICAL REGRESSION TEST:
    Executes thing() with a StrictClientPyrogramMessage as status message and source message.
    Confirms that Encoder.__init__ runs with the REAL Encoder class (not patched)
    and does NOT crash with:
      AttributeError: 'Message' object has no attribute 'client'
    """
    chat_id = -10099887766
    orig_msg_id = 5050
    status_msg_id = 6060

    client_instance = MagicMock()
    status_msg = StrictClientPyrogramMessage(chat_id=chat_id, msg_id=status_msg_id, client=client_instance)
    source_msg = StrictClientPyrogramMessage(chat_id=chat_id, msg_id=orig_msg_id, client=client_instance)
    source_msg.empty = False
    source_msg.media = "video"

    q_key = (chat_id, orig_msg_id)
    _bot.queue.clear()
    _bot.queue[q_key] = [
        "wzgram_production_video.mkv",
        (chat_id, source_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()
    _job_attempts.clear()

    async def fake_start(self, cmd):
        self.process = MagicMock()
        self.process.returncode = 0

    with patch_transcode_pipeline(status_msg=status_msg):
        # We do NOT patch Encoder class — let real Encoder instantiate and run!
        with patch.object(Encoder, "start", fake_start), \
             patch.object(Encoder, "callback", new_callable=AsyncMock), \
             patch.object(Encoder, "await_completion", new_callable=AsyncMock, return_value=(b"", b"")):
            await thing()

    # Confirms job processed completely and popped from queue upon success
    assert q_key not in _bot.queue
    assert q_key not in _job_attempts


# ============================================================================
# Phase 7 / Test 6: Queue behavior on transient vs permanent failure
# ============================================================================

@pytest.mark.asyncio
async def test_queue_behavior_preserves_job_on_transient_error_and_exhausts_retries(monkeypatch):
    """
    Verify explicit three-tier queue policy:
    1. First transient failure: item is PRESERVED in queue for retry (not popped)
    2. Retry exhausted (>= MAX_JOB_RETRIES): item is explicitly marked failed and popped
    """
    chat_id = -100333444
    msg_id = 1234
    q_key = (chat_id, msg_id)

    status_msg = StrictClientPyrogramMessage(chat_id=chat_id, msg_id=msg_id)
    source_msg = StrictClientPyrogramMessage(chat_id=chat_id, msg_id=msg_id)
    source_msg.empty = False
    source_msg.media = "video"

    _bot.queue.clear()
    _bot.queue[q_key] = [
        "transient_video.mkv",
        (chat_id, source_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()
    _job_attempts.clear()

    with patch_transcode_pipeline(status_msg=status_msg):
        # Force a transient exception during download
        with patch("bot.workers.auto.transcode.get_file_duration", side_effect=ConnectionResetError("Transient network drop")):
            # Attempt 1: Must preserve job in queue!
            await thing()

    assert q_key in _bot.queue, "Job was incorrectly dropped on first transient failure!"
    assert _job_attempts.get(q_key) == 1
    from bot.workers.auto import transcode

    deadline = _bot.queue_meta[q_key]["retry"]["eligible_at"]
    assert transcode.get_next_processable_job(_bot.queue) == (None, None)
    monkeypatch.setattr(transcode.time, "time", lambda: deadline + 1)

    with patch_transcode_pipeline(status_msg=status_msg):
        with patch("bot.workers.auto.transcode.get_file_duration", side_effect=ConnectionResetError("Transient network drop")):
            # Attempt 2: Reaches MAX_JOB_RETRIES -> must pop job from queue cleanly
            await thing()

    assert q_key not in _bot.queue, "Job was not removed after retries were exhausted!"
    assert q_key not in _job_attempts


# ============================================================================
# Phase 7 / Test 7: Multiple queue items (video A, B, C)
# ============================================================================

@pytest.mark.asyncio
async def test_multiple_queue_items_isolation_and_preservation():
    """
    Simulate queue with video A, B, and C:
    - Video A experiences a transient error on first attempt and is preserved
    - Video B is NOT started prematurely while A is retrying
    - When A succeeds on retry, A completes and B is processed next
    - C remains intact throughout
    """
    q_a = (111, 1)
    q_b = (111, 2)
    q_c = (111, 3)

    msg_a = StrictClientPyrogramMessage(111, 1)
    msg_a.empty = False
    msg_a.media = "video"

    msg_b = StrictClientPyrogramMessage(111, 2)
    msg_b.empty = False
    msg_b.media = "video"

    msg_c = StrictClientPyrogramMessage(111, 3)
    msg_c.empty = False
    msg_c.media = "video"

    _bot.queue.clear()
    _bot.queue[q_a] = ["vid_a.mkv", (111, msg_a), (None, None, ("tg", "None"), None, (False, None))]
    _bot.queue[q_b] = ["vid_b.mkv", (111, msg_b), (None, None, ("tg", "None"), None, (False, None))]
    _bot.queue[q_c] = ["vid_c.mkv", (111, msg_c), (None, None, ("tg", "None"), None, (False, None))]
    _job_attempts.clear()

    # 1. Step 1: Run thing() on job A with a transient failure
    with patch_transcode_pipeline(status_msg=msg_a):
        with patch("bot.workers.auto.transcode.get_file_duration", side_effect=RuntimeError("Transient error")):
            await thing()

    # Job A must STILL be the head of the queue! B and C must be intact!
    assert q_a in _bot.queue
    assert q_b in _bot.queue
    assert q_c in _bot.queue
    assert list(_bot.queue.keys())[0] == q_a

    async def fake_start(self, cmd):
        self.process = MagicMock()
        self.process.returncode = 0

    # 2. Step 2: Next run of thing() retries job A (transient error cleared) -> job A succeeds!
    with patch_transcode_pipeline(status_msg=msg_a):
        with patch.object(Encoder, "start", fake_start), \
             patch.object(Encoder, "callback", new_callable=AsyncMock), \
             patch.object(Encoder, "await_completion", new_callable=AsyncMock, return_value=(b"", b"")):
            await thing()

    # Job A is now finished and popped! Job B is now the head of the queue! Job C remains intact!
    assert q_a not in _bot.queue
    assert q_b in _bot.queue
    assert q_c in _bot.queue
    assert list(_bot.queue.keys())[0] == q_b


# ============================================================================
# Phase 7 / Test 8: Button conversion on safe_edit_message
# ============================================================================

@pytest.mark.asyncio
async def test_button_adaptation_on_strict_pyrogram_message():
    """
    Verify that passing Telethon Button objects to safe_edit_message() targeting
    a wzgram/Pyrogram message converts buttons to reply_markup and DOES NOT
    pass 'buttons=' keyword argument (which raises TypeError).
    """
    strict_msg = StrictClientPyrogramMessage(chat_id=-100555, msg_id=777)

    tele_buttons = [
        [Button.inline("Cancel", data=b"skip0")],
        [Button.inline("Progress", data=b"stats0")],
    ]

    # Calling safe_edit_message with Telethon buttons on StrictClientPyrogramMessage
    # Must succeed without raising TypeError("got an unexpected keyword argument 'buttons'")
    await tg_gate.safe_edit_message(
        strict_msg,
        "Testing button adaptation",
        buttons=tele_buttons,
        force=True,
    )

    # Verify strict_msg.edit_mock was called with reply_markup, NOT buttons
    strict_msg.edit_mock.assert_called_once()
    called_kwargs = strict_msg.edit_mock.call_args[1]
    assert "buttons" not in called_kwargs, "buttons keyword argument was illegally passed to Pyrogram message!"
    assert "reply_markup" in called_kwargs, "reply_markup was not passed to Pyrogram message!"
    assert isinstance(called_kwargs["reply_markup"], WzMarkup)
