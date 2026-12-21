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


async def queue_status_preview(start, msg, queue, skip_key=None, skip_keys=None):
    msg += "    **CURRRENT ITEMS ON QUEUE:**\n" f"{lvbar}\n"
    excluded = set(skip_keys or ())
    if skip_key is not None and skip_key in queue:
        excluded.add(skip_key)
    if excluded:
        keys = [k for k in queue.keys() if k not in excluded]
    else:
        keys = list(queue.keys())[start:]
    for key, i in zip(keys, itertools.count(start=1)):
        if i > 6:
            r = len(keys) - (i - 1)
            msg += f"__+{r} more…__\n"
            break
        out = queue.get(key)
        v, f, m, n, au = out[2]
        name = (
            await qparse(out[0], v, f, n, au[0])
            if m[1].lower() != "batch."
            else f"[Batch]:- {out[0]}"
        )
        msg += f"{i}. `{name}`\n"
    return msg


def _in_flight_upload_qids() -> frozenset:
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        return upload_pipeline.in_flight_qids
    except Exception:
        return frozenset()


async def encodestat():
    async with queue_lock:
        queue_snap = dict(_bot.queue)
    if not queue_snap:
        msg = "**Currently Resting…😑**"
        return msg
    single = True
    msg = ""
    try:
        i = 0
        msg = ""
        s = "Currently Encoding:" if get_pause_status() != 0 else "Paused:"
        if file_name := encode_info.current:
            i = 1
            msg += f"```{s}\n{file_name}```\n\n"
        in_flight = _in_flight_upload_qids()
        uploading_count = sum(1 for k in queue_snap if k in in_flight)
        if uploading_count > 0:
            msg += f"**Uploading (Stage 3):** `{uploading_count}` item(s)\n\n"
        active_id = encode_info.queue_id if encode_info.queue_id in queue_snap else None
        key = active_id if active_id is not None else next(
            (k for k in queue_snap if k not in in_flight),
            list(queue_snap.keys())[0],
        )
        skip_keys = set(in_flight)
        if active_id is not None:
            skip_keys.add(active_id)
        elif i:
            skip_keys.add(key)
        out = queue_snap.get(key)
        v, f, m, n, au = out[2]
        if m[1].lower() == "batch." and key not in in_flight:
            msg = await batch_status_preview(msg, v, f)
            single = False
            pending_count = sum(1 for k in queue_snap if k != key and k not in in_flight)
        else:
            msg = await queue_status_preview(i, msg, queue_snap, skip_key=key if i else None, skip_keys=skip_keys)
            pending_count = sum(1 for k in queue_snap if k not in skip_keys)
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
