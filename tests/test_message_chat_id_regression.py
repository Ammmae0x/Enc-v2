"""
Regression tests reproducing the production Message.chat_id AttributeError
and verifying robust canonical chat_id and message_id extraction across
Pyrogram, wzgram, Telethon, and mock Message objects.
"""

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest

from bot.config import _bot
from bot.utils.msg_utils import _to_valid_id, extract_chat_id, extract_message_id
from bot.workers.auto.transcode import thing
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders.encode import Encoder
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

try:
    from wzgram.types import Chat as WzChat
    from wzgram.types import Message as WzMessage
except ImportError:
    from pyrogram.types import Chat as WzChat
    from pyrogram.types import Message as WzMessage


class LegacyTelethonMessage:
    """Simulates a Telethon Message object that provides .chat_id directly."""
    def __init__(self, chat_id: int, msg_id: int):
        self.chat_id = chat_id
        self.id = msg_id


class StrictPyrogramMessage:
    """
    Explicit class strictly adhering to Pyrogram / wzgram Message shape:
    Has .chat (with .id) and .id.
    Explicitly RAISES AttributeError if .chat_id is accessed.
    """
    def __init__(self, chat_id: int, msg_id: int):
        self._chat = WzChat(id=chat_id, type="supergroup")
        self.id = msg_id

    @property
    def chat(self):
        return self._chat

    @property
    def chat_id(self):
        raise AttributeError("'Message' object has no attribute 'chat_id'")


def test_extract_helpers_with_wzgram_message():
    """Verify extract_chat_id and extract_message_id on real wzgram.types.Message."""
    wz_msg = WzMessage(id=42, chat=WzChat(id=-100123456789, type="supergroup"))
    # Confirm real wzgram Message does NOT have chat_id attribute
    assert hasattr(wz_msg, "chat_id") is False

    assert extract_chat_id(wz_msg) == -100123456789
    assert extract_message_id(wz_msg) == 42


def test_extract_helpers_with_strict_pyrogram_message():
    """Verify extract_chat_id does not trigger AttributeError on strict Message."""
    strict_msg = StrictPyrogramMessage(chat_id=-100987654321, msg_id=101)
    # Directly accessing .chat_id raises AttributeError
    with pytest.raises(AttributeError, match="has no attribute 'chat_id'"):
        _ = strict_msg.chat_id

    # But extract_chat_id resolves it safely via .chat.id
    assert extract_chat_id(strict_msg) == -100987654321
    assert extract_message_id(strict_msg) == 101


def test_extract_helpers_with_legacy_telethon_message():
    """Verify backward compatibility with legacy Telethon Message shape."""
    tele_msg = LegacyTelethonMessage(chat_id=-100111222333, msg_id=77)
    assert extract_chat_id(tele_msg) == -100111222333
    assert extract_message_id(tele_msg) == 77


def test_extract_helpers_with_dict_payload():
    """Verify dictionary payloads (e.g. from raw updates or persistence)."""
    payload = {"chat": {"id": -100555666777}, "id": 88}
    assert extract_chat_id(payload) == -100555666777
    assert extract_message_id(payload) == 88

    flat_payload = {"chat_id": -100555666777, "message_id": 88}
    assert extract_chat_id(flat_payload) == -100555666777
    assert extract_message_id(flat_payload) == 88


def test_extract_helpers_with_none_and_fallbacks():
    """Verify fallback resolution when message is None."""
    assert extract_chat_id(None, fallback=-100999) == -100999
    assert extract_message_id(None, fallback=404) == 404

    # Invalid fallbacks (0, None, non-numeric strings) return None
    assert extract_chat_id(None, fallback=0) is None
    assert extract_chat_id(None, fallback=None) is None
    assert extract_chat_id(None, fallback="not_a_number") is None


def test_to_valid_id_rejects_mock_synthesized_values():
    """Verify that unconfigured MagicMocks synthesizing __int__ -> 1 are rejected."""
    unconfigured_mock = MagicMock()
    assert _to_valid_id(unconfigured_mock) is None
    assert extract_chat_id(unconfigured_mock, fallback=-100123) == -100123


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
         patch("bot.workers.auto.transcode.encoder", return_value=encoder_mock), \
         patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)), \
         patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)), \
         patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=upload_stage), \
         patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock), \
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
            "encoder": encoder_mock,
            "upload_stage": upload_stage,
        }


@pytest.mark.asyncio
async def test_thing_with_real_wzgram_status_message():
    """
    CRITICAL REGRESSION TEST:
    Reproduces the exact production traceback:
      AttributeError: 'Message' object has no attribute 'chat_id'
      at line 281 in transcode.py: ejob.id = _id = f"{msg_p.chat_id}:{msg_p.id}"
    Verifies that thing() completes without raising AttributeError when msg_p is a
    real wzgram / Pyrogram Message object lacking .chat_id.
    """
    chat_id = -1001234567890
    orig_msg_id = 1001
    status_msg_id = 2002

    # Construct strict Message that reproduces the exact production failure
    real_status_msg = StrictPyrogramMessage(chat_id=chat_id, msg_id=status_msg_id)
    real_status_msg.edit = AsyncMock(return_value=real_status_msg)
    real_status_msg.edit_text = AsyncMock(return_value=real_status_msg)
    real_status_msg.delete = AsyncMock()

    source_msg = StrictPyrogramMessage(chat_id=chat_id, msg_id=orig_msg_id)
    source_msg.empty = False
    source_msg.media = "video"
    source_msg.reply = AsyncMock(return_value=real_status_msg)

    q_key = (chat_id, orig_msg_id)
    _bot.queue.clear()
    _bot.queue[q_key] = [
        "sample_video.mkv",
        (chat_id, source_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    with patch_transcode_pipeline(status_msg=real_status_msg):
        # Run thing() — must NOT crash with AttributeError: 'Message' object has no attribute 'chat_id'
        await thing()

    # Verify that the job was processed and removed from the queue
    assert q_key not in _bot.queue


@pytest.mark.asyncio
async def test_thing_with_legacy_message_shape():
    """Verify that thing() handles legacy Telethon-style Message objects with .chat_id."""
    chat_id = -100987654321
    orig_msg_id = 3003
    status_msg_id = 4004

    tele_status_msg = LegacyTelethonMessage(chat_id=chat_id, msg_id=status_msg_id)
    tele_status_msg.edit = AsyncMock(return_value=tele_status_msg)
    tele_status_msg.delete = AsyncMock()

    source_msg = LegacyTelethonMessage(chat_id=chat_id, msg_id=orig_msg_id)
    source_msg.empty = False
    source_msg.media = "video"

    q_key = (chat_id, orig_msg_id)
    _bot.queue.clear()
    _bot.queue[q_key] = [
        "legacy_video.mkv",
        (chat_id, source_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    with patch_transcode_pipeline(status_msg=tele_status_msg):
        await thing()

    assert q_key not in _bot.queue


@pytest.mark.asyncio
async def test_thing_with_skipped_status_message_falls_back_to_queue_ids():
    """
    Verify that when send_status_message returns None (e.g. FloodWait cooldown active),
    thing() cleanly uses the canonical chat_id and msg_id from queue_id.
    """
    chat_id = -100444555666
    orig_msg_id = 7007

    source_msg = MagicMock()
    source_msg.chat.id = chat_id
    source_msg.id = orig_msg_id
    source_msg.empty = False
    source_msg.media = "video"

    q_key = (chat_id, orig_msg_id)
    _bot.queue.clear()
    _bot.queue[q_key] = [
        "flood_skipped.mkv",
        (chat_id, source_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    with patch_transcode_pipeline(status_msg=None):
        await thing()

    assert q_key not in _bot.queue


@pytest.mark.asyncio
async def test_thing_fails_cleanly_when_chat_id_unresolvable(monkeypatch):
    """
    Verify that if chat_id and message_id genuinely cannot be resolved:
    - Does NOT enter an infinite crash/retry loop
    - Fails the job once cleanly via skip(force=True)
    - Removes it from the queue without raising unhandled AttributeError
    """
    bad_q_key = (None, None)
    _bot.queue.clear()
    _bot.queue[bad_q_key] = [
        "bad_job.mkv",
        (None, None),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    # This regression checks retirement, not wall-clock pacing. Preserve
    # the two intended yields while recording the stability/cooldown delays.
    import asyncio
    from types import SimpleNamespace

    from bot.workers.auto import transcode
    real_sleep = asyncio.sleep
    observed = []

    async def fixture_sleep(delay, *args, **kwargs):
        observed.append(delay)
        return await real_sleep(0 if delay == 2 else delay, *args, **kwargs)

    monkeypatch.setattr(transcode, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": fixture_sleep}))
    with patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=None)), \
         patch("bot.workers.auto.transcode.save2db", AsyncMock()):

        # Execute thing() — must exit cleanly without raising
        await thing()

    # Broken job must have been removed from the queue
    assert bad_q_key not in _bot.queue
    assert observed.count(2) == 2


def test_downloader_and_encoder_with_strict_pyrogram_message():
    """Verify Downloader.register and Encoder with strict Message lacking .chat_id."""
    strict_log = StrictPyrogramMessage(chat_id=-100999888, msg_id=333)

    # Downloader
    dl = Downloader(_id="test_dl_1", lc=strict_log)
    dl.register()
    assert dl.log_id == "-100999888:333"

    # Encoder
    enc = Encoder(_id="test_enc_1", log=strict_log)
    assert enc.log_enc_id == "-100999888:333"
