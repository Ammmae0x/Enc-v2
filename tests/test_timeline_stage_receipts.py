"""Timeline stages use confirmed observations, never synthesized completions."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import job_timeline
from bot.workers.auto import transcode, transcode_download, transcode_encode, transcode_post
from bot.workers.auto.transcode_encode_calibration import record_calibration


@pytest.fixture
def timeline(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(job_timeline, "_ensure_loaded_locked", lambda: True)
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    monkeypatch.setattr(transcode.einfo, "cached_dl", False)
    monkeypatch.setattr(job_timeline, "_persist_rows", Mock(return_value=True))
    yield job_timeline
    job_timeline.reset_memory()


@pytest.mark.parametrize("mode", ["fresh", "cached", "checkpoint", "post_encode", "failed"])
async def test_download_stage_receipt_precedes_encode(monkeypatch, timeline, mode):
    async def acquire(ctx):
        ctx._id = "fixture"
        ctx.name = "neutral.mkv"
        ctx.download_ready = mode != "failed"
        ctx.used_prefetch = mode == "cached"
        ctx.resume.stage = "DOWNLOADED" if mode == "checkpoint" else "ENCODED" if mode == "post_encode" else None
        ctx.sdt, ctx.edt = 10.0, 12.5
        return mode != "failed"

    seen = []

    async def encode(ctx):
        seen.append(timeline.get_timeline("fixture"))
        return False

    monkeypatch.setattr(transcode_download, "acquire", acquire)
    mocked_encode = AsyncMock(side_effect=encode)
    monkeypatch.setattr(transcode_encode, "encode_media", mocked_encode)
    monkeypatch.setattr(transcode_post, "cleanup", AsyncMock())
    await transcode.thing()
    assert mocked_encode.await_count == int(mode != "failed")
    if mode in ("failed", "post_encode"):
        assert timeline.get_timeline("fixture") is None
    else:
        assert seen and seen[0] is not None
        event = seen[0]["events"][0]
        assert event["stage"] == "downloaded"
        assert event["ts"] == 12.5
        if mode == "fresh":
            assert event["duration_ms"] == 2500
        else:
            assert "duration_ms" not in event and "reused" in event["detail"].lower()


async def test_qa_receipt_is_separate_from_encoded_result(timeline):
    ctx = SimpleNamespace(decisions={}, _id="fixture", name="neutral.mkv",
                          _job_preset_name="fast", nani=["ffmpeg"], _set=1, eet=2)
    await record_calibration(ctx, 1000, 500, qa_checked_at=3, qa_detail="Final validation passed")
    events = timeline.get_timeline("fixture")["events"]
    assert [ev["stage"] for ev in events] == ["encoded", "qa_checked"]
    assert events[0]["ts"] == 2 and events[1]["ts"] == 3
    assert events[1]["detail"] == "Final validation passed"
    timeline._persist_rows.assert_called_once()



async def test_no_qa_receipt_if_validation_not_observed(timeline):
    ctx = SimpleNamespace(decisions={}, _id="fixture", name="neutral.mkv",
                          _job_preset_name="fast", nani=["ffmpeg"], _set=1, eet=2)
    await record_calibration(ctx, 1000, 500)
    assert [ev["stage"] for ev in timeline.get_timeline("fixture")["events"]] == ["encoded"]
    timeline._persist_rows.assert_called_once()


async def test_disabled_and_broken_timeline_does_not_interrupt_download(monkeypatch, timeline):
    ctx = transcode.TranscodeJob(_id="fixture", download_ready=True, name="neutral.mkv",
                                 sdt=1, edt=2)
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: False)
    callback = Mock(side_effect=RuntimeError("fixture"))
    monkeypatch.setattr(job_timeline, "record_event", callback)
    await transcode_download.record_downloaded_timeline(ctx)
    callback.assert_not_called()
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    await transcode_download.record_downloaded_timeline(ctx)
    callback.assert_called_once()


@pytest.mark.parametrize("outcome", ["sent", "degraded", "skipped:quiet_mode", "skipped:missing_output",
                                     "skipped:ram_gate_deferred", "failed:empty_extraction",
                                     "failed:upload_failed", "failed:exception"])
async def test_gallery_receipt_survives_reload_without_another_job(monkeypatch, outcome):
    from copy import deepcopy
    from bot.workers.auto.stage3_previews import _record_gallery_timeline_outcome

    # Model a last completed job and an abrupt restart before shutdown flush.
    saved = []
    job_timeline.reset_memory()
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    monkeypatch.setattr(job_timeline, "_persist_rows", lambda rows: saved.append(deepcopy(rows)) or True)
    monkeypatch.setattr("bot.utils.media_report_store.read_media_store",
                        lambda *_: (True, deepcopy(saved[-1]) if saved else None))
    try:
        job_timeline.record_event("fixture", "delivered", persist=True, meta={"history_id": "result"})
        await _record_gallery_timeline_outcome("fixture", outcome)
        assert len(saved) == 2
        assert saved[-1][0]["status"] == "delivered"
        assert saved[-1][0]["events"][-1]["detail"] == outcome
        job_timeline.reset_memory()
        after = job_timeline.get_timeline("result")
        assert after["events"][-1]["stage"] == "gallery"
        assert after["events"][-1]["detail"] == outcome
    finally:
        job_timeline.reset_memory()


async def test_disabled_gallery_does_not_persist(monkeypatch, timeline):
    from bot.workers.auto.stage3_previews import _record_gallery_timeline_outcome

    monkeypatch.setattr(timeline, "is_enabled", lambda: False)
    await _record_gallery_timeline_outcome("fixture", "sent")
    assert timeline.get_timeline("fixture") is None
    timeline._persist_rows.assert_not_called()
