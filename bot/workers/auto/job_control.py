"""Control the current worker stage without cancelling the long-lived queue consumer."""

import asyncio
import hashlib
import uuid
from dataclasses import dataclass, field

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils.queue_utils import QueueSnapshot, bump_queue_version


@dataclass(slots=True)
class RunningStage:
    job: object
    stage: str
    task: asyncio.Task
    receipt: asyncio.Future | None = None
    requeue: bool = False
    dashboard_control_id: str = field(default_factory=lambda: uuid.uuid4().hex)


active: RunningStage | None = None
# Delivery may run inline or hand off to the overlapping upload pipeline.
# It is intentionally separate from the cancellable download/encode stage.
_inline_deliveries: dict[int, object] = {}
_inline_upload_binding: tuple[object, object] | None = None


def delivery_qids():
    return frozenset(job.queue_id for job in _inline_deliveries.values() if job.queue_id is not None)


def bind_inline_upload_slot(job, slot):
    """Bind the current inline job to the actual Telegram upload/part."""
    global _inline_upload_binding
    if _inline_deliveries.get(id(job)) is job:
        _inline_upload_binding = (job, slot)


def dashboard_inline_upload_context():
    binding = _inline_upload_binding
    if binding is None or _inline_deliveries.get(id(binding[0])) is not binding[0]:
        return None, None
    return binding


async def run_delivery(job, operation):
    global _inline_upload_binding
    key = id(job)
    _inline_deliveries[key] = job
    try:
        return await operation(job)
    finally:
        _inline_deliveries.pop(key, None)
        if _inline_upload_binding is not None and _inline_upload_binding[0] is job:
            _inline_upload_binding = None


async def cancel(stage, requeue):
    if stage is not active or stage.task.done() or stage.receipt is not None:
        raise RuntimeError("Job is no longer cancellable")
    stage.requeue = requeue
    stage.receipt = asyncio.get_running_loop().create_future()
    stage.task.cancel()
    return await asyncio.shield(stage.receipt)


async def _finish_cancel(job, requeue):
    from . import transcode as tc

    qid = job.queue_id
    async with queue_lock, batch_lock:
        if qid not in _bot.queue:
            return False
        before = QueueSnapshot(deleting=True)
        if requeue:
            from bot.workers.handlers.queue import _get_item_priority, _insert_queue_item_with_priority

            _insert_queue_item_with_priority(
                _bot.queue, qid, _bot.queue.pop(qid), _get_item_priority(_bot.queue_meta, qid), _bot.queue_meta
            )
        else:
            tc.skip(qid, touch_ejob=False, defer_completion=True)
        try:
            saved = await before.persist(tc.save2db_queue_and_batches, finalize_removals=False)
        except BaseException:
            job.keep_job_map = True
            raise
        if not saved:
            job.keep_job_map = True
            return False
        removed = before.record_removals()
        if requeue:
            job.keep_job_map = True
            bump_queue_version()
        else:
            tc._finish_skip(qid, (before.meta.get(qid) or {}).get("file_unique_id"))
        await before.discard_removed_subtitles(removed)
        return True


async def _delete_cancelled_progress(job):
    """Remove only the ephemeral messages owned by this committed cancellation."""
    from . import transcode as tc

    def message_key(msg):
        chat_id = tc.extract_chat_id(msg, fallback=None)
        message_id = tc.extract_message_id(msg, fallback=None)
        return (chat_id, message_id) if chat_id is not None and message_id is not None else None

    source = getattr(job, "message", None)
    source_key = message_key(source) if source is not None else None
    seen = set()
    messages = []
    # msg_t aliases msg_p; op is the optional per-job log progress message.
    # Never use a fallback source message or queue ID as a deletion target.
    for msg in (getattr(job, "msg_p", None), getattr(job, "op", None)):
        if msg is None or msg is source or not callable(getattr(msg, "delete", None)):
            continue
        key = message_key(msg)
        if key is not None and key == source_key:
            continue
        identity = key if key is not None else id(msg)
        if identity in seen:
            continue
        seen.add(identity)
        tc.tg_gate.cancel_progress(msg)
        messages.append(msg)

    async def delete(msg):
        try:
            await asyncio.wait_for(
                tc.tg_gate.execute(msg.delete, max_retries=1, max_wait=3.0,
                                   raise_on_flood=False),
                timeout=5.0,
            )
        except Exception as exc:
            # A Telegram failure must not undo the already persisted queue mutation.
            tc.LOGS.debug("[job_control] Could not delete cancelled progress: %s", type(exc).__name__)

    if messages:
        await asyncio.gather(*(delete(msg) for msg in messages))


async def run(job, name, operation):
    global active
    current = RunningStage(job, name, asyncio.ensure_future(operation(job)))
    active = current
    try:
        try:
            result = await current.task
        except asyncio.CancelledError:
            if current.receipt is None or asyncio.current_task().cancelling():
                raise
        else:
            if current.receipt is None:
                return result
        if job.dump_task:
            job.dump_task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(job.dump_task, return_exceptions=True), timeout=0.5)
            except TimeoutError:
                pass
        from . import transcode as tc

        committed = await _finish_cancel(job, current.requeue)
        # Durable mutation, not merely a cancelled subprocess: an opaque
        # fingerprint allows reconciliation with a private queue backup
        # without logging a filename, URL, or raw queue identifier.
        fingerprint = hashlib.sha256(repr(job.queue_id).encode("utf-8")).hexdigest()[:16]
        disposition = "requeue" if current.requeue else "remove"
        if committed:
            tc.LOGS.info("[job_control] Cancellation committed | stage=%s | disposition=%s | queue_fp=%s",
                         current.stage, disposition, fingerprint)
        else:
            tc.LOGS.warning("[job_control] Cancellation not committed | stage=%s | requested_disposition=%s | queue_fp=%s",
                            current.stage, disposition, fingerprint)
        if committed:
            await _delete_cancelled_progress(job)
            dl_abs = tc.os.path.abspath(job.dl) if getattr(job, "dl", None) else None
            for path in (job.out, job.o_out, job._out):
                if path and (dl_abs is None or tc.os.path.abspath(path) != dl_abs):
                    await asyncio.to_thread(tc.s_remove, path)
        current.receipt.set_result(committed)
        return False
    finally:
        if current.receipt is not None and not current.receipt.done():
            current.receipt.set_result(False)
        if active is current:
            active = None
