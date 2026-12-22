"""Inline upload progress uses its exact current slot, including each split part."""
import asyncio
from types import SimpleNamespace

from bot.web import api, progress
from bot.workers.auto import job_control
from bot.workers.auto.pipeline import UploadPipelineManager, UploadJobContext


async def test_inline_delivery_uses_owned_upload_slot_and_releases_it(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.job_control, "active", None)
    pipeline = UploadPipelineManager()
    monkeypatch.setattr(api, "upload_pipeline", pipeline)
    job = SimpleNamespace(queue_id=(1, 2), decisions={"category": "nsfw"})
    entered, release = asyncio.Event(), asyncio.Event()
    old, first, second = progress.TransferSlot(), progress.TransferSlot(), progress.TransferSlot()
    first.display_name, first.expected_bytes = "part001.mkv", 12
    second.display_name, second.expected_bytes = "part002.mkv", 7

    async def delivery(ctx):
        job_control.bind_inline_upload_slot(ctx, first)
        entered.set()
        await release.wait()

    progress.transfer("upload", "old.mkv", 90, 100, slot=old, display_name="Old.mkv")
    task = asyncio.create_task(job_control.run_delivery(job, delivery))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        placeholder = api.overview()["stages"]["upload"]
        assert placeholder == {"progress": None, "transfer_state": "waiting", "display_name": "part001.mkv", "total_bytes": 12, "category": "nsfw"}
        progress.transfer("upload", "part001.mkv", 4, 12, slot=first)
        progress.transfer("upload", "old.mkv", 99, 100, slot=old)
        sample = api.overview()["stages"]["upload"]
        assert sample["current_bytes"] == 4 and sample["total_bytes"] == 12
        assert sample["display_name"] == "part001.mkv"
        job_control.bind_inline_upload_slot(job, second)
        # A different, no-longer-owned context cannot rebind the current slot.
        job_control.bind_inline_upload_slot(SimpleNamespace(queue_id=job.queue_id), first)
        replacement = api.overview()["stages"]["upload"]
        assert replacement["display_name"] == "part002.mkv" and replacement["total_bytes"] == 7
        assert replacement["progress"] is None

        # A genuine overlap upload retains existing priority.
        stage3 = UploadJobContext(queue_id=(1, 3), chat_id=1, target_chat_id=1, target_c_id=1,
                                  enc_id="pipeline", name="pipeline", fname="pipeline", out="pipeline")
        pipeline._active_ctx = stage3
        stage3slot = progress.TransferSlot()
        stage3slot.display_name = "overlap.mkv"
        pipeline._bind_dashboard_upload_slot(stage3, stage3slot)
        assert api.overview()["stages"]["upload"]["display_name"] == "overlap.mkv"
    finally:
        release.set()
        await task
    assert job_control.dashboard_inline_upload_context() == (None, None)
