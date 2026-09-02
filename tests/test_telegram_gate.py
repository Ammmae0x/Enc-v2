"""
Unit tests for TelegramGate concurrency control, FloodWait coordination,
entity caching, and progress update throttling.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.utils.tg_gate import TelegramGate, tg_gate
from bot.workers.downloaders.download import Downloader
from bot.workers.uploaders.upload import Uploader


# ============================================================================
# 1. Bounded Concurrency & Request Gate Tests
# ============================================================================

@pytest.mark.asyncio
async def test_telegram_gate_bounded_concurrency():
    gate = TelegramGate(max_concurrent=3)
    active = 0
    max_observed = 0

    async def mock_tg_call(i):
        nonlocal active, max_observed
        active += 1
        max_observed = max(max_observed, active)
        await asyncio.sleep(0.05)
        active -= 1
        return f"result_{i}"

    tasks = [gate.execute(mock_tg_call, i) for i in range(10)]
    results = await asyncio.gather(*tasks)

    assert len(results) == 10
    assert results == [f"result_{i}" for i in range(10)]
    assert max_observed <= 3


# ============================================================================
# 2. FloodWait Coordination & Cooldown Window Tests
# ============================================================================

@pytest.mark.asyncio
async def test_telegram_gate_pyrogram_floodwait_coordination():
    gate = TelegramGate(max_concurrent=5)
    from pyrogram import errors as pyro_errors

    call_count = 0

    async def mock_flooding_call():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            err = pyro_errors.FloodWait(value=1)
            err.value = 0.25
            raise err
        return "success"

    start_time = time.time()
    result = await gate.execute(mock_flooding_call)
    elapsed = time.time() - start_time

    assert result == "success"
    assert call_count == 2
    assert elapsed >= 0.18


@pytest.mark.asyncio
async def test_telegram_gate_shared_floodwait_pauses_concurrent_calls():
    gate = TelegramGate(max_concurrent=5)
    await gate.record_flood_wait(0.2)

    start_time = time.time()
    executed = False

    async def mock_call():
        nonlocal executed
        executed = True
        return "done"

    result = await gate.execute(mock_call)
    elapsed = time.time() - start_time

    assert result == "done"
    assert executed is True
    assert elapsed >= 0.18


# ============================================================================
# 3. Entity Caching Tests (User & Bot Me)
# ============================================================================

@pytest.mark.asyncio
async def test_telegram_gate_user_caching():
    gate = TelegramGate()
    mock_client = MagicMock()
    mock_user = MagicMock()
    mock_user.id = 12345
    mock_user.first_name = "Alice"
    mock_client.get_users = AsyncMock(return_value=mock_user)

    # First lookup should query client
    user1 = await gate.get_cached_user(mock_client, 12345, ttl=10.0)
    assert user1.first_name == "Alice"
    assert mock_client.get_users.call_count == 1

    # Second lookup within TTL should return cached object without querying client
    user2 = await gate.get_cached_user(mock_client, 12345, ttl=10.0)
    assert user2.first_name == "Alice"
    assert mock_client.get_users.call_count == 1


@pytest.mark.asyncio
async def test_telegram_gate_me_caching():
    gate = TelegramGate()
    mock_client = MagicMock()
    mock_me = MagicMock()
    mock_me.first_name = "EncoderBot"
    mock_client.get_me = AsyncMock(return_value=mock_me)

    me1 = await gate.get_cached_me(mock_client, "tele", ttl=10.0)
    assert me1.first_name == "EncoderBot"
    assert mock_client.get_me.call_count == 1

    me2 = await gate.get_cached_me(mock_client, "tele", ttl=10.0)
    assert me2.first_name == "EncoderBot"
    assert mock_client.get_me.call_count == 1


# ============================================================================
# 4. Progress Callback Throttling Tests
# ============================================================================

@pytest.mark.asyncio
async def test_downloader_progress_throttles_rapid_chunks():
    dl = Downloader(sender=12345)
    mock_message = MagicMock()
    mock_message.photo = False
    mock_message.edit_text = AsyncMock()

    app = MagicMock()
    start = time.time() - 1.0

    # Simulate 50 chunks arriving rapidly within 100ms
    for i in range(1, 51):
        await dl.progress_for_pyrogram(
            current=i * 1024 * 1024,
            total=500 * 1024 * 1024,
            app=app,
            ud_type="Downloading",
            message=mock_message,
            start=start,
        )

    # Exactly 1 edit request should have been dispatched, not 50!
    assert mock_message.edit_text.call_count == 1


@pytest.mark.asyncio
async def test_uploader_progress_throttles_rapid_chunks_and_fires_on_completion():
    up = Uploader(sender=12345)
    mock_message = MagicMock()
    mock_message.photo = False
    mock_message.edit_text = AsyncMock()

    app = MagicMock()
    start = time.time() - 2.0

    # Rapid progress callbacks
    for i in range(1, 20):
        await up.progress_for_pyrogram(
            current=i * 1024 * 1024,
            total=100 * 1024 * 1024,
            app=app,
            ud_type="Uploading",
            message=mock_message,
            start=start,
            file_info="test.mkv",
        )

    assert mock_message.edit_text.call_count == 1

    # Simulate completion (current == total)
    await up.progress_for_pyrogram(
        current=100 * 1024 * 1024,
        total=100 * 1024 * 1024,
        app=app,
        ud_type="Uploading",
        message=mock_message,
        start=start,
        file_info="test.mkv",
    )

    # Must immediately trigger on completion
    assert mock_message.edit_text.call_count == 2
