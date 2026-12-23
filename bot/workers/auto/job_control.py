"""Control the current worker stage without cancelling the long-lived queue consumer."""

import asyncio
import uuid
from dataclasses import dataclass, field

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils.queue_utils import QueueSnapshot, bump_queue_version


@dataclass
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
        if not await before.persist(tc.save2db_queue_and_batches, finalize_removals=False):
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
        if committed:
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
