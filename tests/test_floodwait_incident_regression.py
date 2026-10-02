"""
Incident Regression Tests: Telegram FloodWait 36809s and Subsystem Resilience.

Validates that:
1. An edit FloodWait of 36809s (10.2 hours) strictly scopes to message edits and NEVER
   freezes unrelated operations (send_message, callbacks, cancellations, uploads).
2. TelegramGate caps any single async FloodWait sleep to MAX_FLOOD_SLEEP (<= 30.0s).
3. Progress updates during active FloodWait cooldown are coalesced and safely dropped
   without blocking tasks, creating retry storms, or generating false success logs.
4. Final completion reporting via report_encode_status() safely attempts edits through
   tg_gate and does not crash the worker or mark a successful encode as failed.
5. enshell() handles large stdout and stderr streams concurrently without pipe deadlock.
6. The something() queue processing loop does not sleep for hours when Telegram reports
   a large FloodWait.
"""

import asyncio
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from telethon.errors import FloodWaitError
except ImportError:
    FloodWaitError = Exception

try:
    from pyrogram.errors import FloodWait as PyroFloodWait
except ImportError:
    PyroFloodWait = Exception

from bot.utils.tg_gate import (
    MAX_FLOOD_SLEEP,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    TelegramGate,
    tg_gate,
)
from bot.utils.msg_utils import edit_message, report_encode_status
from bot.utils.os_utils import enshell
from bot.workers.encoders.encode import Encoder


@pytest.mark.asyncio
async def test_floodwait_36809s_scoped_to_edit_only():
    """Verify that a 36,809s FloodWait on edit operations does not block send or callbacks."""
    gate = TelegramGate(max_concurrent=2)

    # Record 36809s edit floodwait (the exact production incident)
    await gate.record_flood_wait(36809.0, method="edit")

    # Verify scoped remaining times
    edit_rem = gate.get_flood_wait_remaining(method="edit")
    send_rem = gate.get_flood_wait_remaining(method="send")
    callback_rem = gate.get_flood_wait_remaining(method="callback")

    assert edit_rem > 36000.0, f"Expected >36000s edit flood wait, got {edit_rem}"
    assert send_rem == 0.0, f"Send operations must NOT be blocked by edit FloodWait, got {send_rem}"
    assert callback_rem == 0.0, f"Callback operations must NOT be blocked by edit FloodWait, got {callback_rem}"

    # Verify executing a send_message operation proceeds immediately without waiting
    send_mock = AsyncMock(return_value="sent_message_ok")
    t0 = time.time()
    res = await gate.execute(send_mock, priority=PRIORITY_NORMAL)
    t1 = time.time()

    assert res == "sent_message_ok"
    assert t1 - t0 < 1.0, "send_message was blocked by edit cooldown!"

    # Verify executing an answer_callback operation proceeds immediately
    cb_mock = AsyncMock(return_value="callback_ok")
    t0 = time.time()
    cb_res = await gate.execute(cb_mock, priority=PRIORITY_HIGH)
    t1 = time.time()

    assert cb_res == "callback_ok"
    assert t1 - t0 < 1.0, "answer_callback was blocked by edit cooldown!"


@pytest.mark.asyncio
async def test_floodwait_sleep_strictly_capped_at_max_flood_sleep():
    """Verify that any FloodWait exceeding 30s is NEVER waited out in an async sleep."""
    gate = TelegramGate(max_concurrent=2)

    # 36809s flood wait
    await gate.record_flood_wait(36809.0, method="edit")

    # wait_if_flooded must return False immediately without sleeping
    t0 = time.time()
    waited = await gate.wait_if_flooded(max_wait=60.0, method="edit", priority=PRIORITY_NORMAL)
    t1 = time.time()

    assert waited is False
    assert t1 - t0 < 0.5, f"wait_if_flooded slept instead of returning immediately! elapsed: {t1 - t0}s"

    # execute with raise_on_flood=False should return None immediately
    edit_mock = AsyncMock()
    t0 = time.time()
    result = await gate.execute(edit_mock, method="edit", max_wait=5.0, raise_on_flood=False)
    t1 = time.time()

    assert result is None
    assert edit_mock.call_count == 0
    assert t1 - t0 < 0.5, "execute slept on long flood wait!"


@pytest.mark.asyncio
async def test_progress_updates_coalesced_and_discarded_during_floodwait():
    """Verify that 50 rapid progress updates during an edit FloodWait are discarded cleanly."""
    gate = TelegramGate(max_concurrent=2)
    await gate.record_flood_wait(36809.0, method="edit")

    edit_mock = AsyncMock()
    # Emulate 50 rapid progress edit attempts
    results = []
    t0 = time.time()
    for i in range(50):
        res = await gate.execute(
            edit_mock,
            f"Progress {i}%",
            method="edit",
            max_wait=0.0,
            raise_on_flood=False,
            priority=PRIORITY_LOW,
        )
        results.append(res)
    t1 = time.time()

    assert t1 - t0 < 1.0, f"50 progress updates took too long ({t1 - t0:.2f}s); likely blocking sleep"
    assert all(r is None for r in results), "All progress updates during flood must return None"
    assert edit_mock.call_count == 0, "No raw Telegram requests should have been fired"


@pytest.mark.asyncio
async def test_report_encode_status_survives_floodwait_and_preserves_job():
    """Verify that report_encode_status does not crash the worker when edit hits FloodWait 36809s."""
    process = MagicMock()
    process.returncode = 0  # Successful encode

    msg = MagicMock()
    # When edit is called, simulate Telethon FloodWaitError with 36809s
    if hasattr(FloodWaitError, "__call__"):
        fw = FloodWaitError(request=None, capture=36809)
    else:
        fw = RuntimeError("A wait of 36809 seconds is required")
    msg.edit = AsyncMock(side_effect=fw)
    msg.chat_id = -100123456
    msg.id = 789

    # Even if edit throws FloodWait, report_encode_status must not raise and must finish gracefully
    try:
        await report_encode_status(
            process=process,
            _id="test_job_1",
            stderr=b"",
            msg=msg,
            user=123,
            file="output.mkv",
            _is="Encoding",
        )
    except Exception as e:
        pytest.fail(f"report_encode_status raised unhandled exception on FloodWait: {e}")

    # Verify that the edit FloodWait was recorded in the gate
    assert tg_gate.is_flooded(method="edit")


@pytest.mark.asyncio
async def test_enshell_concurrent_pipe_streaming_no_deadlock():
    """Verify enshell reads large stdout and stderr concurrently without pipe buffer deadlock."""
    # Run a Python subprocess that outputs 128KB to stdout and 128KB to stderr
    py_code = (
        "import sys; "
        "sys.stdout.write('O' * 131072); sys.stdout.flush(); "
        "sys.stderr.write('E' * 131072); sys.stderr.flush()"
    )
    cmd = f'"{sys.executable}" -c "{py_code}"'

    try:
        proc, stdout, stderr = await asyncio.wait_for(enshell(cmd), timeout=10.0)
    except asyncio.TimeoutError:
        pytest.fail("enshell deadlocked on concurrent large stdout/stderr pipe buffers!")

    assert proc.returncode == 0
    assert len(stdout) == 131072
    assert len(stderr) > 0


@pytest.mark.asyncio
async def test_something_worker_loop_does_not_sleep_for_hours():
    """Verify that something() queue loop bounds its FloodWait sleep and does not freeze for 10 hours."""
    from bot.startup.after import something

    # Set up global flood wait to 36809s
    await tg_gate.record_flood_wait(36809.0, method="global")

    # In after.py something(), if rem > 30.0s, it logs warning and continues to get_next_processable_job
    with patch("bot.workers.auto.transcode.get_next_processable_job", return_value=(None, None)), \
         patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:

        # Let the loop execute one iteration
        mock_sleep.side_effect = asyncio.CancelledError()

        task = asyncio.create_task(something())
        try:
            await task
        except asyncio.CancelledError:
            pass

        # Check what arguments asyncio.sleep was called with
        # It must NOT have been called with 36809s or min(36809, 15.0) in an infinite flood loop
        for call_args in mock_sleep.call_args_list:
            slept = call_args.args[0]
            assert slept <= 30, f"something() slept for {slept}s; worker loop must never sleep for hours!"


@pytest.mark.asyncio
async def test_send_floodwait_25468s_scoped_and_does_not_block_edits_or_global():
    """Incident A: 25,468s send FloodWait must be scoped to 'send' and not freeze edits or global gate."""
    gate = TelegramGate(max_concurrent=2)

    # Record 25468s send floodwait (the exact startup incident)
    await gate.record_flood_wait(25468.0, method="send_message")

    send_rem = gate.get_flood_wait_remaining(method="send")
    edit_rem = gate.get_flood_wait_remaining(method="edit")
    global_rem = gate.get_flood_wait_remaining()  # Unspecified method should check global

    assert send_rem > 25000.0, f"Expected >25000s send flood wait, got {send_rem}"
    assert edit_rem == 0.0, f"Edit operations must NOT be blocked by send FloodWait, got {edit_rem}"
    assert global_rem == 0.0, f"Global gate must NOT be poisoned by send FloodWait, got {global_rem}"

    # Edit operations should proceed immediately
    edit_mock = AsyncMock(return_value="edited_ok")
    t0 = time.time()
    res = await gate.execute(edit_mock, priority=PRIORITY_NORMAL, method="edit_message")
    t1 = time.time()

    assert res == "edited_ok"
    assert t1 - t0 < 1.0, "edit_message was blocked by send cooldown!"


def test_validate_pyrogram_media_rejects_none_and_invalid_media():
    """Incident B: validate_pyrogram_media must reject None and invalid objects with clear diagnostics."""
    from bot.workers.downloaders.download import validate_pyrogram_media

    # 1. Target is None
    is_valid, media_type, reason = validate_pyrogram_media(None)
    assert not is_valid
    assert media_type == "NoneType"
    assert "None" in reason

    # 2. Text message with no media
    class DummyTextMessage:
        media = None
        text = "Hello world"
        id = 123

    is_valid, media_type, reason = validate_pyrogram_media(DummyTextMessage())
    assert not is_valid
    assert media_type == "message_no_media"

    # 3. Message with video
    class DummyVideoMessage:
        media = MagicMock()
        media.value = "video"
        media.name = "video"
        video = MagicMock()
        id = 456

    is_valid, media_type, reason = validate_pyrogram_media(DummyVideoMessage())
    assert is_valid
    assert "video" in media_type

    # 4. Raw Pyrogram file object with file_id
    class DummyDocument:
        file_id = "BAACAgIAAxkBAAIB..."

    is_valid, media_type, reason = validate_pyrogram_media(DummyDocument())
    assert is_valid
    assert media_type == "DummyDocument"

    # 5. Invalid string / empty string
    is_valid, media_type, reason = validate_pyrogram_media("abc")
    assert not is_valid

    # 6. Valid file_id string
    is_valid, media_type, reason = validate_pyrogram_media("BAACAgIAAxkBAAIBZ123456789")
    assert is_valid


@pytest.mark.asyncio
async def test_downloader_handles_none_media_gracefully_no_attribute_error():
    """Incident B: Downloader.start must safely handle None media without crashing with AttributeError."""
    from bot.workers.downloaders.download import Downloader

    dl = Downloader(sender=12345, _id="test:123")
    mock_event = MagicMock()
    mock_event.edit = AsyncMock()

    # Call start with message=None and file=None
    result = await dl.start(
        dl="test_file.mkv",
        file=None,
        message=None,
        e=mock_event,
    )

    assert result is None
    assert dl.download_error is not None
    assert "Invalid Telegram media" in dl.download_error
    # Must have unregistered cleanly
    assert not dl.is_cancelled


def test_skip_force_evicts_job_with_pending_passes_and_batches():
    """Queue Eviction: skip(queue_id, force=True) must unconditionally pop failed jobs."""
    from bot.config import _bot
    from bot.utils.bot_utils import encode_job as ejob
    from bot.workers.auto.transcode import skip

    dummy_qid = (12345, 999)
    _bot.queue[dummy_qid] = ["test_job", (12345, None), (None, None, [None, "regular"], None, [None, None])]
    _bot.batch_queue[dummy_qid] = ["batch_job"]

    # Set up pending job passes
    ejob.ins.f1 = "ffmpeg_profile_1"
    ejob.ins.f2 = "ffmpeg_profile_2"

    # Normal skip would return early because ejob.pending() is True
    skip(dummy_qid, force=False)
    assert dummy_qid in _bot.queue, "Regular skip should not have popped with pending passes"

    # Force skip MUST pop unconditionally
    skip(dummy_qid, force=True)
    assert dummy_qid not in _bot.queue, "force=True must evict job from _bot.queue"
    assert dummy_qid not in _bot.batch_queue, "force=True must evict job from _bot.batch_queue"
    assert not ejob.pending(), "ejob.complete() must have cleared all pending passes"
