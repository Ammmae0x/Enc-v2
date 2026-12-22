"""Regression tests for Batch 1 reliability fixes (P0-01 through P0-05, P0-09)."""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils.bot_utils import enc_canceller


@pytest.mark.asyncio
async def test_p0_01_thing_returns_immediately_on_failed_download(healthy_pipeline_disk):
    """P0-01: thing() must return after failed/cancelled download without entering encode."""
    from bot.workers.auto.transcode import thing

    _bot.queue.clear()
    _bot.paused.clear()
    q_id = (1111, 2222)
    mock_msg = MagicMock()
    mock_msg.empty = False
    mock_msg.media = True
    _bot.queue[q_id] = [
        "failed_dl.mkv",
        (1111, mock_msg),
        ("1080p", None, ("tg", "None"), None, (True, None)),
    ]

    mock_status = MagicMock()
    mock_status.chat = SimpleNamespace(id=1111)
    mock_status.id = 3333

    mock_dl = MagicMock()
    mock_dl.is_cancelled = False
    mock_dl.download_error = "Download failed"
    mock_dl.path = None
    mock_dl.start = AsyncMock(return_value=None)
    mock_dl.un_register = MagicMock()
    mock_dl.clean_download = AsyncMock()

    with patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.tg_gate.send_status_message", new_callable=AsyncMock, return_value=mock_status), \
         patch("bot.workers.auto.transcode.tg_gate.get_cached_user", new_callable=AsyncMock, return_value=None), \
         patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", new_callable=AsyncMock) as mock_edit, \
         patch("bot.workers.auto.transcode.downloader", return_value=mock_dl), \
         patch("bot.workers.auto.transcode.report_failed_download", new_callable=AsyncMock, return_value=None), \
         patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.parse", new_callable=AsyncMock) as mock_parse, \
         patch("bot.workers.auto.transcode.validate_input_file", new_callable=AsyncMock) as mock_val:
        await thing()

    mock_parse.assert_not_called()
    mock_val.assert_not_called()
    mock_dl.clean_download.assert_awaited()
    assert q_id not in _bot.queue
    for call in mock_edit.call_args_list:
        assert "Download complete" not in str(call)


@pytest.mark.asyncio
async def test_p0_02_qbit_polling_loops_sleep_between_polls():
    """P0-02: start3() and base_get_torrent() must await asyncio.sleep between polls."""
    from bot.workers.downloaders import dl_helpers
    from bot.workers.downloaders.download import Downloader

    # 1. base_get_torrent polling with sleep
    mock_qb = MagicMock()
    tor_meta = SimpleNamespace(state="metaDL", hash="abc123", name="TorName")
    tor_ready = SimpleNamespace(state="downloading", hash="abc123", name="TorName")
    mock_qb.torrents_add = MagicMock(return_value="Ok.")
    mock_qb.torrents_info = MagicMock(side_effect=[[], [], [tor_meta]])
    mock_qb.torrents = MagicMock()
    mock_qb.torrents.info = MagicMock(side_effect=[[tor_meta], [tor_ready]])
    mock_qb.torrents_pause = MagicMock()
    mock_qb.torrents_delete = MagicMock()
    mock_qb.torrents_delete_tags = MagicMock()

    sleep_calls = []

    async def fake_sleep(sec):
        sleep_calls.append(sec)

    with patch("bot.workers.downloaders.dl_helpers.get_qbclient", return_value=mock_qb), \
         patch("bot.workers.downloaders.dl_helpers.get_files_from_torrent", new_callable=AsyncMock, return_value=["ep1.mkv"]), \
         patch("bot.workers.downloaders.dl_helpers.asyncio.sleep", side_effect=fake_sleep):
        res = await dl_helpers.base_get_torrent("magnet:?xt=urn:btih:1234")

    assert res.hash == "abc123"
    assert len(sleep_calls) >= 2  # at least 1 for empty tor_info, 1 for metaDL

    # 2. Downloader.start3 polling with sleep
    dl = Downloader(sender=123, _id="1:1", uri="magnet:?xt=urn:btih:1234", qbit=True)
    mock_qb2 = MagicMock()
    mock_qb2.torrents_add = MagicMock(return_value="Ok.")
    mock_qb2.torrents_info = MagicMock(side_effect=[[], [], [tor_meta]])
    mock_qb2.torrents = MagicMock()
    mock_qb2.torrents.info = MagicMock(side_effect=[[tor_meta], [tor_ready]])
    mock_qb2.torrents_pause = MagicMock()
    mock_qb2.torrents_file_priority = MagicMock()
    mock_qb2.torrents_resume = MagicMock()

    dl_sleep_calls = []

    async def fake_sleep2(sec):
        dl_sleep_calls.append(sec)

    done_tor = SimpleNamespace(state="pausedUP")
    with patch("bot.workers.downloaders.download.get_qbclient", return_value=mock_qb2), \
         patch("bot.workers.downloaders.download.get_files_from_torrent", new_callable=AsyncMock, return_value=["ep1.mkv"]), \
         patch.object(dl, "log_download", new_callable=AsyncMock), \
         patch.object(dl, "get_dl_info", new_callable=AsyncMock, return_value=""), \
         patch.object(dl, "progress_for_qbit", new_callable=AsyncMock, return_value=done_tor), \
         patch.object(dl, "wait", new_callable=AsyncMock), \
         patch("bot.workers.downloaders.download.asyncio.sleep", side_effect=fake_sleep2):
        out = await dl.start3("ep1.mkv", None, None, None, None)

    assert out is done_tor
    assert dl_sleep_calls.count(1) >= 2


@pytest.mark.asyncio
async def test_p0_03_cache_dl_nonblocking_and_get_cached_stale_temp_abort(tmp_path):
    """P0-03: cache_dl runs prefetch in background without premature cached=True; get_cached exits on stale .temp."""
    from bot.utils.msg_utils import get_cached
    from bot.workers.downloaders import dl_helpers

    _bot.queue.clear()
    _bot.cached = False
    dl_helpers._cache_task = None

    msg_next = MagicMock()
    msg_next.empty = False
    msg_next.text = None
    msg_next.video = SimpleNamespace(file_id="FILE_ID_NEXT")
    msg_next.document = None

    _bot.queue[(1, 10)] = ["curr.mkv", (1, None), ("v", "f", ("tg", ""), None, (True, None))]
    _bot.queue[(1, 11)] = ["next.mkv", (1, msg_next), ("v", "f", ("tg", ""), None, (True, None))]

    gate_entered = asyncio.Event()
    release_dl = asyncio.Event()

    async def fake_download_media(message, file_name, **kwargs):
        gate_entered.set()
        await release_dl.wait()
        raise RuntimeError("Simulated background prefetch failure")

    # This regression is about background scheduling, not available host disk.
    ample_disk = SimpleNamespace(free=64 * 1024**3)
    with (
        patch.object(dl_helpers.shutil, "disk_usage", return_value=ample_disk),
        patch("bot.workers.downloaders.dl_helpers.pyro.download_media", side_effect=fake_download_media),
    ):
        try:
            await dl_helpers.cache_dl()
            # Prefetch must NOT block and must NOT set _bot.cached = True prematurely.
            assert _bot.cached is False
            await asyncio.wait_for(gate_entered.wait(), timeout=3.0)
            assert await dl_helpers.cache_dl(check=True) is True

            # Simulate stale .temp left behind when task fails.
            temp_file = tmp_path / "next.mkv.temp"
            temp_file.write_bytes(b"partial")
        finally:
            release_dl.set()
        await asyncio.wait_for(dl_helpers._cache_task, timeout=3.0)
        assert _bot.cached is False

    # Orphaned .temp with no active _cache_task must NOT spin forever in get_cached()
    orphan_target = tmp_path / "orphan.mkv"
    orphan_temp = tmp_path / "orphan.mkv.temp"
    orphan_temp.write_bytes(b"stuck")
    dl_helpers._cache_task = None

    with patch("bot.utils.msg_utils.edit_message", new_callable=AsyncMock):
        res = await asyncio.wait_for(
            get_cached(str(orphan_target), SimpleNamespace(first_name="U"), 1, None, None),
            timeout=2.0,
        )
    assert res is False
    assert not orphan_temp.exists()
    _bot.queue.clear()


@pytest.mark.asyncio
async def test_p0_04_finally_blocks_propagate_cancelled_error(tmp_path):
    """P0-04: Removing return from finally: lets CancelledError propagate cleanly."""
    from bot.utils.os_utils import get_stream_duration
    from bot.workers.downloaders.dl_helpers import base_get_torrent, get_leech_name
    from bot.workers.downloaders.download import Downloader

    dummy_file = tmp_path / "clip.mkv"
    dummy_file.write_bytes(b"0" * 2048)

    with patch("bot.utils.os_utils.enshell", new_callable=AsyncMock, side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await get_stream_duration(str(dummy_file))

    with patch("bot.workers.downloaders.dl_helpers.get_qbclient", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await base_get_torrent("magnet:?xt=urn:btih:1234")

    with patch("bot.workers.downloaders.dl_helpers.get_aria2") as mock_aria:
        mock_aria.return_value.add.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await get_leech_name("https://example.com/file.mkv")

    dl = Downloader(sender=1, _id="1:1")
    dl.qb = MagicMock()
    with patch("bot.workers.downloaders.download.sync_to_async", new_callable=AsyncMock, side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await dl.progress_for_qbit()

    mock_aria_dl = MagicMock()
    mock_aria_dl.live = mock_aria_dl
    mock_aria_dl.followed_by_ids = []
    mock_aria_dl.status = "active"
    mock_aria_dl.name = "test.mkv"
    mock_aria_dl.is_torrent = False
    mock_aria_dl.total_length = 100
    mock_aria_dl.completed_length = 50
    mock_aria_dl.download_speed = 10
    mock_aria_dl.progress = 50.0
    with patch("bot.workers.downloaders.download.asyncio.sleep", new_callable=AsyncMock, side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await dl.progress_for_aria2(mock_aria_dl, time.time(), None, silent=True)


@pytest.mark.asyncio
async def test_p0_05_thing_outer_except_cleans_ecancel_and_batch_state(healthy_pipeline_disk):
    """P0-05: Unhandled permanent error in thing() pops e_cancel and marks batch item done."""
    from bot.workers.auto.transcode import _job_attempts, thing

    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.e_cancel.clear()
    _job_attempts.clear()

    q_id = (555, 666)
    mock_msg = MagicMock()
    mock_msg.empty = False
    mock_msg.media = True
    _bot.queue[q_id] = [
        "batch_ep1.mkv",
        (555, mock_msg),
        ("1080p", None, ("qbit", "Batch."), None, (True, None)),
    ]
    _bot.batch_queue[q_id] = [SimpleNamespace(file_list=["batch_ep1.mkv", "batch_ep2.mkv"]), {0: 1, 1: 1}]

    mock_status = MagicMock()
    mock_status.chat = SimpleNamespace(id=555)
    mock_status.id = 777
    e_id = "555:777"
    enc_canceller()[e_id] = 555

    # Simulate final retry exhaustion so permanent-failure cleanup branch runs
    _job_attempts[q_id] = 1

    mock_dl = MagicMock()
    mock_dl.is_cancelled = False
    mock_dl.download_error = None
    mock_dl.path = "downloads/batch_ep1.mkv"
    mock_dl.start = AsyncMock(return_value="downloads/batch_ep1.mkv")
    mock_dl.clean_download = AsyncMock()

    with patch("bot.workers.auto.transcode.asyncio.sleep", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.tg_gate.send_status_message", new_callable=AsyncMock, return_value=mock_status), \
         patch("bot.workers.auto.transcode.tg_gate.get_cached_user", new_callable=AsyncMock, return_value=None), \
         patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.downloader", return_value=mock_dl), \
         patch("bot.workers.auto.transcode.parse", new_callable=AsyncMock, side_effect=RuntimeError("boom")), \
         patch("bot.workers.auto.transcode.edit_message", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.save2db", new_callable=AsyncMock), \
         patch("bot.workers.auto.transcode.logger", new_callable=AsyncMock):
        await thing()

    assert e_id not in enc_canceller()
    assert _bot.batch_queue.get(q_id) is None  # evicted by skip(..., force=True)
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.e_cancel.clear()
    _job_attempts.clear()


@pytest.mark.asyncio
async def test_p0_09_group_logger_does_not_crash_when_exception_param_is_none(caplog):
    """P0-09: group_logger(e=...) must not raise TypeError when Exception=None and send fails."""
    from bot.utils.log_utils import group_logger, log

    with patch.object(conf, "LOG_CHANNEL", -100123), \
         patch.object(conf, "LOGS_IN_CHANNEL", True), \
         patch("bot.utils.tg_gate.tg_gate.execute", new_callable=AsyncMock, side_effect=RuntimeError("send failed")):
        # Previously raised TypeError: catching classes that do not inherit from BaseException
        await group_logger(e="status notice")

    caplog.clear()
    with caplog.at_level(logging.INFO):
        try:
            1 / 0
        except ZeroDivisionError:
            log(Exception)
        # Outside except frame, passing Exception class must not emit "<class 'Exception'>"
        log(Exception)

    assert any("ZeroDivisionError" in r.message for r in caplog.records)
    assert not any("<class 'Exception'>" in r.message for r in caplog.records)
