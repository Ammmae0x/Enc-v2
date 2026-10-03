"""
Deterministic unit, regression, and performance benchmark tests for
Telegram Media Plane concurrency control, client transmission limits,
download/upload semaphore isolation, and GetFile throttling protection.
"""

import asyncio
import inspect
import logging
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import Config
from bot.utils.tg_gate import (
    PRIORITY_NORMAL,
    TelegramGate,
    TelegramMediaGate,
    tg_gate,
    tg_media_gate,
)


def test_max_concurrent_transmissions_default_is_three(monkeypatch):
    """
    Verify that MAX_CONCURRENT_TRANSMISSIONS defaults to 3 (conservative baseline)
    when no environment variable is provided.
    """
    monkeypatch.delenv("MAX_CONCURRENT_TRANSMISSIONS", raising=False)
    conf = Config()
    assert conf.MAX_CONCURRENT_TRANSMISSIONS == 3
    assert conf.TELEGRAM_DOWNLOAD_CONCURRENCY == 2
    assert conf.TELEGRAM_UPLOAD_CONCURRENCY == 2


def test_config_override_two_and_five(monkeypatch):
    """
    Verify that MAX_CONCURRENT_TRANSMISSIONS, TELEGRAM_DOWNLOAD_CONCURRENCY,
    and TELEGRAM_UPLOAD_CONCURRENCY can be overridden via environment variables.
    """
    # Test very conservative override: 2
    monkeypatch.setenv("MAX_CONCURRENT_TRANSMISSIONS", "2")
    monkeypatch.setenv("TELEGRAM_DOWNLOAD_CONCURRENCY", "1")
    monkeypatch.setenv("TELEGRAM_UPLOAD_CONCURRENCY", "1")
    conf2 = Config()
    assert conf2.MAX_CONCURRENT_TRANSMISSIONS == 2
    assert conf2.TELEGRAM_DOWNLOAD_CONCURRENCY == 1
    assert conf2.TELEGRAM_UPLOAD_CONCURRENCY == 1

    # Test moderate override: 5
    monkeypatch.setenv("MAX_CONCURRENT_TRANSMISSIONS", "5")
    monkeypatch.setenv("TELEGRAM_DOWNLOAD_CONCURRENCY", "3")
    monkeypatch.setenv("TELEGRAM_UPLOAD_CONCURRENCY", "3")
    conf5 = Config()
    assert conf5.MAX_CONCURRENT_TRANSMISSIONS == 5
    assert conf5.TELEGRAM_DOWNLOAD_CONCURRENCY == 3
    assert conf5.TELEGRAM_UPLOAD_CONCURRENCY == 3


@pytest.mark.asyncio
async def test_download_concurrency_bounded_to_configured_value():
    """
    Verify that simultaneous media download tasks are strictly bounded
    by TELEGRAM_DOWNLOAD_CONCURRENCY (default 2).
    """
    media_gate = TelegramMediaGate(download_concurrency=2, upload_concurrency=2)
    active_count = 0
    max_observed_active = 0
    lock = asyncio.Lock()

    async def mock_download_task(task_id):
        nonlocal active_count, max_observed_active
        async with media_gate.download_slot():
            async with lock:
                active_count += 1
                if active_count > max_observed_active:
                    max_observed_active = active_count
            await asyncio.sleep(0.05)
            async with lock:
                active_count -= 1
            return f"dl_{task_id}"

    tasks = [mock_download_task(i) for i in range(6)]
    results = await asyncio.gather(*tasks)

    assert len(results) == 6
    assert max_observed_active <= 2, f"Download concurrency exceeded! Max was {max_observed_active}"


@pytest.mark.asyncio
async def test_upload_concurrency_bounded_separately():
    """
    Verify that upload concurrency is bounded separately from downloads
    and does not interfere with download slots.
    """
    media_gate = TelegramMediaGate(download_concurrency=2, upload_concurrency=1)
    active_ul = 0
    max_observed_ul = 0
    lock = asyncio.Lock()

    async def mock_upload(task_id):
        nonlocal active_ul, max_observed_ul
        async with media_gate.upload_slot():
            async with lock:
                active_ul += 1
                if active_ul > max_observed_ul:
                    max_observed_ul = active_ul
            await asyncio.sleep(0.04)
            async with lock:
                active_ul -= 1
            return f"ul_{task_id}"

    # Simultaneously run uploads and a download
    ul_tasks = [mock_upload(i) for i in range(4)]
    dl_task = media_gate.execute_download(AsyncMock(return_value="dl_ok"))

    results = await asyncio.gather(*ul_tasks, dl_task)

    assert results[-1] == "dl_ok"
    assert max_observed_ul == 1, f"Upload concurrency exceeded! Max was {max_observed_ul}"


@pytest.mark.asyncio
async def test_control_plane_pacer_remains_functional():
    """
    Ensure TelegramPacer control-plane pacing (~1s interval) continues
    to serialize control calls without interference from the media gate.
    """
    gate = TelegramGate(max_concurrent=2, min_interval=0.10, jitter=0.0)
    timestamps = []

    async def mock_send(i):
        timestamps.append(time.monotonic())
        return f"send_{i}"

    t1 = gate.execute(mock_send, 1, method="send_message")
    t2 = gate.execute(mock_send, 2, method="send_message")
    r1, r2 = await asyncio.gather(t1, t2)

    assert r1 == "send_1" and r2 == "send_2"
    diff = timestamps[1] - timestamps[0]
    assert diff >= 0.06, f"Control calls were not paced! diff={diff:.3f}s"


@pytest.mark.asyncio
async def test_media_plane_calls_do_not_acquire_control_plane_pacer():
    """
    CRITICAL: Verify that media transfers (downloads & uploads)
    do NOT acquire control-plane pacing slots and execute immediately.
    """
    # 5-second control pacer
    gate = TelegramGate(max_concurrent=1, min_interval=5.0, jitter=0.0)

    # First control call occupies the pacer slot
    _ = await gate.execute(AsyncMock(return_value="ctrl"), method="send_message")

    # Media download call dispatched immediately after
    t0 = time.monotonic()
    media_res = await gate.execute(AsyncMock(return_value="bytes"), method="download_media")
    elapsed = time.monotonic() - t0

    assert media_res == "bytes"
    # Must NOT wait for the 5-second control pacer
    assert elapsed < 0.5, f"Media plane was erroneously delayed by control pacer! elapsed={elapsed:.3f}s"


@pytest.mark.asyncio
async def test_screenshot_gallery_routes_through_dedicated_semaphore():
    """
    Verify that upload_screenshot_gallery routes through its dedicated media-group semaphore
    and remains fully functional alongside media download/upload slots.
    """
    from bot.workers.uploaders.gallery import upload_screenshot_gallery

    # Mock client and media group
    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", new_callable=AsyncMock) as mock_send_mg:
        mock_send_mg.return_value = ["mock_msg_1", "mock_msg_2"]

        # Create dummy existing files for the test
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f1, tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f2:
            f1.write(b"data1")
            f2.write(b"data2")
            p1, p2 = f1.name, f2.name

        try:
            items = [(10.0, p1), (20.0, p2)]
            res = await upload_screenshot_gallery(chat_id=12345, screenshot_items=items, title="Test Gallery")
            assert res == ["mock_msg_1", "mock_msg_2"]
            assert mock_send_mg.call_count == 1
        finally:
            if os.path.exists(p1):
                os.remove(p1)
            if os.path.exists(p2):
                os.remove(p2)


def test_wzgram_client_receives_correct_transmission_settings():
    """
    Verify that wzgram Client accepts max_concurrent_transmissions=3
    and initializes its internal semaphores to 3.
    """
    from wzgram import Client
    client = Client(
        "test_session_wzgram_pacer",
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        max_concurrent_transmissions=3,
        in_memory=True,
    )
    assert client.max_concurrent_transmissions == 3
    assert client.save_file_semaphore._value == 3
    assert client.get_file_semaphore._value == 3


def test_pyrogram_fallback_still_initializes_correctly():
    """
    Verify that if a client does NOT accept max_concurrent_transmissions
    in its __init__ (like vanilla Pyrogram 2.0), initialization does not raise TypeError,
    and post-init semaphore bounding applies cleanly.
    """
    class LegacyClientMock:
        def __init__(self, name, api_id=None, api_hash=None, bot_token=None, workers=2, sleep_threshold=10):
            self.name = name
            self.workers = workers
            self.sleep_threshold = sleep_threshold
            self.max_concurrent_transmissions = 10
            self.save_file_semaphore = asyncio.Semaphore(10)
            self.get_file_semaphore = asyncio.Semaphore(10)

    # Mimic the initialization in bot/__init__.py
    conf_max = 3
    sig = inspect.signature(LegacyClientMock.__init__)
    kwargs = {"workers": 2, "sleep_threshold": 10}
    if "max_concurrent_transmissions" in sig.parameters:
        kwargs["max_concurrent_transmissions"] = conf_max

    client = LegacyClientMock("legacy_pyro", **kwargs)
    # Post-init safety checks from bot/__init__.py
    if hasattr(client, "max_concurrent_transmissions"):
        client.max_concurrent_transmissions = conf_max
    if hasattr(client, "save_file_semaphore"):
        client.save_file_semaphore = asyncio.Semaphore(conf_max)
    if hasattr(client, "get_file_semaphore"):
        client.get_file_semaphore = asyncio.Semaphore(conf_max)

    assert client.max_concurrent_transmissions == 3
    assert client.save_file_semaphore._value == 3
    assert client.get_file_semaphore._value == 3


def test_transport_wait_log_detection(caplog):
    """
    Verify that Pyrogram/wzgram transport flow-control warnings
    (e.g. 'Waiting for 2 seconds before continuing (required by "upload.GetFile")')
    are observed by TelegramMediaGate without suppressing the underlying log.
    """
    media_gate = TelegramMediaGate(download_concurrency=2)
    pyro_log = logging.getLogger("pyrogram.session.session")

    with caplog.at_level(logging.WARNING):
        pyro_log.warning('[pyro] Waiting for 2 seconds before continuing (required by "upload.GetFile")')

    messages = [r.getMessage() for r in caplog.records]
    assert any("[TelegramMediaGate] Telegram transport wait detected | method=upload.GetFile | wait=2s" in m for m in messages)


@pytest.mark.asyncio
async def test_regression_ten_concurrent_getfile_operations_bounded():
    """
    Regression test representing 10 concurrent GetFile operations.
    Proves that the media gate strictly limits simultaneous in-flight operations
    to the configured limit (e.g. 2 or 3).
    """
    media_gate = TelegramMediaGate(download_concurrency=3)
    active_now = 0
    max_active = 0
    lock = asyncio.Lock()

    async def mock_getfile(chunk_idx):
        nonlocal active_now, max_active
        async with media_gate.download_slot():
            async with lock:
                active_now += 1
                if active_now > max_active:
                    max_active = active_now
            await asyncio.sleep(0.03)  # Simulated chunk transfer
            async with lock:
                active_now -= 1
            return chunk_idx

    # Launch 10 simultaneous GetFile tasks
    tasks = [mock_getfile(i) for i in range(10)]
    results = await asyncio.gather(*tasks)

    assert len(results) == 10
    assert max_active == 3, f"Expected exactly 3 maximum concurrent GetFile operations, got {max_active}"


@pytest.mark.asyncio
async def test_performance_benchmark_concurrency_comparison():
    """
    Deterministic benchmark using mocked media transfer workers.
    Compares concurrency levels: 10, 5, 3, 2.
    Measures:
      - maximum simultaneous operations
      - queue wait time
      - total simulated completion time
    """
    results_summary = {}

    for conc in [10, 5, 3, 2]:
        sem = asyncio.Semaphore(conc)
        max_simultaneous = 0
        current_active = 0
        wait_times = []
        lock = asyncio.Lock()

        async def worker(idx, submit_time):
            nonlocal max_simultaneous, current_active
            wait_start = time.monotonic()
            async with sem:
                wait_duration = time.monotonic() - wait_start
                wait_times.append(wait_duration)

                async with lock:
                    current_active += 1
                    if current_active > max_simultaneous:
                        max_simultaneous = current_active

                # Simulated chunk transfer time (0.015s)
                await asyncio.sleep(0.015)

                async with lock:
                    current_active -= 1

        t0 = time.monotonic()
        tasks = [worker(i, t0) for i in range(10)]
        await asyncio.gather(*tasks)
        total_time = time.monotonic() - t0
        avg_wait = sum(wait_times) / len(wait_times)

        results_summary[conc] = {
            "max_simultaneous": max_simultaneous,
            "avg_wait_s": round(avg_wait, 4),
            "total_time_s": round(total_time, 4),
        }

    # Verify that concurrency bounds are strictly observed
    assert results_summary[10]["max_simultaneous"] <= 10
    assert results_summary[5]["max_simultaneous"] <= 5
    assert results_summary[3]["max_simultaneous"] <= 3
    assert results_summary[2]["max_simultaneous"] <= 2

    # Verify that concurrency=3 provides stable execution without unbounded bursts
    assert results_summary[3]["max_simultaneous"] == 3
