"""The active Stage 3 job's badge and transfer metrics must share an owner."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.config import _bot
from bot.utils import sample_utils
from bot.web import api, progress
from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager
from bot.workers.uploaders import coordinator


def context(category=None):
    return UploadJobContext(
        queue_id=(1, 2), chat_id=1, target_chat_id=1, target_c_id=1,
        enc_id="same-job", name="media.mkv", fname="media.mkv", out="output.mkv",
        content_category=category,
    )


def test_active_pipeline_uses_its_own_slot_not_global_upload(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    pipeline = UploadPipelineManager()
    monkeypatch.setattr(api, "upload_pipeline", pipeline)
    active = context("nsfw")
    pipeline._active_ctx = active
    standalone = progress.TransferSlot()
    progress.transfer("upload", "other.mkv", 80, 100, slot=standalone)
    assert api.overview()["stages"]["upload"] == {"progress": None, "category": "nsfw"}

    own = progress.TransferSlot()
    own.display_name = "output.mkv"
    own.expected_bytes = 123
    pipeline._bind_dashboard_upload_slot(active, own)
    assert api.overview()["stages"]["upload"] == {"progress": None, "transfer_state": "waiting", "category": "nsfw", "display_name": "output.mkv", "total_bytes": 123}
    progress.transfer("upload", "output.mkv", 15, 100, slot=own, category="nsfw")
    progress.transfer("upload", "other.mkv", 90, 100, slot=standalone)
    visible = api.overview()["stages"]["upload"]
    assert visible["progress"] == 15 and visible["category"] == "nsfw"
    assert visible["current_bytes"] == 15 and visible["total_bytes"] == 100
    assert progress.latest("upload")["progress"] == 90

    # A newer attempt can have the same queue/encoding ID.
    successor = context()
    pipeline._active_ctx = successor
    pipeline._bind_dashboard_upload_slot(active, own)
    assert api.overview()["stages"]["upload"] == {"progress": None}
    next_slot = progress.TransferSlot()
    pipeline._bind_dashboard_upload_slot(successor, next_slot)
    progress.transfer("upload", "output.part002.mkv", 25, 100, slot=next_slot,
                      display_name="output.part002.mkv")
    visible = api.overview()["stages"]["upload"]
    assert visible["progress"] == 25 and "category" not in visible
    assert visible["display_name"] == "output.part002.mkv"


async def test_coordinator_binds_fresh_slot_for_every_telegram_part(monkeypatch, tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"sample")
    bound = []
    created = []

    class FakeUploader:
        def __init__(self, *args):
            self.is_cancelled = False
            self.content_category = None
            self.dashboard_progress = progress.TransferSlot()
            created.append(self.dashboard_progress)

        async def start(self, *args, **kwargs):
            assert bound[-1] is self.dashboard_progress
            assert self.dashboard_progress.display_name == os.path.basename(args[1])
            assert self.dashboard_progress.expected_bytes == os.path.getsize(args[1])
            return SimpleNamespace(id=len(created))

    monkeypatch.setattr(coordinator, "TelegramUploader", FakeUploader)
    monkeypatch.setattr(_bot, "auto_split_2gb", False)
    kwargs = {
        "filepath": str(source), "chat_id": 1, "reply_msg": None, "thumb": None,
        "caption": "test", "message": None, "sender_id": 1, "_id": "test:1",
        "targets": ["telegram"], "dashboard_slot_sink": bound.append,
    }
    result = await coordinator.upload_to_all(**kwargs)
    assert result.telegram.success and bound == created
    monkeypatch.setattr(_bot, "auto_split_2gb", True)
    monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 1)
    parts = [tmp_path / "source.part001.mkv", tmp_path / "source.part002.mkv"]
    for part in parts:
        part.write_bytes(b"x")
    monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit",
                        AsyncMock(return_value=[str(part) for part in parts]))
    result = await coordinator.upload_to_all(**kwargs)
    assert result.telegram.success and len(bound) == 3 and bound == created
    monkeypatch.setattr(_bot, "auto_split_2gb", False)
    monkeypatch.setattr(coordinator, "_upload_turbo", AsyncMock(return_value=coordinator.UploadResult(
        destination="turbo", success=True, state="SUCCESS",
    )))
    result = await coordinator.upload_to_all(**(kwargs | {"targets": ["telegram", "turbo"]}))
    assert result.telegram.success and result.turbo.success
    assert len(bound) == 4 and bound == created


async def test_pipeline_worker_releases_the_bound_slot_on_completion():
    manager = UploadPipelineManager()
    active = context("nsfw")
    slot = progress.TransferSlot()
    started, release = asyncio.Event(), asyncio.Event()

    async def process(ctx):
        manager._bind_dashboard_upload_slot(ctx, slot)
        started.set()
        await release.wait()

    manager._custom_processor = process
    try:
        await manager.enqueue(active)
        await asyncio.wait_for(started.wait(), 2)
        assert manager.dashboard_upload_context() == (active, slot)
        release.set()
        assert await manager.wait_until_idle(timeout=2)
        assert manager.dashboard_upload_context() == (None, None)
        manager._bind_dashboard_upload_slot(active, slot)
        assert manager.dashboard_upload_context() == (None, None)
    finally:
        manager.reset()
