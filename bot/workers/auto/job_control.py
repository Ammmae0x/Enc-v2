"""Control the current worker stage without cancelling the long-lived queue consumer."""

import asyncio
from dataclasses import dataclass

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


active: RunningStage | None = None
# Delivery may run inline or hand off to the overlapping upload pipeline.
# It is intentionally separate from the cancellable download/encode stage.
_inline_deliveries: dict[int, object] = {}


def delivery_qids():
    return frozenset(job.queue_id for job in _inline_deliveries.values() if job.queue_id is not None)


async def run_delivery(job, operation):
    key = id(job)
    _inline_deliveries[key] = job
    try:
        return await operation(job)
    finally:
        _inline_deliveries.pop(key, None)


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
        if not await before.persist(tc.save2db_queue_and_batches):
            job.keep_job_map = True
            return False
        if requeue:
            job.keep_job_map = True
            bump_queue_version()
        else:
            tc._finish_skip(qid, (before.meta.get(qid) or {}).get("file_unique_id"))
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
