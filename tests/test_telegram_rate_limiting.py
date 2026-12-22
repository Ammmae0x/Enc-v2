"""
Unit and integration tests for Telegram rate limiting, FloodWait coordination,
status message handling, and queue protection under high load.
"""

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest
from pyrogram import errors as pyro_errors

from bot.config import _bot
from bot.utils.log_utils import log
from bot.utils.tg_gate import TelegramGate, tg_gate
from bot.workers.auto.transcode import thing
from bot.workers.downloaders.download import Downloader
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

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
        max_observed_concurrent = max(max_observed_concurrent, active_concurrent)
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
async def test_thing_media_processing_succeeds_even_if_status_message_is_flooded(monkeypatch):
    """
    Critical Integration Test:
    Simulates a 9872s FloodWait occurring on the initial "Download Pending…" status message.
    Verifies that:
    - thing() does NOT crash or raise FloodWait
    - thing() does NOT skip/discard the job
    - Media download, encoding, output validation, and upload proceed successfully
    - Downloader receives msg_p=None and completes download cleanly
    """
    # This test exercises Telegram FloodWait, not the disk-space guard.
    # Model a healthy disk so a small CI workspace cannot pause the job.
    monkeypatch.setattr("bot.workers.auto.transcode.get_disk_guard_status",
                        lambda *args, **kwargs: {"ok": True, "free_gb": 50.0})
    q_key = (12345, 201)
    mock_msg = MagicMock()
    mock_msg.chat.id = 12345
    mock_msg.id = 201
    mock_msg.empty = False
    mock_msg.media = "video"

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
    Verifies that when a global Telegram FloodWait is active:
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
    await tg_gate.record_flood_wait(600.0, method="global")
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


# ============================================================================
# Test E: Global FloodWait coordination across queued callers
# ============================================================================

@pytest.mark.asyncio
async def test_global_floodwait_queuing_callers_observe_cooldown_without_calling_telegram():
    """
    Simulates:
    - Caller A enters semaphore and triggers a 1669s FloodWait.
    - Caller B and Caller C were queued waiting for the semaphore.
    - When Caller A records the FloodWait and exits, Caller B and C acquire the
      semaphore, observe the new cooldown inside the lock, and skip immediately.
    - Telegram RPC is called EXACTLY ONCE (by Caller A), never by B or C!
    """
    gate = TelegramGate(max_concurrent=1)
    rpc_call_count = 0

    async def mock_tg_rpc():
        nonlocal rpc_call_count
        rpc_call_count += 1
        if rpc_call_count == 1:
            err = pyro_errors.FloodWait(value=1669)
            raise err
        return "unexpected_success"

    # Launch 3 callers concurrently
    tasks = [
        gate.execute(mock_tg_rpc, max_retries=1, max_wait=2.0, raise_on_flood=False)
        for _ in range(3)
    ]
    results = await asyncio.gather(*tasks)

    # 1. All return None safely
    assert results == [None, None, None]
    # 2. Telegram RPC was called ONLY by Caller 1; Caller 2 and 3 did NOT call Telegram!
    assert rpc_call_count == 1
    # 3. Global cooldown is recorded
    assert gate.get_flood_wait_remaining() > 1600


# ============================================================================
# Test F: NoneType logging elimination
# ============================================================================

def test_floodwait_logging_produces_no_nonetype_none(caplog):
    """
    Verifies that calling log() with string messages or during FloodWait
    never outputs 'NoneType: None' to logger outputs.
    """
    caplog.clear()
    with caplog.at_level(logging.INFO):
        # Call log with string message directly
        log("[telegram-gate] FloodWait detected: method=messages.SendMessage wait=1669s active_callers=0")
        log("[telegram-gate] Skipping status message ('Download Pending…') due to active FloodWait (1669.0s remaining)")
        log("[telegram-gate] Pausing request for active FloodWait cooldown (1669.0s remaining)...")

    # Assert that no log line contains "NoneType: None"
    for record in caplog.records:
        assert "NoneType: None" not in record.message
        assert "NoneType: None" not in record.getMessage()

    # Assert meaningful content was logged
    assert any("[telegram-gate] FloodWait detected" in r.message for r in caplog.records)


# ============================================================================
# Test G: EditMessage throttling and FloodWait drop
# ============================================================================

@pytest.mark.asyncio
async def test_progress_edit_throttling_and_floodwait_drop():
    """
    Verifies:
    1. Rapid progress callbacks (30 rapid calls) are throttled to 8-second intervals.
    2. When tg_gate is flooded, progress edits are immediately dropped without calling Telegram.
    """
    dl = Downloader(sender=12345)
    mock_message = MagicMock()
    mock_message.photo = False
    mock_message.edit_text = AsyncMock()

    app = MagicMock()
    start = time.time() - 2.0

    # Reset gate
    tg_gate._flood_wait_until = 0.0

    # Simulate 30 rapid chunks
    for i in range(1, 31):
        await dl.progress_for_pyrogram(
            current=i * 1024 * 1024,
            total=500 * 1024 * 1024,
            app=app,
            ud_type="Downloading",
            message=mock_message,
            start=start,
        )

    # Exactly 1 edit dispatched
    assert mock_message.edit_text.call_count == 1

    # Now simulate active FloodWait
    await tg_gate.record_flood_wait(300.0)

    # Subsequent progress chunks during FloodWait must NOT call edit_text
    dl._last_progress_edit = 0.0  # reset timer
    await dl.progress_for_pyrogram(
        current=100 * 1024 * 1024,
        total=500 * 1024 * 1024,
        app=app,
        ud_type="Downloading",
        message=mock_message,
        start=start,
    )

    # edit_text was NOT called again because gate is flooded!
    assert mock_message.edit_text.call_count == 1
    tg_gate._flood_wait_until = 0.0


# ============================================================================
# Test H: Recovery — Operations resume normally after cooldown expires
# ============================================================================

@pytest.mark.asyncio
async def test_telegram_operations_resume_normally_after_cooldown_expires():
    """
    Verifies that after the FloodWait cooldown expires:
    - is_flooded() becomes False
    - tg_gate.execute() resumes executing Telegram calls normally
    """
    gate = TelegramGate(max_concurrent=2)
    # Set a tiny cooldown of 0.05s
    await gate.record_flood_wait(0.05)
    assert gate.is_flooded() is True

    # Sleep past the cooldown
    await asyncio.sleep(0.07)
    assert gate.is_flooded() is False
    assert gate.get_flood_wait_remaining() == 0.0

    # Dispatch normal call
    mock_call = AsyncMock(return_value="recovered")
    res = await gate.execute(mock_call)
    assert res == "recovered"
    assert mock_call.call_count == 1
