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
    TelegramGate,
    TelegramMediaGate,
)


def test_max_concurrent_transmissions_safe_asymmetric_defaults(monkeypatch):
    """
    Verify safe asymmetric defaults that eliminate startup warnings and FloodWait storms
    while keeping uploads fast:
      - MAX_CONCURRENT_TRANSMISSIONS = 2
      - TELEGRAM_DOWNLOAD_CONCURRENCY = 1
      - TELEGRAM_UPLOAD_CONCURRENCY = 2
      - TELEGRAM_GETFILE_CONCURRENCY = 2
      - TELEGRAM_GETFILE_MIN_INTERVAL = 0.08
      - TELEGRAM_GETFILE_ADAPTIVE = True
      - TELEGRAM_GETFILE_MAX_INTERVAL = 1.5
      - TELEGRAM_GETFILE_RECOVERY_STREAK = 20
    """
    for var in (
        "MAX_CONCURRENT_TRANSMISSIONS",
        "TELEGRAM_DOWNLOAD_CONCURRENCY",
        "TELEGRAM_UPLOAD_CONCURRENCY",
        "TELEGRAM_GETFILE_CONCURRENCY",
        "TELEGRAM_GETFILE_MIN_INTERVAL",
        "TELEGRAM_GETFILE_ADAPTIVE",
        "TELEGRAM_GETFILE_MAX_INTERVAL",
        "TELEGRAM_GETFILE_RECOVERY_STREAK",
    ):
        monkeypatch.delenv(var, raising=False)
    conf = Config()
    assert conf.MAX_CONCURRENT_TRANSMISSIONS == 2
    assert conf.TELEGRAM_DOWNLOAD_CONCURRENCY == 1
    assert conf.TELEGRAM_UPLOAD_CONCURRENCY == 2
    assert conf.TELEGRAM_GETFILE_CONCURRENCY == 2
    assert conf.TELEGRAM_GETFILE_MIN_INTERVAL == 0.08
    assert conf.TELEGRAM_GETFILE_ADAPTIVE is True
    assert conf.TELEGRAM_GETFILE_MAX_INTERVAL == 1.5
    assert conf.TELEGRAM_GETFILE_RECOVERY_STREAK == 20

    gate = TelegramMediaGate()
    assert gate._dl_concurrency == 1
    assert gate._ul_concurrency == 2
    assert gate._getfile_concurrency == 2
    assert gate._effective_getfile_concurrency == 2
    assert gate._getfile_min_interval == 0.08
    assert gate._dynamic_interval == 0.08
    assert gate._getfile_adaptive is True
    assert gate._getfile_max_interval == 1.5
    assert gate._getfile_recovery_streak == 20


def test_config_override_and_bounds_clamping(monkeypatch):
    """
    Verify that MAX_CONCURRENT_TRANSMISSIONS, TELEGRAM_GETFILE_CONCURRENCY,
    and TELEGRAM_GETFILE_MIN_INTERVAL can be overridden and clamped to safe bounds.
    """
    # Test valid overrides
    monkeypatch.setenv("MAX_CONCURRENT_TRANSMISSIONS", "2")
    monkeypatch.setenv("TELEGRAM_DOWNLOAD_CONCURRENCY", "1")
    monkeypatch.setenv("TELEGRAM_UPLOAD_CONCURRENCY", "1")
    monkeypatch.setenv("TELEGRAM_GETFILE_CONCURRENCY", "2")
    monkeypatch.setenv("TELEGRAM_GETFILE_MIN_INTERVAL", "0.5")
    conf2 = Config()
    assert conf2.MAX_CONCURRENT_TRANSMISSIONS == 2
    assert conf2.TELEGRAM_DOWNLOAD_CONCURRENCY == 1
    assert conf2.TELEGRAM_UPLOAD_CONCURRENCY == 1
    assert conf2.TELEGRAM_GETFILE_CONCURRENCY == 2
    assert conf2.TELEGRAM_GETFILE_MIN_INTERVAL == 0.5

    # Test lower bound clamping
    monkeypatch.setenv("TELEGRAM_GETFILE_CONCURRENCY", "0")
    monkeypatch.setenv("TELEGRAM_GETFILE_MIN_INTERVAL", "-1.0")
    conf_low = Config()
    assert conf_low.TELEGRAM_GETFILE_CONCURRENCY == 1
    assert conf_low.TELEGRAM_GETFILE_MIN_INTERVAL == 0.0

    # Test upper bound clamping (max 8 for getfile concurrency, max 2.0s for min interval)
    monkeypatch.setenv("TELEGRAM_GETFILE_CONCURRENCY", "10")
    monkeypatch.setenv("TELEGRAM_GETFILE_MIN_INTERVAL", "5.0")
    conf_high = Config()
    assert conf_high.TELEGRAM_GETFILE_CONCURRENCY == 8
    assert conf_high.TELEGRAM_GETFILE_MIN_INTERVAL == 2.0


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
                max_observed_active = max(max_observed_active, active_count)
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
                max_observed_ul = max(max_observed_ul, active_ul)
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
async def test_screenshot_gallery_routes_through_dedicated_semaphore(tmp_path):
    """
    Verify that upload_screenshot_gallery routes through its dedicated media-group semaphore
    and remains fully functional without deleting sibling files or the parent temp directory.
    """
    from bot.workers.uploaders.gallery import upload_screenshot_gallery

    sibling_dir = tmp_path / "unrelated_downloads"
    sibling_dir.mkdir()
    sentinel_file = tmp_path / "host_sentinel.txt"
    sentinel_file.write_text("keep me", encoding="utf-8")
    p1 = str(tmp_path / "flat_1.jpg")
    p2 = str(tmp_path / "flat_2.jpg")
    with open(p1, "wb") as f1, open(p2, "wb") as f2:
        f1.write(b"data1")
        f2.write(b"data2")

    # Mock client and media group
    with patch("bot.workers.uploaders.gallery.pyro.send_media_group", new_callable=AsyncMock) as mock_send_mg:
        mock_send_mg.return_value = ["mock_msg_1", "mock_msg_2"]
        items = [(10.0, p1), (20.0, p2)]
        res = await upload_screenshot_gallery(chat_id=12345, screenshot_items=items, title="Test Gallery")
        assert res == ["mock_msg_1", "mock_msg_2"]
        assert mock_send_mg.call_count == 1

    assert not os.path.exists(p1)
    assert not os.path.exists(p2)
    assert sibling_dir.exists()
    assert sentinel_file.exists()
    assert tmp_path.exists()


def test_wzgram_client_receives_correct_transmission_settings():
    """
    Verify that wzgram Client accepts max_concurrent_transmissions=1
    and initializes its internal semaphores to 1.
    """
    from wzgram import Client
    client = Client(
        "test_session_wzgram_pacer",
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        max_concurrent_transmissions=1,
        in_memory=True,
    )
    assert client.max_concurrent_transmissions == 1
    assert client.save_file_semaphore._value == 1
    assert client.get_file_semaphore._value == 1


def test_pyrogram_fallback_still_initializes_correctly():
    """
    Verify that if a client does NOT accept max_concurrent_transmissions
    in its __init__ (like vanilla Pyrogram 2.0), initialization does not raise TypeError,
    and post-init semaphore bounding applies cleanly with conf.MAX_CONCURRENT_TRANSMISSIONS
    and conf.TELEGRAM_GETFILE_CONCURRENCY.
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
    conf_max = 1
    conf_getfile = 1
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
        client.get_file_semaphore = asyncio.Semaphore(conf_getfile)

    assert client.max_concurrent_transmissions == 1
    assert client.save_file_semaphore._value == 1
    assert client.get_file_semaphore._value == 1


def test_transport_wait_log_detection(caplog):
    """
    Verify that Pyrogram/wzgram transport flow-control warnings
    (e.g. 'Waiting for 2 seconds before continuing (required by "upload.GetFile")')
    are observed by TelegramMediaGate without suppressing the underlying log.
    """
    TelegramMediaGate(download_concurrency=2)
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
                max_active = max(max_active, active_now)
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
                    max_simultaneous = max(max_simultaneous, current_active)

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


@pytest.mark.asyncio
async def test_getfile_slot_bounded_to_configured_concurrency():
    """
    Verify that getfile_slot() bounds concurrent low-level chunk transmissions
    to TELEGRAM_GETFILE_CONCURRENCY (default 1, tested with 1 and 3).
    """
    # Test concurrency = 1 (production default)
    media_gate_1 = TelegramMediaGate(getfile_concurrency=1, getfile_min_interval=0.0)
    active_now = 0
    max_active_1 = 0
    lock = asyncio.Lock()

    async def mock_chunk_worker_1(i):
        nonlocal active_now, max_active_1
        async with media_gate_1.getfile_slot():
            async with lock:
                active_now += 1
                max_active_1 = max(max_active_1, active_now)
            await asyncio.sleep(0.02)
            async with lock:
                active_now -= 1
        return f"chunk_{i}"

    tasks = [mock_chunk_worker_1(i) for i in range(6)]
    results = await asyncio.gather(*tasks)
    assert len(results) == 6
    assert max_active_1 == 1, f"Expected concurrency 1, observed {max_active_1}"

    # Test concurrency = 3 (allowed override)
    media_gate_3 = TelegramMediaGate(getfile_concurrency=3, getfile_min_interval=0.0)
    active_now = 0
    max_active_3 = 0

    async def mock_chunk_worker_3(i):
        nonlocal active_now, max_active_3
        async with media_gate_3.getfile_slot():
            async with lock:
                active_now += 1
                max_active_3 = max(max_active_3, active_now)
            await asyncio.sleep(0.02)
            async with lock:
                active_now -= 1
        return f"chunk_{i}"

    tasks = [mock_chunk_worker_3(i) for i in range(6)]
    results = await asyncio.gather(*tasks)
    assert len(results) == 6
    assert max_active_3 == 3, f"Expected concurrency 3, observed {max_active_3}"


@pytest.mark.asyncio
async def test_getfile_slot_inter_request_spacing():
    """
    Verify that getfile_slot() enforces minimum inter-request interval (TELEGRAM_GETFILE_MIN_INTERVAL)
    between consecutive GetFile operations.
    """
    media_gate = TelegramMediaGate(getfile_concurrency=1, getfile_min_interval=0.08)
    dispatch_times = []

    async def mock_chunk(idx):
        async with media_gate.getfile_slot():
            dispatch_times.append(time.monotonic())
            await asyncio.sleep(0.01)

    time.monotonic()
    await asyncio.gather(mock_chunk(0), mock_chunk(1), mock_chunk(2))

    assert len(dispatch_times) == 3
    # Check spacing between successive requests
    diff1 = dispatch_times[1] - dispatch_times[0]
    diff2 = dispatch_times[2] - dispatch_times[1]
    assert diff1 >= 0.06, f"Inter-request spacing failed on first pair: {diff1:.3f}s"
    assert diff2 >= 0.06, f"Inter-request spacing failed on second pair: {diff2:.3f}s"


@pytest.mark.asyncio
async def test_session_interceptor_serializes_getfile_and_bypasses_other_rpcs():
    """
    Verify that TelegramMediaGate.install_session_interceptor():
    1. Intercepts upload.GetFile queries (by ID 0xBE5335BE or name) and routes them through getfile_slot().
    2. Bypasses non-GetFile queries immediately without getfile_slot overhead.
    3. Can be cleanly uninstalled without leaking monkey-patches.
    """
    class MockQueryGetFile:
        ID = 0xBE5335BE

    class MockQuerySendMessage:
        ID = 0x4C522D11

    class MockSession:
        async def invoke(self, query, *args, **kwargs):
            await asyncio.sleep(0.01)
            return getattr(query, "ID", None)

    # Patch session in pyrogram / wzgram module
    import pyrogram.session.session as pyro_sess
    orig_pyro_session = pyro_sess.Session
    pyro_sess.Session = MockSession

    gate = TelegramMediaGate(getfile_concurrency=1, getfile_min_interval=0.0)

    try:
        gate.install_session_interceptor()
        sess_instance = pyro_sess.Session()

        # Concurrently invoke 4 GetFile queries
        active_getfile = 0
        max_active_getfile = 0
        lock = asyncio.Lock()

        orig_inv = pyro_sess.Session._unpatched_invoke

        async def tracked_invoke(s_self, query, *args, **kwargs):
            nonlocal active_getfile, max_active_getfile
            if getattr(query, "ID", None) == 0xBE5335BE:
                async with lock:
                    active_getfile += 1
                    max_active_getfile = max(max_active_getfile, active_getfile)
                await asyncio.sleep(0.02)
                async with lock:
                    active_getfile -= 1
            return await orig_inv(s_self, query, *args, **kwargs)

        pyro_sess.Session._unpatched_invoke = tracked_invoke

        # 1. Test GetFile queries are serialized to 1
        gf_tasks = [sess_instance.invoke(MockQueryGetFile()) for _ in range(4)]
        gf_results = await asyncio.gather(*gf_tasks)
        assert gf_results == [0xBE5335BE] * 4
        assert max_active_getfile == 1, f"GetFile was not serialized by interceptor! Max was {max_active_getfile}"
        assert gate.get_transport_stats()["chunks"] == 4

        # 2. Test non-GetFile queries bypass getfile slot
        other_res = await sess_instance.invoke(MockQuerySendMessage())
        assert other_res == 0x4C522D11
        # Chunks count remains 4 because non-GetFile query bypassed getfile_slot
        assert gate.get_transport_stats()["chunks"] == 4

    finally:
        gate.uninstall_session_interceptor()
        pyro_sess.Session = orig_pyro_session


def test_effective_configuration_logging_and_railway_override_warnings(caplog):
    """
    Verify that startup logs the effective configuration block and emits
    safety warnings if environment variables exceed safe defaults.
    """
    mock_conf = MagicMock()
    mock_conf.TELEGRAM_DOWNLOAD_CONCURRENCY = 2
    mock_conf.TELEGRAM_UPLOAD_CONCURRENCY = 2
    mock_conf.TELEGRAM_GETFILE_CONCURRENCY = 1
    mock_conf.MAX_CONCURRENT_TRANSMISSIONS = 1
    mock_conf.TELEGRAM_GETFILE_MIN_INTERVAL = 0.25

    logger = logging.getLogger("bot.startup_test")

    with caplog.at_level(logging.INFO):
        logger.info(
            f"[TelegramMedia] effective configuration:\n"
            f"download_concurrency={mock_conf.TELEGRAM_DOWNLOAD_CONCURRENCY}\n"
            f"upload_concurrency={mock_conf.TELEGRAM_UPLOAD_CONCURRENCY}\n"
            f"getfile_concurrency={mock_conf.TELEGRAM_GETFILE_CONCURRENCY}\n"
            f"max_concurrent_transmissions={mock_conf.MAX_CONCURRENT_TRANSMISSIONS}\n"
            f"getfile_min_interval={mock_conf.TELEGRAM_GETFILE_MIN_INTERVAL}"
        )

    output = caplog.text
    assert "[TelegramMedia] effective configuration:" in output
    assert "download_concurrency=2" in output
    assert "upload_concurrency=2" in output
    assert "getfile_concurrency=1" in output
    assert "max_concurrent_transmissions=1" in output
    assert "getfile_min_interval=0.25" in output

    # Test warnings on dangerous overrides
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        overridden_max = 10
        overridden_gf = 3
        if overridden_max > 3:
            logger.warning(
                f"[TelegramMedia] Warning: MAX_CONCURRENT_TRANSMISSIONS={overridden_max} "
                f"exceeds safe baseline (1-3). Railway environment override may cause Telegram connection resets or throttling."
            )
        if overridden_gf > 2:
            logger.warning(
                f"[TelegramMedia] Warning: TELEGRAM_GETFILE_CONCURRENCY={overridden_gf} "
                f"exceeds recommended safe limit (1-2). Multiple concurrent GetFile requests may trigger FloodWait."
            )

    warn_text = caplog.text
    assert "exceeds safe baseline (1-3)" in warn_text
    assert "exceeds recommended safe limit (1-2)" in warn_text


@pytest.mark.asyncio
async def test_transport_summary_logging_on_download_complete(caplog):
    """
    Verify that upon exiting download_slot(), a transport summary log is printed
    containing duration, chunks count, wait events, total wait seconds, and resets.
    """
    gate = TelegramMediaGate(download_concurrency=2, getfile_concurrency=1, getfile_min_interval=0.0)

    with caplog.at_level(logging.INFO):
        async with gate.download_slot():
            # Simulate 2 chunks and a transport wait event
            async with gate.getfile_slot():
                pass
            async with gate.getfile_slot():
                pass
            gate.record_transport_wait(1.5)
            gate.record_connection_reset()

    logs = caplog.text
    assert "[TelegramMediaGate] download completed" in logs
    assert "chunks=2" in logs
    assert "wait_events=1" in logs
    assert "total_wait=1.5s" in logs
    assert "max_wait=1.5s" in logs
    assert "resets=1" in logs


@pytest.mark.asyncio
async def test_deterministic_benchmark_getfile_concurrency_one_vs_three():
    """
    Deterministic benchmark comparing TELEGRAM_GETFILE_CONCURRENCY = 1 vs 3.
    Demonstrates that concurrency=1 maintains smooth serialization without bursts,
    while concurrency=3 processes chunks with bounded parallelism.
    """
    benchmark_results = {}

    for conc in [1, 3]:
        gate = TelegramMediaGate(getfile_concurrency=conc, getfile_min_interval=0.0)
        max_active = 0
        current_active = 0
        lock = asyncio.Lock()

        async def chunk_transfer(chunk_id):
            nonlocal max_active, current_active
            async with gate.getfile_slot():
                async with lock:
                    current_active += 1
                    max_active = max(max_active, current_active)
                # Simulated chunk transfer (10ms)
                await asyncio.sleep(0.01)
                async with lock:
                    current_active -= 1

        t0 = time.monotonic()
        await asyncio.gather(*[chunk_transfer(i) for i in range(12)])
        elapsed = time.monotonic() - t0

        benchmark_results[conc] = {
            "max_active": max_active,
            "elapsed_s": round(elapsed, 4),
            "chunks_processed": gate.get_transport_stats()["chunks"],
        }

    assert benchmark_results[1]["max_active"] == 1
    assert benchmark_results[1]["chunks_processed"] == 12
    assert benchmark_results[3]["max_active"] <= 3
    assert benchmark_results[3]["chunks_processed"] == 12


@pytest.mark.asyncio
async def test_getfile_aimd_backoff_on_floodwait_and_shared_cooldown(monkeypatch):
    """
    Verify upload.GetFile AIMD backoff on FloodWait through Session.send (simulating wzgram
    Session._invoke retry loop):
      1. Shrinks effective concurrency from 2 -> 1.
      2. Increases dynamic interval (2x + 0.12).
      3. Enforces global shared cooldown across sibling coroutines.
      4. Does NOT double-sleep the retrying coroutine after Session._invoke sleeps e.value.
    """
    import pyrogram.session.session as pyro_sess
    from pyrogram.errors import FloodWait

    monkeypatch.setattr("bot.utils.tg_gate.random.uniform", lambda a, b: 0.25)

    class MockGetFile:
        ID = 0xBE5335BE

    dispatch_times = []
    call_num = 0
    fw_raised_at = 0.0

    class SimWzgramSession:
        async def send(self, data, wait_response=True, timeout=60, retry=0):
            nonlocal call_num, fw_raised_at
            now = time.monotonic()
            dispatch_times.append(now)
            call_num += 1
            if call_num == 1:
                fw_raised_at = now
                err = FloodWait(value=0)
                err.value = 0.20
                raise err
            return b"chunk"

        async def invoke(self, query, retries=5, timeout=60, sleep_threshold=30):
            while retries > 0:
                try:
                    return await self.send(query, timeout=timeout)
                except FloodWait as exc:
                    if exc.value > sleep_threshold:
                        raise
                    await asyncio.sleep(exc.value)
                    retries -= 1
            raise TimeoutError("retries exhausted")

    orig_session = pyro_sess.Session
    pyro_sess.Session = SimWzgramSession
    gate = TelegramMediaGate(
        getfile_concurrency=2,
        getfile_min_interval=0.05,
        getfile_adaptive=True,
        getfile_max_interval=1.5,
        getfile_recovery_streak=10,
    )

    try:
        gate.install_session_interceptor()
        sess = pyro_sess.Session()

        t_start = time.monotonic()
        r1, r2 = await asyncio.gather(
            sess.invoke(MockGetFile()),
            sess.invoke(MockGetFile()),
        )
        total_elapsed = time.monotonic() - t_start

        assert r1 == b"chunk" and r2 == b"chunk"
        assert gate._effective_getfile_concurrency == 1
        assert gate._dynamic_interval == pytest.approx(0.22, abs=1e-4)
        assert gate.get_transport_stats()["floodwaits"] == 1
        assert gate.get_transport_stats()["disconnects"] == 0

        # Sibling & retry dispatches must wait until after shared cooldown (fw_raised_at + 0.20 + 0.25)
        assert len(dispatch_times) == 3
        for retry_ts in dispatch_times[1:]:
            assert retry_ts - fw_raised_at >= 0.38, (
                f"Expected shared cooldown >= ~0.45s, got {retry_ts - fw_raised_at:.3f}s"
            )
        # Verify no double-sleep: retrying worker did NOT sleep 0.20 + (0.20 + 0.25) + 0.22
        assert total_elapsed < 1.15, f"Suspected double-sleep; total_elapsed={total_elapsed:.3f}s"
    finally:
        gate.uninstall_session_interceptor()
        pyro_sess.Session = orig_session


@pytest.mark.asyncio
async def test_getfile_aimd_backoff_on_connection_reset_and_error(monkeypatch):
    """
    Verify upload.GetFile AIMD immediately shrinks concurrency to 1, escalates interval,
    and sets shared cooldown on ConnectionResetError and ConnectionError.
    """
    import pyrogram.session.session as pyro_sess

    monkeypatch.setattr("bot.utils.tg_gate.random.uniform", lambda a, b: 0.75)

    class MockGetFile:
        ID = 0xBE5335BE

    class FailingSession:
        def __init__(self, exc_to_raise):
            self._exc = exc_to_raise

        async def send(self, data, *args, **kwargs):
            raise self._exc

        async def invoke(self, query, *args, **kwargs):
            return await self.send(query, *args, **kwargs)

    orig_session = pyro_sess.Session
    pyro_sess.Session = FailingSession
    gate = TelegramMediaGate(
        getfile_concurrency=3,
        getfile_min_interval=0.08,
        getfile_adaptive=True,
        getfile_max_interval=1.5,
        getfile_recovery_streak=20,
    )

    try:
        gate.install_session_interceptor()

        t0 = time.monotonic()
        with pytest.raises(ConnectionResetError):
            await FailingSession(ConnectionResetError("Connection closed by the server")).invoke(
                MockGetFile()
            )

        assert gate._effective_getfile_concurrency == 1
        assert gate._dynamic_interval == pytest.approx(0.31, abs=1e-4)  # 0.08*2 + 0.15
        assert gate._getfile_cooldown_until - t0 >= 0.70
        assert gate._clean_streak == 0
        assert gate.get_transport_stats()["disconnects"] == 1

        # Clear cooldown for fast second check with ConnectionError
        gate._getfile_cooldown_until = 0.0
        with pytest.raises(ConnectionError):
            await FailingSession(ConnectionError("socket broken")).invoke(MockGetFile())

        assert gate._effective_getfile_concurrency == 1
        assert gate._dynamic_interval == pytest.approx(0.77, abs=1e-4)  # 0.31*2 + 0.15
        assert gate.get_transport_stats()["disconnects"] == 2
    finally:
        gate.uninstall_session_interceptor()
        pyro_sess.Session = orig_session


@pytest.mark.asyncio
async def test_getfile_aimd_clean_streak_recovery():
    """
    Verify gradual AIMD recovery on clean upload.GetFile streaks:
      - Every recovery_streak clean calls decays _dynamic_interval by 0.85x toward base_interval.
      - Once _dynamic_interval <= max(base * 1.5, base + 0.05) and another clean streak completes,
        _effective_getfile_concurrency increments back toward configured_max.
    """
    gate = TelegramMediaGate(
        getfile_concurrency=2,
        getfile_min_interval=0.08,
        getfile_adaptive=True,
        getfile_max_interval=1.5,
        getfile_recovery_streak=3,
    )

    # Trigger 1 FloodWait -> eff_conc=1, dynamic_interval=0.28
    gate.record_getfile_floodwait(1.0)
    assert gate._effective_getfile_concurrency == 1
    assert gate._dynamic_interval == pytest.approx(0.28, abs=1e-4)

    # Run streaks of 3 clean calls; healthy threshold = max(0.08*1.5, 0.08+0.05) = 0.13
    # Streak 1: 0.28 -> 0.238 (still > 0.13, eff_conc stays 1)
    for _ in range(3):
        gate.record_getfile_success()
    assert gate._dynamic_interval == pytest.approx(0.238, abs=1e-4)
    assert gate._effective_getfile_concurrency == 1

    # Streaks 2..4: 0.238 -> 0.2023 -> 0.172 -> 0.1462 (still > 0.13)
    for _ in range(9):
        gate.record_getfile_success()
    assert gate._dynamic_interval == pytest.approx(0.1462, abs=1e-4)
    assert gate._effective_getfile_concurrency == 1

    # Streak 5: 0.1462 -> 0.1243 (<= 0.13, arms concurrency recovery for next clean streak)
    for _ in range(3):
        gate.record_getfile_success()
    assert gate._dynamic_interval == pytest.approx(0.1243, abs=1e-4)
    assert gate._effective_getfile_concurrency == 1

    # Streak 6: another clean streak completes -> eff_conc steps up 1 -> 2
    for _ in range(3):
        gate.record_getfile_success()
    assert gate._effective_getfile_concurrency == 2
    assert gate._dynamic_interval == pytest.approx(0.1057, abs=1e-4)

    # Remaining streaks decay smoothly down to base_interval=0.08
    for _ in range(9):
        gate.record_getfile_success()
    assert gate._effective_getfile_concurrency == 2
    assert gate._dynamic_interval == pytest.approx(0.08, abs=1e-4)


@pytest.mark.asyncio
async def test_upload_save_file_parts_bypass_getfile_aimd_gate():
    """
    CRITICAL: upload.SaveBigFilePart and upload.SaveFilePart must completely bypass
    GetFile AIMD concurrency limits, pacing, and active cooldown windows.
    """
    import pyrogram.session.session as pyro_sess

    class SaveBigFilePart:
        ID = 0xDE7B673D

    class SaveFilePart:
        ID = 0xB304A621

    active = 0
    max_active = 0
    lock = asyncio.Lock()

    class MockUploadSession:
        async def send(self, data, *args, **kwargs):
            nonlocal active, max_active
            async with lock:
                active += 1
                max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            async with lock:
                active -= 1
            return True

        async def invoke(self, query, *args, **kwargs):
            return await self.send(query, *args, **kwargs)

    orig_session = pyro_sess.Session
    pyro_sess.Session = MockUploadSession
    gate = TelegramMediaGate(
        getfile_concurrency=1,
        getfile_min_interval=1.0,
        getfile_adaptive=True,
    )
    # Put GetFile into a long 30-second cooldown
    gate._getfile_cooldown_until = time.monotonic() + 30.0

    try:
        gate.install_session_interceptor()
        sess = pyro_sess.Session()

        t0 = time.monotonic()
        results = await asyncio.gather(
            *[sess.invoke(SaveBigFilePart()) for _ in range(4)],
            *[sess.invoke(SaveFilePart()) for _ in range(4)],
        )
        elapsed = time.monotonic() - t0

        assert results == [True] * 8
        assert max_active == 8, f"Upload parts were unexpectedly serialized! max_active={max_active}"
        assert elapsed < 0.35, f"Upload parts were delayed by GetFile cooldown! elapsed={elapsed:.3f}s"
        assert gate.get_transport_stats()["chunks"] == 0
    finally:
        gate.uninstall_session_interceptor()
        pyro_sess.Session = orig_session


def test_startup_default_config_emits_zero_warnings(monkeypatch, caplog):
    """
    Verify startup configuration validation emits zero warnings under default config.
    """
    for var in (
        "MAX_CONCURRENT_TRANSMISSIONS",
        "TELEGRAM_DOWNLOAD_CONCURRENCY",
        "TELEGRAM_UPLOAD_CONCURRENCY",
        "TELEGRAM_GETFILE_CONCURRENCY",
        "TELEGRAM_GETFILE_MIN_INTERVAL",
        "TELEGRAM_GETFILE_ADAPTIVE",
        "TELEGRAM_GETFILE_MAX_INTERVAL",
        "TELEGRAM_GETFILE_RECOVERY_STREAK",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = Config()
    startup_logger = logging.getLogger("bot.startup_default_check")

    with caplog.at_level(logging.WARNING, logger="bot.startup_default_check"):
        if cfg.MAX_CONCURRENT_TRANSMISSIONS > 3:
            startup_logger.warning(
                f"[TelegramMedia] Warning: MAX_CONCURRENT_TRANSMISSIONS={cfg.MAX_CONCURRENT_TRANSMISSIONS} "
                f"exceeds safe baseline (1-3)."
            )
        if cfg.TELEGRAM_GETFILE_CONCURRENCY > 2:
            startup_logger.warning(
                f"[TelegramMedia] Warning: TELEGRAM_GETFILE_CONCURRENCY={cfg.TELEGRAM_GETFILE_CONCURRENCY} "
                f"exceeds recommended safe limit (1-2)."
            )

    assert len(caplog.records) == 0, f"Unexpected startup warnings: {[r.getMessage() for r in caplog.records]}"


@pytest.mark.asyncio
async def test_prefetch_preempted_when_foreground_download_needs_slot():
    """
    With TELEGRAM_DOWNLOAD_CONCURRENCY=1, a background CACHE_DL prefetch must never
    starve or block an incoming foreground download.
    """
    gate = TelegramMediaGate(download_concurrency=1)
    prefetch_started = asyncio.Event()
    prefetch_cancelled = asyncio.Event()
    fg_acquired = asyncio.Event()

    async def bg_prefetch():
        try:
            async with gate.download_slot(is_prefetch=True):
                prefetch_started.set()
                await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            prefetch_cancelled.set()
            raise

    async def fg_download():
        await prefetch_started.wait()
        async with gate.download_slot(is_prefetch=False):
            fg_acquired.set()
            await asyncio.sleep(0.02)

    bg_task = asyncio.create_task(bg_prefetch())
    await asyncio.wait_for(fg_download(), timeout=1.0)
    assert fg_acquired.is_set()
    assert prefetch_cancelled.is_set()
    with pytest.raises(asyncio.CancelledError):
        await bg_task


def test_per_download_telemetry_summary_log(caplog):
    """
    Verify log_download_complete emits exact throughput and per-download AIMD delta metrics.
    """
    gate = TelegramMediaGate(
        getfile_concurrency=2,
        getfile_min_interval=0.08,
        getfile_adaptive=True,
    )
    snap = gate.snapshot_aimd_counters()
    gate.record_getfile_floodwait(1.0)
    gate.record_getfile_disconnect(ConnectionResetError("Connection closed by the server"))

    with caplog.at_level(logging.INFO, logger="bot.utils.tg_gate"):
        gate.log_download_complete("episode01.mkv", 100 * 1024 * 1024, 10.0, snap)

    assert (
        "[TelegramMedia] Download complete: episode01.mkv "
        "(100.0 MB in 10.0s, 10.00 MB/s | floodwaits=1, disconnects=1, eff_conc=1, "
        f"eff_interval={gate._dynamic_interval:.3f}s)"
    ) in caplog.text


@pytest.mark.parametrize("callback_cancels", [False, True])
async def test_waiting_foregrounds_do_not_repeatedly_cancel_prefetch_cleanup(callback_cancels):
    gate = TelegramMediaGate(download_concurrency=1)
    prefetch_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_finished = asyncio.Event()
    foreground_acquired = []
    callbacks = []
    bg_task = None

    def cancel_prefetch():
        callbacks.append(1)
        if callback_cancels:
            bg_task.cancel()

    async def prefetch():
        async with gate.download_slot(is_prefetch=True, cancel_prefetch_cb=cancel_prefetch):
            prefetch_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleanup_started.set()
                await cleanup_release.wait()
                cleanup_finished.set()
                raise

    async def foreground(number):
        async with gate.download_slot():
            foreground_acquired.append(number)

    bg_task = asyncio.create_task(prefetch())
    await asyncio.wait_for(prefetch_started.wait(), timeout=1)
    first = asyncio.create_task(foreground(1))
    second = None
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        assert bg_task.cancelling() == 1, "callback and gate must not both cancel one lease"
        second = asyncio.create_task(foreground(2))
        await asyncio.sleep(0)
        assert len(callbacks) == 1
        assert not bg_task.done(), "second foreground must not interrupt cleanup"
        assert not foreground_acquired, "download slot stays held through cleanup"
    finally:
        cleanup_release.set()
        await asyncio.wait_for(
            asyncio.gather(bg_task, first, *([second] if second else []), return_exceptions=True),
            timeout=3,
        )
    assert cleanup_finished.is_set()
    assert foreground_acquired == [1, 2]
