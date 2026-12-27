from bot import asyncio, batch_lock, itertools, pyro, queue_lock, tele
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.fun.quips import enquip4
from bot.fun.quotes import enquotes
from bot.fun.stuff import lvbar
from bot.utils.ani_utils import qparse
from bot.utils.batch_utils import get_batch_list
from bot.utils.bot_utils import (
    encode_info,
    encode_job,
    get_codec,
    get_pause_status,
    sync_to_async,
)
from bot.utils.log_utils import logger
from bot.utils.tg_gate import tg_gate


async def batch_status_preview(msg, v, f):
    msg += "  **CURRENTLY QUEUED ITEMS IN BATCH:**\n" f"{lvbar}\n"
    blist, left = await get_batch_list(
        encode_info._current, v=v, f=f, get_nleft=True,
        exclude_index=encode_info.select if encode_info.queue_id is not None else None,
    )
    for name, i in zip(blist, itertools.count(start=1)):
        msg += f"{i}. `{name}`\n"
    if left:
        msg += f"__+{left} more…__\n"
    if not blist and encode_info.current:
        loc = await sync_to_async(enquotes)
        msg += f"Nothing Here; While you wait:\n\n{loc}\n"
    return msg


async def _render_queue_status_preview(msg, entries, total):
    msg += "    **CURRRENT ITEMS ON QUEUE:**\n" f"{lvbar}\n"
    for i, out in enumerate(entries, start=1):
        v, f, m, n, au = out[2]
        name = (
            await qparse(out[0], v, f, n, au[0])
            if m[1].lower() != "batch."
            else f"[Batch]:- {out[0]}"
        )
        msg += f"{i}. `{name}`\n"
    if total > len(entries):
        msg += f"__+{total - len(entries)} more…__\n"
    return msg


async def queue_status_preview(start, msg, queue, skip_key=None, skip_keys=None):
    excluded = set(skip_keys or ())
    if skip_key is not None and skip_key in queue:
        excluded.add(skip_key)
    if excluded:
        keys = (k for k in queue if k not in excluded)
        total = len(queue) - sum(k in queue for k in excluded)
    else:
        offset = slice(start, None).indices(len(queue))[0]
        keys = itertools.islice(queue, offset, None)
        total = len(queue) - offset
    entries = [queue[k] for k in itertools.islice(keys, 6)]
    return await _render_queue_status_preview(msg, entries, total)


def _status_queue_snapshot(queue, active_id, in_flight, has_current):
    """Project the six rows and counts that the status can actually display."""
    active_id = active_id if active_id in queue else None
    key = active_id if active_id is not None else next(
        (k for k in queue if k not in in_flight), next(iter(queue))
    )
    options = queue[key][2]
    v, f, m, _, _ = options
    batch = m[1].lower() == "batch." and key not in in_flight
    excluded = set(in_flight)
    if batch or active_id is not None or has_current:
        excluded.add(key)
    pending_count = len(queue) - sum(k in queue for k in excluded)
    rows = [] if batch else list(itertools.islice(
        (entry for qid, entry in queue.items() if qid not in excluded), 6
    ))
    return v, f, batch, pending_count, rows


def _in_flight_upload_qids() -> frozenset:
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        return upload_pipeline.in_flight_qids
    except Exception:
        return frozenset()


async def encodestat():
    single = True
    msg = ""
    try:
        async with queue_lock:
            if not _bot.queue:
                return "**Currently Resting…😑**"
            s = "Currently Encoding:" if get_pause_status() != 0 else "Paused:"
            file_name = encode_info.current
            if file_name:
                msg += f"```{s}\n{file_name}```\n\n"
            in_flight = _in_flight_upload_qids()
            uploading_count = sum(k in _bot.queue for k in in_flight)
            if uploading_count > 0:
                msg += f"**Uploading (Stage 3):** `{uploading_count}` item(s)\n\n"
            v, f, batch, pending_count, rows = _status_queue_snapshot(
                _bot.queue, encode_info.queue_id, in_flight, bool(file_name)
            )
        if batch:
            msg = await batch_status_preview(msg, v, f)
            single = False
        else:
            msg = await _render_queue_status_preview(msg, rows, pending_count)
        if pending_count == 0 and single and (encode_info.current or uploading_count > 0):
            loc = await sync_to_async(enquotes)
            msg += f"Nothing Here; While you wait:\n\n{loc}"
        elif not single and pending_count > 0:
            msg += f"\n__(+{pending_count} more item(s) on queue.)__ \n"
    except Exception as exc:
        await logger(exc)
    me = await tg_gate.get_cached_me(tele)
    first_name = me.first_name if me and hasattr(me, "first_name") else "Encoder"
    codec = await get_codec(encode_job.pending())
    msg += f"\n\nYours truly,\n  {enmoji()} `{first_name}`"
    msg += f"\n    == {codec} =="
    return msg


async def stateditor(x, channel, id):
    try:
        return await tg_gate.execute(pyro.edit_message_text, channel, id, x)

    except Exception:
        pass


async def autostat():
    if conf.FCHANNEL and conf.FCHANNEL_STAT:

        class Check:
            def __init__(self):
                self.batch_sig = None
                self.done = False
                self.file = None
                self.queue_sig = None
                self.state = None
                self.job = None

        check = Check()

        async def _current_sigs():
            try:
                from bot.workers.auto.pipeline import upload_pipeline

                in_flight_sig = tuple(sorted(repr(q) for q in upload_pipeline.in_flight_qids))
            except Exception:
                in_flight_sig = ()
            async with queue_lock:
                q_sig = (
                    int(getattr(_bot, "queue_version", 0)),
                    len(_bot.queue),
                    next(iter(_bot.queue), None),
                    in_flight_sig,
                )
            async with batch_lock:
                b_sig = (
                    len(_bot.batch_queue),
                    next(iter(_bot.batch_queue), None),
                )
            return q_sig, b_sig

        async def conditions():
            q_sig, b_sig = await _current_sigs()
            return (
                q_sig == check.queue_sig
                and b_sig == check.batch_sig
                and check.file == encode_info._current
                and check.state == (get_pause_status() == 0)
                and check.job == encode_job.pending()
            )

        async def wait():
            q_sig, b_sig = await _current_sigs()
            if (
                q_sig == check.queue_sig
                and b_sig == check.batch_sig
                and check.file == encode_info._current
                and check.state == (get_pause_status() == 0)
                and check.job == encode_job.pending()
            ):
                return True
            check.batch_sig = b_sig
            check.queue_sig = q_sig
            check.file = encode_info._current
            check.job = encode_job.pending()
            check.state = get_pause_status() == 0
            return False

        while conf.FCHANNEL_STAT:
            async with queue_lock:
                has_queue = bool(_bot.queue)
            if not has_queue:
                if check.done:
                    await asyncio.sleep(60)
                    continue
                check.done = True

            else:
                if check.done:
                    check.done = False
            if _bot.started:
                if await wait():
                    await asyncio.sleep(60)
                    continue
                else:
                    estat = await encodestat()
            else:
                estat = f"**{enquip4()} {enmoji()}**"
            await stateditor(estat, conf.FCHANNEL, conf.FCHANNEL_STAT)
            await asyncio.sleep(60)
