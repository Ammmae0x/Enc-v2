"""
Unit and integration tests for Telegram rate limiting, FloodWait coordination,
status message handling, and queue protection under high load.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch, mock_open
from pyrogram import errors as pyro_errors
from telethon import errors as tele_errors

from bot.config import _bot
from bot.utils.tg_gate import TelegramGate, tg_gate
from bot.workers.auto.transcode import thing
from bot.workers.uploaders.coordinator import UploadStageResult, UploadResult


# ============================================================================
# Test A: Many-job status burst coordination
# ============================================================================

@pytest.mark.asyncio
async def test_many_jobs_status_burst_coordinated_through_gate():
    """
    Simulates 20 concurrent jobs calling send_status_message simultaneously.
    Verifies that all calls pass through tg_gate's concurrency semaphore
    and maximum simultaneous outbound calls never exceed max_concurrent.
    """
    gate = TelegramGate(max_concurrent=4)
    active_concurrent = 0
    max_observed_concurrent = 0
    total_calls = 0

    async def mock_reply(text, quote=True):
        nonlocal active_concurrent, max_observed_concurrent, total_calls
        active_concurrent += 1
        total_calls += 1
        if active_concurrent > max_observed_concurrent:
            max_observed_concurrent = active_concurrent
        await asyncio.sleep(0.02)
        active_concurrent -= 1
        mock_msg = MagicMock()
        mock_msg.id = 1000 + total_calls
        return mock_msg

    # 20 concurrent callers
    tasks = []
    for i in range(20):
        mock_in_msg = MagicMock()
        mock_in_msg.reply = AsyncMock(side_effect=mock_reply)
        tasks.append(gate.send_status_message(chat_id=12345, message=mock_in_msg, text="`Download Pending…`"))

    results = await asyncio.gather(*tasks)

    assert len(results) == 20
    assert all(r is not None for r in results)
    assert max_observed_concurrent <= 4
    assert total_calls == 20


# ============================================================================
# Test B: FloodWait on status message — no fallback storm, bounded wait
# ============================================================================

@pytest.mark.asyncio
async def test_status_message_floodwait_records_cooldown_and_skips_fallback():
    """
    Verifies that when a FloodWait occurs during status message delivery:
    1. tg_gate records the global cooldown.
    2. Zero fallback calls are made (no secondary pyro.send_message).
    3. Caller does not sleep for thousands of seconds (max_wait bounded).
    4. Subsequent status calls check cooldown and skip immediately without calling Telegram.
    """
    gate = TelegramGate(max_concurrent=4)

    mock_in_msg = MagicMock()
    # Simulate a large 9872-second FloodWait from Telegram
    flood_err = pyro_errors.FloodWait(value=9872)
    mock_in_msg.reply = AsyncMock(side_effect=flood_err)

    mock_pyro_send = AsyncMock()

    with patch("bot.pyro.send_message", mock_pyro_send):
        start_t = time.time()
        res = await gate.send_status_message(chat_id=12345, message=mock_in_msg, text="`Download Pending…`", max_wait=3.0)
        elapsed = time.time() - start_t

    # 1. Returned None safely
    assert res is None
    # 2. Did NOT sleep for 9872 seconds! Finished quickly (< 5.0 seconds).
    assert elapsed < 5.0
    # 3. Global FloodWait recorded
    assert gate.get_flood_wait_remaining() > 9000
    # 4. Primary message.reply called exactly once (no retry storm)
    assert mock_in_msg.reply.call_count == 1
    # 5. Fallback pyro.send_message was NEVER called!
    assert mock_pyro_send.call_count == 0

    # 6. Next status message skips immediately without any Telegram RPC
    mock_in_msg_2 = MagicMock()
    mock_in_msg_2.reply = AsyncMock()
    res_2 = await gate.send_status_message(chat_id=12345, message=mock_in_msg_2, text="`Download Pending…`")
    assert res_2 is None
    assert mock_in_msg_2.reply.call_count == 0


# ============================================================================
# Test C: FloodWait on status message does NOT crash or abort media processing
# ============================================================================

@pytest.mark.asyncio
async def test_thing_media_processing_succeeds_even_if_status_message_is_flooded():
    """
    Critical Integration Test:
    Simulates a 9872s FloodWait occurring on the initial "Download Pending…" status message.
    Verifies that:
    - thing() does NOT crash or raise FloodWait
    - thing() does NOT skip/discard the job
    - Media download, encoding, output validation, and upload proceed successfully
    - Downloader receives msg_p=None and completes download cleanly
    """
    q_key = (12345, 201)
    mock_msg = MagicMock()
    mock_msg.chat.id = 12345
    mock_msg.id = 201

    # Simulate message.reply raising FloodWait on status send
    flood_err = pyro_errors.FloodWait(value=9872)
    mock_msg.reply = AsyncMock(side_effect=flood_err)

    _bot.queue.clear()
    _bot.queue[q_key] = [
        "flood_resilient_video.mkv",
        (12345, mock_msg),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.paused.clear()

    # Reset gate floodwait for test
    tg_gate._flood_wait_until = 0.0

    mock_up_message = MagicMock()
    mock_up_message.id = 8888
    mock_up_message.reply = AsyncMock()
    mock_up_message.copy = AsyncMock()

    mock_upload_stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, message=mock_up_message),
        turbo=None,
    )

    mock_encoder = MagicMock()
    mock_encoder.process.returncode = 0
    mock_encoder.start = AsyncMock()
    mock_encoder.callback = AsyncMock()
    mock_encoder.await_completion = AsyncMock(return_value=(b"", b""))

    def fake_file_exists(p):
        if "mux" in str(p):
            return False
        return True

    with patch("bot.workers.auto.transcode.get_var", return_value=False),          patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.downloader") as mock_dl_cls,          patch("bot.workers.auto.transcode.encoder", return_value=mock_encoder),          patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.validate_output_file", new_callable=AsyncMock, return_value=(True, None)),          patch("bot.workers.auto.transcode.upload_to_all", new_callable=AsyncMock, return_value=mock_upload_stage) as mock_upload,          patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.s_remove"),          patch("bot.workers.auto.transcode.info", new_callable=AsyncMock, return_value="http://mediainfo"),          patch("bot.workers.auto.transcode.forward_", new_callable=AsyncMock),          patch("bot.workers.auto.transcode.size_of", return_value=1000000),          patch("bot.workers.auto.transcode.file_exists", side_effect=fake_file_exists),          patch("bot.workers.auto.transcode.ejob.pending", side_effect=["dummy_param.txt", None, None, None]),          patch("builtins.open", mock_open(read_data="ffmpeg -i {} -c copy {}")),          patch("bot.utils.screenshot_utils.generate_screenshots", new_callable=AsyncMock, return_value=[]),          patch("bot.workers.uploaders.gallery.upload_screenshot_gallery", new_callable=AsyncMock, return_value=[]):

        mock_dl_inst = MagicMock()
        mock_dl_inst.is_cancelled = False
        mock_dl_inst.download_error = None
        mock_dl_inst.clean_download = AsyncMock()
        mock_dl_inst.start = AsyncMock(return_value="flood_resilient_video.mkv")
        mock_dl_cls.return_value = mock_dl_inst

        # Execute thing() — must NOT crash or fail despite FloodWait on status message
        await thing()

    # 1. Video upload succeeded
    mock_upload.assert_called_once()
    # 2. Downloader was invoked and completed
    mock_dl_inst.start.assert_called_once()
    # 3. Downloader received msg_p=None because status message was safely skipped
    passed_msg_p = mock_dl_inst.start.call_args[0][3]
    assert passed_msg_p is None
    # 4. Job completed cleanly and removed from queue on normal success
    assert q_key not in _bot.queue


# ============================================================================
# Test D: Queue Protection — Active FloodWait pauses workers, preserves jobs
# ============================================================================

@pytest.mark.asyncio
async def test_active_floodwait_pauses_something_and_preserves_all_queued_jobs():
    """
    Verifies that when a Telegram FloodWait is active:
    - something() pauses and checks cooldown without calling thing()
    - Queued jobs are NOT burned through, popped, or discarded from MongoDB
    - Queue length remains constant
    """
    from bot.startup.after import something

    q_key_1 = (12345, 301)
    q_key_2 = (12345, 302)
    _bot.queue.clear()
    _bot.queue[q_key_1] = ["job_1.mkv", (12345, MagicMock()), (None, None, ("tg", "None"), None, (False, None))]
    _bot.queue[q_key_2] = ["job_2.mkv", (12345, MagicMock()), (None, None, ("tg", "None"), None, (False, None))]

    # Set active FloodWait of 600 seconds
    await tg_gate.record_flood_wait(600.0, method="messages.SendMessage")
    assert tg_gate.get_flood_wait_remaining() > 500

    mock_thing = AsyncMock()
    sleep_calls = []

    async def mock_sleep(sec):
        sleep_calls.append(sec)
        # Cancel after 2 iterations to end test loop
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    with patch("bot.startup.after.thing", mock_thing),          patch("bot.startup.after.asyncio.sleep", side_effect=mock_sleep):
        try:
            await something()
        except asyncio.CancelledError:
            pass

    # 1. thing() was NEVER called during active FloodWait!
    mock_thing.assert_not_called()
    # 2. something() paused in controlled intervals
    assert len(sleep_calls) >= 2
    assert all(s <= 15.0 for s in sleep_calls)
    # 3. Both jobs remain 100% intact in the queue! Zero jobs burnt!
    assert q_key_1 in _bot.queue
    assert q_key_2 in _bot.queue
    assert len(_bot.queue) == 2
