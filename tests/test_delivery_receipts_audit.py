"""Delivery failures keep precisely the receipts needed for safe recovery."""

import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import pyro_errors, queue_lock
from bot.config import _bot
from bot.utils import sample_utils, transfer_watchdog
from bot.web import api, rbac, server
from bot.workers.auto import job_control, transcode, transcode_download
from bot.workers.uploaders import coordinator, receipts, turbo, upload
from tests.dashboard_client import dashboard_post
from tests.test_v2_durable_delivery import ARGS, QID, durable_queue


@pytest.mark.parametrize("body", [
    {"status": 403, "videoID": "some-id"},
    {"status": "500", "result": {"filecode": "some-id"}},
    {"error": "Upload rejected", "filecode": "some-id"},
    {"msg": "Invalid response", "filecode": "some-id"},
    {"success": False, "videoID": "some-id"},
    {"videoID": True},
    {"videoID": {"status": 400, "slug": "some-id"}},
    {"videoID": {"slug": {"value": "some-id"}}},
    {"result": [{"filecode": True}]},
    {"result": [{"filecode": {"value": "some-id"}}]},
])
def test_turbo_invalid_envelopes_do_not_confirm(body):
    assert turbo._extract_turbo_success_payload(body, "x.mkv") is None


async def test_missing_receipt_survives_unquoted_and_premium_flood_fallback(monkeypatch):
    cls = getattr(pyro_errors, "FloodPremiumWait", pyro_errors.FloodWait)
    reply = SimpleNamespace(reply_document=AsyncMock(side_effect=pyro_errors.BadRequest("REPLY_MESSAGE_ID_INVALID")))
    unquoted = AsyncMock(side_effect=[cls(value=0), transfer_watchdog.MissingReceipt()])
    flood = AsyncMock()
    monkeypatch.setattr(upload.conf, "UAV", False)
    monkeypatch.setattr(upload, "_resolve_upload_thumb", AsyncMock())
    monkeypatch.setattr(upload, "code", Mock())
    monkeypatch.setattr(upload, "decode", Mock())
    monkeypatch.setattr(upload.pyro, "send_document", unquoted)
    monkeypatch.setattr(upload.tg_gate, "record_flood_wait", flood)
    monkeypatch.setattr(upload.asyncio, "sleep", AsyncMock())
    sender = upload.Uploader(1, "job")
    assert await sender.start(101, "output.mkv", None, None, "", reply) is None
    assert sender.receipt_unconfirmed
    assert not sender.upload_retryable
    assert unquoted.await_count == 2
    assert all("reply_to_message_id" not in call.kwargs for call in unquoted.await_args_list)
    flood.assert_awaited_once()


@pytest.mark.parametrize("sent", [False, True])
async def test_cancellation_settles_before_return_and_owner_can_reconcile(monkeypatch, durable_queue, sent):
    entered = asyncio.Event()

    async def deliver(*args):
        async with transfer_watchdog.watch(uploading=True) as progress:
            progress.update(2 if sent else 1, 2)
            entered.set()
            await asyncio.Future()

    monkeypatch.setattr(coordinator, "_upload_turbo", deliver)
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, None)
    task = asyncio.create_task(coordinator.upload_to_all(
        **dict(ARGS, targets=["turbo"]), delivery_receipts=scope,
    ))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert receipts.needs_reconciliation(durable_queue[QID]) is sent
    if not sent:
        return

    monkeypatch.setattr(rbac, "is_enabled", lambda: True)
    monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
    monkeypatch.setattr(rbac, "verify_key", lambda _: {"role": "admin", "id": "scoped-key"})
    async with TestClient(TestServer(server.create_app("owner-token"))) as client:
        path = f"/api/queue/{api.identity(QID)}/reconcile"
        owner = {"Authorization": "Bearer owner-token"}
        admin = {"Authorization": "Bearer admin-token"}
        denied = await dashboard_post(client, path, headers=admin, json={"action": "review"})
        assert denied.status == 403
        review = await dashboard_post(client, path, headers=owner, json={"action": "review"})
        assert review.status == 200
        pending = await review.json()
        request = {"action": "retry", "receipt": pending["pending"][0]["receipt"],
                   "revision": pending["revision"]}
        monkeypatch.setattr(job_control, "delivery_qids", lambda: {QID})
        assert (await dashboard_post(client, path, headers=owner, json=request)).status == 409
        monkeypatch.setattr(job_control, "delivery_qids", set)
        assert (await dashboard_post(client, path, headers=owner, json=request)).status == 200
        assert not receipts.needs_reconciliation(durable_queue[QID])
        assert (await dashboard_post(client, path, headers=owner, json=request)).status == 409


async def test_split_checkpoints_survive_restart_without_message_handles(monkeypatch, tmp_path, durable_queue):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "output.mkv"
    source.write_bytes(b"video")
    monkeypatch.setattr(sample_utils, "TG_BOT_SPLIT_THRESHOLD_BYTES", 4)
    monkeypatch.setattr(_bot, "auto_split_2gb", True, raising=False)
    monkeypatch.setattr(coordinator, "_SPLIT_UPLOAD_STATES", {})

    async def split(_, folder):
        split_dir = Path(folder)
        split_dir.mkdir(parents=True)
        paths = [split_dir / f"part{i}.mkv" for i in (1, 2)]
        for path in paths:
            path.touch()
        return paths

    send = AsyncMock(side_effect=[SimpleNamespace(id=77), None, SimpleNamespace(id=78)])
    monkeypatch.setattr(sample_utils, "split_file_for_telegram_limit", split)
    monkeypatch.setattr(coordinator, "TelegramUploader", lambda *_: SimpleNamespace(
        start=send, is_cancelled=False, upload_retryable=True,
    ))
    monkeypatch.setattr(coordinator.pyro, "get_messages", AsyncMock(return_value=None))
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, None)
    args = dict(ARGS, filepath=str(source), targets=["telegram"])
    first = await coordinator.upload_to_all(**args, delivery_receipts=scope)
    assert not first.telegram.success and first.telegram.retryable
    assert scope.split_checkpoint(101)["parts"] == {1: 77}
    assert next(iter(coordinator._SPLIT_UPLOAD_STATES.values()))["completed_parts"] == {1: 77}

    live = next(iter(coordinator._SPLIT_UPLOAD_STATES.values()))
    await coordinator.prune_orphaned_split_uploads()
    assert Path(live["split_dir"]).exists()
    orphan = Path("temp/tgsplit_orphan")
    orphan.mkdir()
    coordinator._SPLIT_UPLOAD_STATES[("orphan", "", "")] = {
        "queue_id": "retired", "split_dir": str(orphan),
    }
    await coordinator.prune_orphaned_split_uploads()
    assert not orphan.exists()

    coordinator._SPLIT_UPLOAD_STATES.clear()
    monkeypatch.setattr(_bot, "queue_meta", deepcopy(durable_queue))
    second = await coordinator.upload_to_all(**args, delivery_receipts=scope)
    assert second.telegram.success
    assert second.telegram.message_ids == (77, 78)
    assert send.await_count == 3
    assert scope.confirmed("telegram", 101)["message_ids"] == [77, 78]


async def test_queue_claim_sets_active_id_under_lock(monkeypatch, durable_queue):
    class ClaimObserved(Exception):
        pass

    class Owner:
        @property
        def queue_id(self):
            return QID

        @queue_id.setter
        def queue_id(self, value):
            assert queue_lock.owned_by_current_task()
            assert value == QID
            raise ClaimObserved
    monkeypatch.setattr(transcode, "get_var", lambda _: False)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(transcode.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(transcode, "get_next_processable_job", lambda *_a, **_k: (QID, _bot.queue[QID]))
    with monkeypatch.context() as patch:
        patch.setattr(transcode, "einfo", Owner())
        with pytest.raises(ClaimObserved):
            await transcode_download.acquire(transcode.TranscodeJob())


async def test_provisional_queue_rename_rolls_back_original_row(monkeypatch, tmp_path, durable_queue):
    original = list(_bot.queue[QID])
    original[0] = "direct_video_[obj].mkv"
    _bot.queue[QID] = original
    _bot.queue_meta[QID] = {"name_provisional": True}
    source = tmp_path / original[0]
    source.touch()
    ctx = transcode.TranscodeJob(
        queue_id=QID, job_val=original, name=original[0], dl=str(source),
        download=SimpleNamespace(file_name=original[0], resolved_meta={"title": "Resolved video"}),
    )
    monkeypatch.setattr(transcode, "save2db", AsyncMock(return_value=False))
    assert await transcode_download._hydrate_job_name_if_provisional(ctx)
    assert _bot.queue[QID][0] == "direct_video_[obj].mkv"
    assert original[0] == "direct_video_[obj].mkv"
