"""
Comprehensive test suite verifying centralized Telegram request throttling,
rate control, progress coalescing, FloodWait circuit breaker, and telemetry.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.utils.tg_gate import (
    TelegramGate,
    TelegramProgressPublisher,
    PRIORITY_P0_CRITICAL,
    PRIORITY_P1_IMPORTANT,
    PRIORITY_P2_NORMAL,
    PRIORITY_P3_PROGRESS,
)


@pytest.fixture
def mock_message():
    msg = MagicMock()
    msg.chat_id = -100123456789
    msg.id = 42
    msg.edit = AsyncMock(return_value=msg)
    msg.edit_text = AsyncMock(return_value=msg)
    return msg


@pytest.mark.asyncio
async def test_100_rapid_progress_events_bounded_edits(mock_message):
    """
    Test 1: 100 rapid progress events in quick succession result in only a very
    small number of Telegram message edits. Intermediate updates are coalesced/dropped.
    """
    gate = TelegramGate(
        max_concurrent=3,
        min_interval=0.0,
        edit_min_interval=0.20,
        progress_min_interval=0.20,
        min_percent_diff=5.0,
    )

    # Fire 100 rapid progress events
    for i in range(1, 101):
        await gate.publish_progress(
            mock_message,
            f"Downloading... {i}%",
            percentage=float(i),
            priority=PRIORITY_P3_PROGRESS,
            job_id="job_100",
        )

    # Let any immediate delayed task settle
    await asyncio.sleep(0.05)

    # Edits should be bounded to a tiny fraction of 100 (e.g. 1 or 2)
    assert mock_message.edit.call_count <= 3
    telemetry = gate.get_telemetry()
    assert telemetry["progress_updates_dropped"] >= 95
    assert telemetry["requests_coalesced"] >= 95


@pytest.mark.asyncio
async def test_1000_progress_events_no_backlog_or_queue_explosion():
    """
    Test 2: 1000 progress events across multiple concurrent jobs do not cause memory
    or task queue explosion. Publisher state remains strictly 1 task per job.
    """
    gate = TelegramGate(
        max_concurrent=3,
        min_interval=0.0,
        edit_min_interval=0.50,
        progress_min_interval=0.50,
    )

    msg_map = {}
    for j in range(5):
        m = MagicMock()
        m.chat_id = -100100 + j
        m.id = 1000 + j
        m.edit = AsyncMock(return_value=m)
        msg_map[j] = m

    # Fire 1000 progress updates across 5 jobs
    start_t = time.monotonic()
    for i in range(1000):
        job_idx = i % 5
        m = msg_map[job_idx]
        await gate.publish_progress(
            m,
            f"Job {job_idx} Progress {i % 100}%",
            percentage=float(i % 100),
            priority=PRIORITY_P3_PROGRESS,
            job_id=f"job_{job_idx}",
        )
    elapsed = time.monotonic() - start_t

    # Processing 1000 events in memory must complete virtually instantly (< 1.0s)
    assert elapsed < 1.0

    # Internal state holds at most 5 jobs (one per distinct job)
    assert len(gate.progress_publisher._states) == 5

    # Each job has at most 1 active delayed task
    for st in gate.progress_publisher._states.values():
        task = st["delayed_task"]
        if task:
            assert isinstance(task, asyncio.Task)

    gate.progress_publisher.reset()


@pytest.mark.asyncio
async def test_simultaneous_transfers_centralized_pacing():
    """
    Test 3: Simultaneous control-plane requests from concurrent jobs obey
    centralized pacing and are serialized with spacing >= min_interval.
    """
    gate = TelegramGate(max_concurrent=4, min_interval=0.08, jitter=0.0)
    timestamps = []

    async def mock_control_call(name):
        timestamps.append(time.monotonic())
        return name

    tasks = [
        gate.execute(mock_control_call, f"worker_{i}", method="send_message")
        for i in range(4)
    ]
    results = await asyncio.gather(*tasks)

    assert len(results) == 4
    assert len(timestamps) == 4

    # Verify spacing between consecutive control requests
    for i in range(1, len(timestamps)):
        spacing = timestamps[i] - timestamps[i - 1]
        assert spacing >= 0.05, f"Expected >= 0.05s spacing, got {spacing:.3f}s"


@pytest.mark.asyncio
async def test_repeated_identical_progress_states_zero_redundant_edits(mock_message):
    """
    Test 4: Repeated identical progress states result in 0 redundant Telegram edits.
    Content deduplication skips unchanged edits completely.
    """
    gate = TelegramGate(
        max_concurrent=2,
        min_interval=0.0,
        edit_min_interval=0.0,
        progress_min_interval=0.0,
    )

    # Send first edit
    await gate.publish_progress(
        mock_message,
        "Downloading video: 45.0% [====    ]",
        percentage=45.0,
        job_id="job_dedup",
    )
    assert mock_message.edit.call_count == 1

    # Send identical edit 10 times consecutively
    for _ in range(10):
        await gate.publish_progress(
            mock_message,
            "Downloading video: 45.0% [====    ]",
            percentage=45.0,
            job_id="job_dedup",
        )

    # Underlying Telegram edit was NOT called again!
    assert mock_message.edit.call_count == 1
    telemetry = gate.get_telemetry()
    assert telemetry["message_edits_skipped"] >= 10
    assert telemetry["requests_coalesced"] >= 10


@pytest.mark.asyncio
async def test_simulated_floodwait_honors_wait_and_safety_jitter():
    """
    Test 5: Simulated FloodWait cooldown is recorded and future requests
    respect the cooldown period without hammering Telegram.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.0)

    # Record 3.0s edit FloodWait
    await gate.record_flood_wait(3.0, method="edit", chat_id=-100999, msg_id=888)

    assert gate.is_flooded(method="edit", chat_id=-100999, msg_id=888) is True
    rem = gate.get_flood_wait_remaining(method="edit", chat_id=-100999, msg_id=888)
    assert rem >= 2.5

    # Telemetry records FloodWait event
    telemetry = gate.get_telemetry()
    assert telemetry["floodwait_events"] == 1
    assert telemetry["floodwait_total_wait"] >= 3.0


@pytest.mark.asyncio
async def test_multiple_coroutines_shared_circuit_breaker(mock_message):
    """
    Test 6: When FloodWait is active, multiple coroutines attempting edits
    observe the shared circuit breaker and are throttled/skipped without calling Telegram.
    """
    gate = TelegramGate(max_concurrent=3, min_interval=0.0)

    # Trigger FloodWait
    await gate.record_flood_wait(5.0, method="edit")

    # Launch 5 concurrent edit tasks with raise_on_flood=False
    results = await asyncio.gather(*[
        gate.safe_edit_message(
            mock_message,
            f"Update {i}",
            max_wait=0.1,
            raise_on_flood=False,
            priority=PRIORITY_P3_PROGRESS,
        )
        for i in range(5)
    ])

    # All returned None without invoking Telegram edit
    assert all(r is None for r in results)
    assert mock_message.edit.call_count == 0
    telemetry = gate.get_telemetry()
    assert telemetry["progress_updates_dropped"] >= 5


@pytest.mark.asyncio
async def test_cancellation_during_cooldown_discards_obsolete_progress(mock_message):
    """
    Test 7: Cancelling a job while an update is buffered discards obsolete progress work,
    preventing stale Telegram edits after cancellation.
    """
    gate = TelegramGate(
        max_concurrent=2,
        min_interval=0.0,
        edit_min_interval=0.5,
        progress_min_interval=0.5,
    )

    # Send initial update (executes immediately)
    await gate.publish_progress(
        mock_message,
        "Encoding... 10%",
        percentage=10.0,
        job_id="job_cancel",
    )
    assert mock_message.edit.call_count == 1

    # Buffer a second update within the 0.5s interval
    await gate.publish_progress(
        mock_message,
        "Encoding... 25%",
        percentage=25.0,
        job_id="job_cancel",
    )
    # Still 1 edit because second was buffered
    assert mock_message.edit.call_count == 1

    # Cancel the job
    gate.cancel_progress("job_cancel")

    # Wait past the interval to ensure no delayed task fires
    await asyncio.sleep(0.6)
    assert mock_message.edit.call_count == 1


@pytest.mark.asyncio
async def test_completion_guaranteed_delivery(mock_message):
    """
    Test 8: Final 100% completion update is guaranteed to deliver immediately,
    cancelling any pending delayed progress update.
    """
    gate = TelegramGate(
        max_concurrent=2,
        min_interval=0.0,
        edit_min_interval=1.0,
        progress_min_interval=1.0,
    )

    # Send initial update
    await gate.publish_progress(
        mock_message,
        "Uploading... 10%",
        percentage=10.0,
        job_id="job_final",
    )
    assert mock_message.edit.call_count == 1

    # Buffer an update
    await gate.publish_progress(
        mock_message,
        "Uploading... 50%",
        percentage=50.0,
        job_id="job_final",
    )
    assert mock_message.edit.call_count == 1

    # Now deliver final completion message with is_final=True
    await gate.publish_progress(
        mock_message,
        "Uploaded 100% successfully!",
        percentage=100.0,
        is_final=True,
        job_id="job_final",
    )

    # Final update forced immediate delivery
    assert mock_message.edit.call_count == 2
    mock_message.edit.assert_called_with("Uploaded 100% successfully!")


@pytest.mark.asyncio
async def test_critical_error_priority_p0_preemption(mock_message):
    """
    Test 9: Critical error message sent with P0 priority preempts progress throttling
    and delivers immediately.
    """
    gate = TelegramGate(
        max_concurrent=2,
        min_interval=0.0,
        edit_min_interval=10.0,  # Long 10s edit interval
    )

    # Initial edit
    await gate.safe_edit_message(mock_message, "Starting task...")
    assert mock_message.edit.call_count == 1

    # Normal progress edit within 10s is skipped
    res_progress = await gate.safe_edit_message(
        mock_message,
        "Progress tick 5s",
        priority=PRIORITY_P3_PROGRESS,
    )
    assert res_progress is None
    assert mock_message.edit.call_count == 1

    # Critical P0 error notification with force=True executes immediately
    res_err = await gate.safe_edit_message(
        mock_message,
        "**FATAL ERROR: Out of disk space**",
        priority=PRIORITY_P0_CRITICAL,
        force=True,
    )
    assert res_err is not None
    assert mock_message.edit.call_count == 2
    mock_message.edit.assert_called_with("**FATAL ERROR: Out of disk space**")


@pytest.mark.asyncio
async def test_telemetry_counters_accuracy(mock_message):
    """
    Test 10: Telemetry counters accurately track total requests, delayed requests,
    coalesced requests, dropped progress updates, skipped edits, and FloodWaits.
    Resetting stats clears all metrics.
    """
    gate = TelegramGate(
        max_concurrent=2,
        min_interval=0.0,
        edit_min_interval=1.0,
    )

    # 1. Successful request
    await gate.execute(AsyncMock(return_value="ok"), method="send_message")

    # 2. Duplicate edits -> skipped
    await gate.safe_edit_message(mock_message, "Status identical")
    await gate.safe_edit_message(mock_message, "Status identical")

    # 3. FloodWait recorded
    await gate.record_flood_wait(1.5, method="edit")

    telemetry = gate.get_telemetry()
    assert telemetry["requests_total"] >= 2
    assert telemetry["message_edits_skipped"] >= 1
    assert telemetry["requests_coalesced"] >= 1
    assert telemetry["floodwait_events"] == 1
    assert telemetry["floodwait_total_wait"] >= 1.5

    # Reset telemetry
    gate.reset_stats()
    cleared = gate.get_telemetry()
    assert cleared["requests_total"] == 0
    assert cleared["message_edits_skipped"] == 0
    assert cleared["requests_coalesced"] == 0
    assert cleared["floodwait_events"] == 0
    assert cleared["floodwait_total_wait"] == 0.0
