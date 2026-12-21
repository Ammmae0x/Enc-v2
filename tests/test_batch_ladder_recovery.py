import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot import _bot
from bot.utils.batch_utils import get_downloadable_batch
from bot.workers.auto import transcode as tc
from bot.workers.auto.transcode_ladder import ladder_delivery_status, run_ladder_job
from bot.workers.handlers import e_callbacks, media_tools
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult


@pytest.mark.parametrize("selection", [None, 2, 1])
async def test_batch_retry_keeps_record_unless_files_are_pending(monkeypatch, selection):
    key = (123456, 654321)
    monkeypatch.setattr(media_tools, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(tc, "persist_failed_jobs", lambda: None)
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.queue_meta.clear()
    original = {
        "queue_id": key,
        "name": "examples.torrent",
        "job_entry": ["examples.torrent", (123456, None), ("", "", ("qbit", "batch."), None, (True, "https://example.test/examples.torrent"))],
        "queue_meta": {"priority": 1},
    }
    _bot.failed_jobs = [original]
    if selection is not None:
        _bot.batch_queue[key] = [NS(file_list=["examples.mkv"]), {0: selection}]
    counts = await media_tools._requeue_failed_jobs()
    if selection == 1:
        assert counts == (1, 0, 0)
        assert get_downloadable_batch(key) == ("examples.mkv", 0, "examples.mkv")
        assert not _bot.failed_jobs
    else:
        assert counts == (0, 0, 1)
        assert key not in _bot.queue
        assert _bot.failed_jobs == [original]
        media_tools.save2db.assert_not_awaited()


async def test_failed_retry_button_keeps_batch_record_without_selection(monkeypatch):
    key = (123456, 654321)
    item = {
        "queue_id": key,
        "job_entry": ["examples.torrent", (123456, None), ("", "", ("", "batch."), None, (True, None))],
    }
    monkeypatch.setattr(e_callbacks, "user_is_owner", lambda _: True)
    monkeypatch.setattr(e_callbacks, "_retry_tokens", {"test": (time.monotonic() + 10, 1, 2, item)})
    monkeypatch.setattr(_bot, "failed_jobs", [item])
    _bot.batch_queue.pop(key, None)
    msg = await e_callbacks.retry_job(123456, 1, 2, "retry_m_test")
    assert "select its files" in msg
    assert _bot.failed_jobs == [item]
    assert key not in _bot.queue


@pytest.mark.parametrize("destination", ["telegram", "turbo"])
async def test_ladder_recognizes_retryable_destination_failure(tmp_path, destination):
    result = UploadResult(destination, False, "FAILED", error="simulated timeout", retryable=True)
    outgoing = UploadStageResult(**{destination: result})
    output = str(tmp_path / "out.mkv")

    async def deliver(path, caption, height):
        return ladder_delivery_status(outgoing)

    report = await run_ladder_job(
        dl_path="source.mkv", requested_rungs=[720, 480], src_height=720,
        base_cmd=["ffmpeg", "-i", "source.mkv", output], base_out=output,
        base_caption="", encode_fn=AsyncMock(return_value="ok"), deliver_fn=deliver,
    )
    assert report["delivery_status"] == "upload_retryable"
    assert report["completed_rungs"] == []
    result.retryable = False
    assert ladder_delivery_status(outgoing) == "upload_failed"


@pytest.mark.asyncio
async def test_ladder_success_reports_uploaded_total(tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(bytes(1000))
    output = tmp_path / "out.mkv"
    sizes = []

    async def encode(cmd, path, h):
        Path(path).write_bytes(bytes(h // 2))
        return "ok"

    async def deliver(path, caption, h):
        sizes.append(Path(path).stat().st_size)
        return True

    result = await run_ladder_job(
        dl_path=str(source), requested_rungs=[720, 480], src_height=1080,
        base_cmd=["ffmpeg", "-i", str(source), str(output)], base_out=str(output),
        base_caption="", encode_fn=encode, deliver_fn=deliver,
    )
    assert result["all_done"] is True and sizes == [360, 240]
    assert (result.get("total_output_bytes") or 0) == sum(sizes), result
