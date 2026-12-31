import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.startup.after import _wait_shutdown
from bot.utils import db_utils, telemetry
from bot.utils.video_filters import maybe_apply_hdr_tonemap
from bot.workers.auto.transcode_ladder import ladder_delivery_status
from bot.workers.auto.transcode_prep import (
    EncodeMemoryDeferred,
    _check_software_encode_headroom,
)
from bot.workers.uploaders import coordinator, receipts

QID = (101, 1)
ARGS = dict(filepath="output.mkv", chat_id=101, reply_msg=None, thumb="", caption="",
            message=None, sender_id=101, _id="job", targets=["telegram", "turbo"])


@pytest.fixture
def durable_queue(monkeypatch):
    persisted = {}
    monkeypatch.setattr(_bot, "queue", {QID: ("source", (), (None, None, None, None, (False, "https://example.org/video")))})
    monkeypatch.setattr(_bot, "queue_meta", {QID: {}})
    monkeypatch.setattr(_bot, "shutting_down", False)

    async def save():
        persisted.clear()
        persisted.update(deepcopy(_bot.queue_meta))
        return True

    monkeypatch.setattr(db_utils, "save2db", save)
    return persisted


@pytest.mark.parametrize("success", ["telegram", "turbo"])
async def test_ladder_delivers_only_missing_peer_after_restart(monkeypatch, durable_queue, success):
    from types import SimpleNamespace

    ok = {
        "telegram": coordinator.UploadResult("telegram", True, "SUCCESS", messages=[SimpleNamespace(id=123)]),
        "turbo": coordinator.UploadResult("turbo", True, "SUCCESS", video_id="turbo123", slug="video"),
    }
    results = {}
    for destination in ok:
        failed = coordinator.UploadResult(destination, False, "FAILED", retryable=True)
        results[destination] = AsyncMock(side_effect=[ok[destination]] if destination == success else [failed, ok[destination]])
        monkeypatch.setattr(coordinator, f"_upload_{destination}", results[destination])
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, 2, rung=720)
    first = await coordinator.upload_to_all(**ARGS, delivery_receipts=scope)
    assert ladder_delivery_status(first) == "upload_retryable"
    monkeypatch.setattr(_bot, "queue_meta", deepcopy(durable_queue))
    second = await coordinator.upload_to_all(
        **ARGS, delivery_receipts=receipts.DeliveryReceipts(QID, "recipe", 1, 2, rung=720)
    )
    assert ladder_delivery_status(second) == "ok"
    assert results[success].await_count == 1
    if success == "telegram":
        assert second.telegram.message_ids == (123,)
    else:
        assert second.turbo.video_id == "turbo123"
    assert not receipts.DeliveryReceipts(QID, "different", 1, 2, rung=720).confirmed(success, 101)


@pytest.mark.parametrize("part_count,expected_uid", [(1, "neutral-output-uid"), (2, "")])
async def test_telegram_durable_output_uid_survives_restore(
    monkeypatch, durable_queue, part_count, expected_uid,
):
    from types import SimpleNamespace

    from bot.utils.history_utils import telegram_delivered_output_uid

    message = SimpleNamespace(id=321, video=SimpleNamespace(file_unique_id="neutral-output-uid"))
    sent = coordinator.UploadResult(
        "telegram", True, "SUCCESS", message=message, messages=[message], part_count=part_count,
    )
    upload = AsyncMock(return_value=sent)
    monkeypatch.setattr(coordinator, "_upload_telegram", upload)
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, None)
    args = dict(ARGS, targets=["telegram"])
    first = await coordinator.upload_to_all(**args, delivery_receipts=scope)
    assert telegram_delivered_output_uid(first.telegram) == expected_uid
    monkeypatch.setattr(_bot, "queue_meta", deepcopy(durable_queue))
    second = await coordinator.upload_to_all(
        **args, delivery_receipts=receipts.DeliveryReceipts(QID, "recipe", 1, None),
    )
    assert upload.await_count == 1
    assert second.telegram.message is None
    assert second.telegram.message_ids == (321,)
    assert telegram_delivered_output_uid(second.telegram) == expected_uid


async def test_acknowledgement_write_failure_preserves_intent(monkeypatch, durable_queue):
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, None)
    upload = AsyncMock(return_value=coordinator.UploadResult("turbo", True, "SUCCESS", video_id="123"))
    monkeypatch.setattr(coordinator, "_upload_turbo", upload)
    save = db_utils.save2db
    counter = 0

    async def fail_after_send():
        nonlocal counter
        counter += 1
        return await save() if counter == 1 else False

    monkeypatch.setattr(db_utils, "save2db", fail_after_send)
    with pytest.raises(receipts.DeliverySettlementError):
        await coordinator.upload_to_all(**dict(ARGS, targets=["turbo"]), delivery_receipts=scope)
    assert receipts.needs_reconciliation(durable_queue[QID])
    assert receipts.needs_reconciliation(_bot.queue_meta[QID])
    with pytest.raises(receipts.DeliverySettlementError):
        await coordinator.upload_to_all(**dict(ARGS, targets=["turbo"]), delivery_receipts=scope)
    assert upload.await_count == 1


async def test_shutdown_deadline_does_not_wait_for_cancellation_settlement():
    cancelled, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_write():
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        finally:
            finished.set()

    with pytest.raises(TimeoutError):
        await _wait_shutdown(slow_write(), asyncio.get_running_loop().time() + 0.02, 1.0)
    await cancelled.wait()
    assert not finished.is_set()
    release.set()
    await finished.wait()


@pytest.mark.parametrize("codec", ["libx264", "libx265"])
async def test_extreme_pressure_defers_software_encoder(monkeypatch, codec):
    mib = 1024**2
    stats = dict(source="cgroup_v2", explicit_limit=True, limit_bytes=1000 * mib, pct=98,
                 available_bytes=20 * mib, stat={"anon": 915 * mib, "file": 65 * mib},
                 psi={"some": {"avg10": 0}, "full": {"avg10": 0}})
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: stats)
    command = ["ffmpeg", "-i", "input.mkv", "-c:v", codec, "out.mkv"]
    with pytest.raises(EncodeMemoryDeferred):
        await _check_software_encode_headroom(command)
    stats.update(pct=65, available_bytes=350 * mib)
    await _check_software_encode_headroom(command)


def test_implicit_x264_hdr_depth_and_explicit_8_bit_override():
    hdr = {"color_transfer": "smpte2084", "bit_depth": 10, "pix_fmt": "yuv420p10le"}
    base = ["ffmpeg", "-i", "input.mkv", "-c:v", "libx264"]
    assert maybe_apply_hdr_tonemap([*base, "out.mkv"], hdr)[1] is None
    assert maybe_apply_hdr_tonemap([*base, "-profile:v", "high", "out.mkv"], hdr)[1]
    assert maybe_apply_hdr_tonemap([*base, "-pix_fmt:v", "yuv420p", "out.mkv"], hdr)[1]


async def test_interrupted_upload_keeps_intent_for_reconciliation(monkeypatch, durable_queue):
    entered = asyncio.Event()

    async def send(*_):
        from bot.utils.transfer_watchdog import watch

        async with watch(uploading=True) as progress:
            progress.update(1, 1)
            entered.set()
            await asyncio.Future()

    monkeypatch.setattr(coordinator, "_upload_turbo", send)
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, None)
    task = asyncio.create_task(coordinator.upload_to_all(
        **dict(ARGS, targets=["turbo"]), delivery_receipts=scope
    ))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert receipts.needs_reconciliation(durable_queue[QID])
    monkeypatch.setattr(_bot, "queue_meta", deepcopy(durable_queue))
    assert receipts.needs_reconciliation(_bot.queue_meta[QID])
    assert scope.confirmed("turbo", ARGS["chat_id"]) is None


async def test_stage3_journal_write_runs_off_loop(monkeypatch):
    import threading

    from bot.workers.auto import pipeline, transcode

    main_thread = threading.get_ident()
    called = []

    def checkpoint(*args, **kwargs):
        called.append((threading.get_ident(), args, kwargs))

    async def upload(**kwargs):
        result = coordinator.UploadResult("turbo", True, "SUCCESS")
        await kwargs["on_target_done"]("turbo", result)
        raise receipts.DeliverySettlementError("Stop after checkpoint probe")

    manager = pipeline.UploadPipelineManager()
    monkeypatch.setattr(transcode, "upload_to_all", upload)
    monkeypatch.setattr(manager, "_ensure_checkpoint_preserved", lambda ctx: None)
    from bot.utils import journal_utils
    monkeypatch.setattr(journal_utils, "record_checkpoint", checkpoint)
    context = pipeline.UploadJobContext(
        queue_id=QID, chat_id=101, target_chat_id=101, target_c_id=101, enc_id="probe",
        name="source", fname="output.mkv", out="output.mkv",
        upload_targets=("turbo",), template_hash="recipe",
    )
    await manager._process_job(context)
    assert len(called) == 1
    thread_id, args, kwargs = called[0]
    assert thread_id != main_thread
    assert args[1] == "UPLOADED_TURBO"
    assert kwargs["uploaded_target"] == "turbo"


@pytest.mark.parametrize("committed", [True, False])
async def test_batch_retirement_prunes_only_committed_selection(monkeypatch, durable_queue, committed):
    from bot.workers.auto import transcode

    scope = receipts.DeliveryReceipts(QID, "recipe", 1, 7)
    await scope.begin("turbo", 101)
    await scope.finish("turbo", 101, coordinator.UploadResult("turbo", True, "SUCCESS", video_id="abc"))
    later = receipts.DeliveryReceipts(QID, "recipe", 1, 8)
    await later.begin("turbo", 101)

    monkeypatch.setattr(_bot, "batch_queue", {QID: [None, {7: 1, 8: 1}]})
    monkeypatch.setattr(transcode.einfo, "select", 7)
    monkeypatch.setattr(transcode, "skip", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        transcode, "mark_file_as_done",
        lambda selection, qid: _bot.batch_queue[qid][1].update({selection: 2}),
    )
    save = AsyncMock(return_value=committed)
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", save)
    ctx = transcode.TranscodeJob(queue_id=QID)
    if committed:
        await transcode.retire_job(ctx, force=False)
    else:
        with pytest.raises(RuntimeError, match="refused retirement"):
            await transcode.retire_job(ctx, force=False)
    assert bool(scope.confirmed("turbo", 101)) is not committed
    assert _bot.batch_queue[QID][1][7] == (2 if committed else 1)
    assert receipts.needs_reconciliation(_bot.queue_meta[QID])


async def test_unconfirmed_turbo_receipt_preserves_intent_and_settles_telegram_peer(
    monkeypatch, durable_queue,
):
    from types import SimpleNamespace

    async def send_telegram(*_args, **_kwargs):
        await turbo_sent.wait()
        return coordinator.UploadResult(
            "telegram", True, "SUCCESS", messages=[SimpleNamespace(id=123)],
        )

    async def send_turbo(**_kwargs):
        turbo_sent.set()
        return coordinator.TurboUploadResult(
            state="FAILED", error="Upload receipt unavailable", receipt_unconfirmed=True,
        )

    turbo_sent = asyncio.Event()
    turbo = AsyncMock(side_effect=send_turbo)
    telegram = AsyncMock(side_effect=send_telegram)
    monkeypatch.setattr(coordinator, "upload_to_turbo_direct", turbo)
    monkeypatch.setattr(coordinator, "_upload_telegram", telegram)
    monkeypatch.setattr("bot.utils.transfer_watchdog.transfer_limit", lambda _limit: 2)
    scope = receipts.DeliveryReceipts(QID, "recipe", 1, None)
    with pytest.raises(receipts.DeliverySettlementError, match="awaiting reconciliation"):
        await coordinator.upload_to_all(**ARGS, delivery_receipts=scope)
    assert receipts.needs_reconciliation(durable_queue[QID])
    assert scope.confirmed("telegram", 101)["message_ids"] == [123]
    monkeypatch.setattr(_bot, "queue_meta", deepcopy(durable_queue))
    with pytest.raises(receipts.DeliverySettlementError):
        await coordinator.upload_to_all(**ARGS, delivery_receipts=scope)
    assert turbo.await_count == telegram.await_count == 1
