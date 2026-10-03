"""
Deterministic unit and integration tests for TelegramGate centralized control-plane request pacing,
adaptive FloodWait backoff, priority handling, and media plane isolation.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.utils.tg_gate import (
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    TelegramGate,
)


@pytest.mark.asyncio
async def test_concurrent_send_message_calls_are_paced():
    """
    Verify that multiple concurrent send_message calls are serialized and spaced
    by at least the configured min_interval.
    """
    gate = TelegramGate(max_concurrent=3, min_interval=0.10, jitter=0.0)
    timestamps = []

    async def mock_send(i):
        timestamps.append(time.monotonic())
        return f"send_{i}"

    tasks = [
        gate.execute(mock_send, i, method="send_message")
        for i in range(3)
    ]
    results = await asyncio.gather(*tasks)

    assert results == ["send_0", "send_1", "send_2"]
    assert len(timestamps) == 3

    # Check spacing between consecutive executions
    diff1 = timestamps[1] - timestamps[0]
    diff2 = timestamps[2] - timestamps[1]
    assert diff1 >= 0.06, f"Expected >= 0.06s spacing, got {diff1:.3f}s"
    assert diff2 >= 0.06, f"Expected >= 0.06s spacing, got {diff2:.3f}s"
    assert timestamps[-1] - timestamps[0] >= 0.16, f"Expected total span >= 0.16s, got {timestamps[-1] - timestamps[0]:.3f}s"


@pytest.mark.asyncio
async def test_concurrent_edit_message_calls_are_paced():
    """
    Verify that concurrent edit_message calls share the centralized pacer
    and do not burst simultaneously.
    """
    gate = TelegramGate(max_concurrent=3, min_interval=0.10, jitter=0.0)
    timestamps = []

    async def mock_edit(i):
        timestamps.append(time.monotonic())
        return f"edit_{i}"

    tasks = [
        gate.execute(mock_edit, i, method="edit_message")
        for i in range(3)
    ]
    results = await asyncio.gather(*tasks)

    assert results == ["edit_0", "edit_1", "edit_2"]
    diff = timestamps[1] - timestamps[0]
    assert diff >= 0.06, f"Expected >= 0.06s spacing, got {diff:.3f}s"
    assert timestamps[-1] - timestamps[0] >= 0.16, f"Expected total span >= 0.16s, got {timestamps[-1] - timestamps[0]:.3f}s"


@pytest.mark.asyncio
async def test_mixed_send_edit_calls_share_pacer():
    """
    Verify that mixed send and edit calls are governed by the same central pacer.
    """
    gate = TelegramGate(max_concurrent=3, min_interval=0.10, jitter=0.0)
    timestamps = []

    async def mock_call(name):
        timestamps.append((name, time.monotonic()))
        return name

    tasks = [
        gate.execute(mock_call, "send_1", method="send_message"),
        gate.execute(mock_call, "edit_1", method="edit_message_text"),
        gate.execute(mock_call, "send_2", method="send_message"),
    ]
    results = await asyncio.gather(*tasks)

    assert len(results) == 3
    # Check spacing between all 3 events regardless of method type
    for i in range(len(timestamps) - 1):
        diff = timestamps[i + 1][1] - timestamps[i][1]
        assert diff >= 0.06, f"Expected >= 0.06s spacing between {timestamps[i][0]} and {timestamps[i+1][0]}, got {diff:.3f}s"
    assert timestamps[-1][1] - timestamps[0][1] >= 0.16


@pytest.mark.asyncio
async def test_high_priority_requests_not_starved():
    """
    Verify that high priority requests use reduced spacing and complete successfully.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.1, jitter=0.0)

    t0 = time.monotonic()
    res = await gate.execute(AsyncMock(return_value="urgent"), method="send_message", priority=PRIORITY_HIGH)
    elapsed = time.monotonic() - t0

    assert res == "urgent"
    assert elapsed < 0.2


@pytest.mark.asyncio
async def test_low_priority_progress_updates_coalesced_and_dropped():
    """
    Verify that low priority requests (such as FFmpeg progress edits with max_wait=0.0)
    drop immediately when a previous request is occupying the pacing window.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.15, jitter=0.0)

    # First normal request occupies the current slot
    t1 = gate.execute(AsyncMock(return_value="first"), method="send_message", priority=PRIORITY_NORMAL)

    # Low priority request with max_wait=0.0 dispatched immediately afterwards
    t2 = gate.execute(AsyncMock(return_value="progress"), method="edit_message", priority=PRIORITY_LOW, max_wait=0.0, raise_on_flood=False)

    r1, r2 = await asyncio.gather(t1, t2)

    assert r1 == "first"
    # Low priority request was dropped because it would have required waiting!
    assert r2 is None
    assert gate.get_stats()["coalesced_edits"] >= 1


@pytest.mark.asyncio
async def test_media_plane_calls_never_delayed_by_control_pacer():
    """
    CRITICAL: Verify that media transfers (download_media, reply_video, reply_document)
    bypass control-plane pacing completely and execute immediately with zero delay.
    """
    # Configure an intentionally large 5.0s control-plane interval
    gate = TelegramGate(max_concurrent=1, min_interval=5.0, jitter=0.0)

    # Occupy the control-plane pacer
    _ = await gate.execute(AsyncMock(return_value="control"), method="send_message")

    # Media transfer arrives right away
    t0 = time.monotonic()
    media_res = await gate.execute(AsyncMock(return_value="media_bytes"), method="download_media")
    elapsed = time.monotonic() - t0

    assert media_res == "media_bytes"
    # Media call executed instantly without waiting for the 5.0s control interval!
    assert elapsed < 0.5, f"Media plane was delayed! Elapsed: {elapsed:.2f}s"


@pytest.mark.asyncio
async def test_send_media_group_pacing_and_dedicated_semaphore():
    """
    Verify that send_media_group routes through the dedicated media group semaphore
    and observes control-plane pacing.
    """
    gate = TelegramGate(max_concurrent=1, min_interval=0.10, jitter=0.0)
    timestamps = []

    async def mock_album():
        timestamps.append(time.monotonic())
        return "album_sent"

    async def mock_msg():
        timestamps.append(time.monotonic())
        return "msg_sent"

    t1 = gate.execute(mock_msg, method="send_message")
    t2 = gate.execute_media_group(mock_album)

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == "msg_sent"
    assert r2 == "album_sent"

    diff = timestamps[1] - timestamps[0]
    assert diff >= 0.06, f"Album was not paced with control traffic: diff={diff:.3f}s"


@pytest.mark.asyncio
async def test_floodwait_scoped_cooldown():
    """
    Verify that an edit FloodWait strictly scopes to edit operations
    and does not block send or media methods.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.0)

    await gate.record_flood_wait(120.0, method="edit")

    assert gate.is_flooded(method="edit") is True
    assert gate.is_flooded(method="send") is False
    assert gate.get_flood_wait_remaining(method="edit") > 100.0
    assert gate.get_flood_wait_remaining(method="send") == 0.0


@pytest.mark.asyncio
async def test_repeated_floodwait_causes_adaptive_backoff_escalation():
    """
    Verify that consecutive FloodWaits escalate the pacer's current interval:
    baseline -> 2.0x -> 3.5x.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=1.0, jitter=0.0)
    assert gate._current_interval == 1.0

    # 1st FloodWait
    await gate.record_flood_wait(5.0, method="edit")
    assert gate._current_interval == 2.0

    # 2nd FloodWait
    await gate.record_flood_wait(5.0, method="edit")
    assert gate._current_interval == 3.5


@pytest.mark.asyncio
async def test_adaptive_backoff_recovers_after_quiet_period():
    """
    Verify that after quiet period exceeds recovery_quiet_period,
    the pacer interval gradually decays back to baseline.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=1.0, jitter=0.0, recovery_quiet_period=0.1)

    # Cause backoff escalation
    await gate.record_flood_wait(2.0, method="edit")
    assert gate._current_interval == 2.0

    # Simulate quiet period passing
    await asyncio.sleep(0.15)

    # Next request triggers recovery
    allowed = await gate._acquire_pacing_slot(priority=PRIORITY_NORMAL)
    assert allowed is True

    # Interval has decayed back toward baseline
    assert gate._current_interval <= 1.4


@pytest.mark.asyncio
async def test_category_floodwait_does_not_globally_freeze_unrelated_work():
    """
    Verify that an edit FloodWait does NOT block send_message or media downloads.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.0)

    # Record 60s edit FloodWait
    await gate.record_flood_wait(60.0, method="edit")

    # send_message executes without waiting
    send_mock = AsyncMock(return_value="sent")
    res_send = await gate.execute(send_mock, method="send_message", max_wait=1.0)
    assert res_send == "sent"

    # media download executes without waiting
    dl_mock = AsyncMock(return_value="downloaded")
    res_dl = await gate.execute(dl_mock, method="download_media")
    assert res_dl == "downloaded"


@pytest.mark.asyncio
async def test_safe_edit_message_deduplicates_identical_content():
    """
    Verify that safe_edit_message deduplicates identical text and buttons.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.0)

    mock_msg = MagicMock()
    mock_msg.chat_id = 9999
    mock_msg.id = 1111
    mock_msg.edit = AsyncMock(return_value=mock_msg)

    # First edit
    res1 = await gate.safe_edit_message(mock_msg, "Same text content", buttons=None)
    assert res1 == mock_msg
    assert mock_msg.edit.call_count == 1

    # Second edit with identical content
    res2 = await gate.safe_edit_message(mock_msg, "Same text content", buttons=None)
    assert res2 == mock_msg
    # Was deduplicated without calling Telegram again!
    assert mock_msg.edit.call_count == 1
    assert gate.get_stats()["coalesced_edits"] >= 1
