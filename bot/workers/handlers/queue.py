from typing import Optional
import weakref

from pyrogram.types import Message

from bot import asyncio, conf, dl_pause, errors, itertools, pyro_errors, queue_lock
from bot.config import _bot
from bot.fun.quips import enquip4
from bot.utils.ani_utils import qparse
from bot.utils.batch_utils import batch_preview, clean_batch
from bot.utils.bot_utils import (
    acquire_pause_lease,
    bot_is_paused,
    check_cmds,
    encode_info as einfo,
    get_bqueue,
    get_f,
    get_filename,
    get_pause_status,
    get_preview,
    get_previewer,
    get_queue,
    get_v,
    get_var,
    is_magnet,
    is_url,
    is_video_file,
    pause,
    release_pause_lease,
    release_pause_lease_now,
    rm_pause,
    sdict,
    split_text,
    string_escape,
    track_background_task,
    video_mimetype,
)
from bot.utils.callback_protocol import build_confirm_keyboard, create_confirmation_token
from bot.utils.db_utils import save2db
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    edit_message,
    extract_chat_id,
    get_args,
    msg_sleep_delete,
    reply_message,
    try_delete,
    user_is_allowed,
    user_is_owner,
    valid_range,
)
from bot.utils.queue_utils import get_queue_msg, q_dup_check, queue_status
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import expandable_quote, html_escape
from bot.workers.downloaders.dl_helpers import get_leech_name, get_torrent


def _resolve_preset_flag_name(flag) -> tuple[Optional[str], Optional[str]]:
    raw = getattr(flag, "pre", None) if flag is not None else None
    if not raw:
        return None, None
    from bot.utils.preset_utils import get_preset

    entry = get_preset(raw)
    if not entry:
        return None, f"Unknown preset `{raw}`. Use `/preset` to view saved presets."
    return entry["name"], None


def _resolve_target_size_flag(flag) -> tuple[Optional[int], Optional[str], Optional[str]]:
    raw = getattr(flag, "target", None) if flag is not None else None
    if not raw:
        return None, None, None
    from bot.utils.target_size import parse_target_size_spec

    try:
        t_bytes, t_label = parse_target_size_spec(raw)
        return t_bytes, t_label, None
    except ValueError as exc:
        return None, None, f"`{exc}`"


def _attach_queue_meta(
    qid,
    *,
    size_bytes: int = 0,
    media_seconds: float = 0.0,
    preset: Optional[str] = None,
    target_size_bytes: Optional[int] = None,
    target_size_label: Optional[str] = None,
    spoiler: Optional[bool] = None,
    watermark: Optional[bool] = None,
) -> None:
    if qid is None:
        return
    try:
        meta = dict(_bot.queue_meta.get(qid) or {})
        if media_seconds:
            meta["media_seconds"] = float(media_seconds)
        if size_bytes:
            meta["size_bytes"] = int(size_bytes)
        if preset:
            meta["preset"] = str(preset)
        if target_size_bytes:
            meta["target_size_bytes"] = int(target_size_bytes)
            if target_size_label:
                meta["target_size_label"] = str(target_size_label)
        if spoiler is not None:
            meta["spoiler"] = bool(spoiler)
        if watermark is not None:
            meta["watermark"] = bool(watermark)
        if meta:
            _bot.queue_meta[qid] = meta
    except Exception:
        pass

str_esc = string_escape
_pencode_queues = weakref.WeakKeyDictionary()
_pencode_workers = weakref.WeakKeyDictionary()


async def _pencode_worker(loop, q: asyncio.Queue):
    try:
        while True:
            msg = await q.get()
            try:
                await pencode(msg)
            except Exception as exc:
                await logger(exc)
            finally:
                q.task_done()
    except asyncio.CancelledError:
        pass
    finally:
        if _pencode_workers.get(loop) is asyncio.current_task():
            _pencode_workers.pop(loop, None)


def enqueue_pencode_message(message) -> None:
    """Enqueue an incoming Pyro media message for ordered background queuing without blocking HandlerTasks."""
    loop = asyncio.get_running_loop()
    q = _pencode_queues.get(loop)
    if q is None:
        q = asyncio.Queue()
        _pencode_queues[loop] = q
    q.put_nowait(message)
    worker = _pencode_workers.get(loop)
    if worker is None or worker.done():
        _pencode_workers[loop] = track_background_task(
            _pencode_worker(loop, q),
            name="pencode_fifo_worker",
        )


async def listqueue(event, args, client, deletable=True):
    """
    List items in queue in paged format
    with 10 items per page.

    Argument:
     -e (to edit configurations for queued items)
     -f <idx> (to promote queued item at index <idx> to run next)
     -p (for parsed queue)
     -dry (preview original → parsed rename output without touching files)
       Not live (Doesn't reflect changes to actual queue)
       for additional help send without additional arguments
    """
    if deletable:
        if not user_is_allowed(event.sender_id):
            return await try_delete(event)
        if event.is_channel and not event.is_group:
            return
    if args:
        or_args = args
        flag, args = get_args(
            ["-e", "store_true"],
            ["-f", "store_true"],
            ["-p", "store_true"],
            ["-dry", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.dry:
            return await queue_dry_run_preview(event, args, client)
        if flag.e:
            if not args:
                return await event.reply(f"`{edit_queue.__doc__}`")
            return await edit_queue(event, or_args, client)
        if flag.f:
            if not args:
                return await event.reply(f"`{promote_queue.__doc__}`")
            return await promote_queue(event, args, client)
        if flag.p:
            if not args:
                return await event.reply(f"`{listqueuep.__doc__}`")
            return await listqueuep(event, or_args, client)
        return await event.reply(f"Unknown args: {args}")
    queue = get_queue()
    empty_queue_msg = "`I'm as free as a bird 🦅`"
    lst_queue_msg = "`Listing queue pls wait…`"
    no_queued_msg = "`Nothing Here, yet! 💖`"
    if not queue:
        await msg_sleep_delete(event, empty_queue_msg)
        return await try_delete(event) if deletable else None
    event2 = await reply_message(event, lst_queue_msg)
    if not event2:
        return
    await queue_status(event2)
    await asyncio.sleep(0.5)
    from bot.utils import queue_utils as _qu

    _qu.PAGE_NO = 1
    _qu.STATUS_START = 1

    for _attempt in range(3):
        try:
            _ev2_cid = getattr(getattr(event2, "chat", None), "id", None) or getattr(event2, "chat_id", None)
            _ev2_mid = getattr(event2, "id", None)
            if (_ev2_cid, _ev2_mid) in getattr(_bot, "queue_manage_msgs", set()):
                break
            _is_duplicate = await q_dup_check(event2)
            if _is_duplicate:
                await event2.delete()
                break
            msg, button = await get_queue_msg()
            if not msg:
                await msg_sleep_delete(event2, no_queued_msg, edit=True)
                break
            await tg_gate.safe_edit_message(
                event2,
                msg,
                buttons=button,
                force=True,
                min_interval=0.0,
                priority=tg_gate.PRIORITY_P2_NORMAL,
                parse_mode="html",
                disable_preview=True,
            )
            await asyncio.sleep(0)
            break
        except errors.rpcerrorlist.MessageNotModifiedError:
            break
        except (errors.FloodWaitError, pyro_errors.FloodWait) as e:
            wait_s = getattr(e, "seconds", None)
            if wait_s is None:
                wait_s = getattr(e, "value", 30)
            wait_s = float(wait_s if wait_s is not None else 30)
            await tg_gate.record_flood_wait(wait_s, method="edit")
            await asyncio.sleep(min(wait_s, 30.0))
            continue
        except Exception as exc:
            await logger(exc)
            break
    if deletable:
        await try_delete(event)
    return


async def listqueuep(event, args, client):
    """
    Send a range of number or number of item in queue to be parsed.\nrange maximum 10.
    if using range first and last number must be within the limits of the number of items on queue and must be less than or equal to 10.
    for instance /queue -p 1-10 to print the parsed list of all queued items indexed 1-10.
    pass 0 as number to get currently encoding.
    """
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)
    async with queue_lock:
        queue_vals = list(get_queue().values())
    empty_queue_msg = "`Nothing In Queue`"
    if not queue_vals:
        await msg_sleep_delete(event, empty_queue_msg, time=3)
        return await try_delete(event)
    if not args:
        return await event.reply(f"`{listqueuep.__doc__}`")
    flag, args = get_args(["-p", "store_true"], to_parse=args, get_unknown=True)
    rply = ""
    try:
        if args.isdigit():
            idx = int(args)
            if idx >= len(queue_vals):
                return await event.reply("`Kindly pass a valid queue number.`")
            file = queue_vals[idx]
            v, f, m, n, au = file[2]
            p_file_name = (
                await qparse(file[0], v, f, n, au[0])
                if not m[1].lower() == "batch."
                else "[Batch]: " + file[0]
            )
            return await event.reply(str(idx) + ". `" + p_file_name + "`")

        if not valid_range(args):
            return await event.reply(
                "Send a range of number or number of item in queue to be parsed.\n**Range:** `1-10` Maximum 10."
            )
        x, y = map(int, args.split("-"))
        if x < 0 or y < x or (y - x) >= 10 or y == x or x >= len(queue_vals) or y >= len(queue_vals):
            return await event.reply(
                "First and last number must be within the limits of the number of items on queue and must be less than or equal to 10."
            )
        footer_note = "\n**Queue based on auto-generated filename if you want the actual queue use the command** /queue"
        max_len = 3900 - len(footer_note)
        for file, i in zip(queue_vals[x : y + 1], itertools.count(start=x)):
            v, f, m, n, au = file[2]
            file_name = (
                await qparse(file[0], v, f, n, au[0])
                if not m[1].lower() == "batch."
                else "[Batch]: " + file[0]
            )
            entry_line = f"{i}. `{file_name}`\n\n"
            if len(rply) + len(entry_line) > max_len:
                rply += "… (truncated)\n"
                break
            rply += entry_line
        if rply:
            rply += footer_note

    except Exception as exc:
        rply = "__An error occurred.__"
        await logger(exc)
    return await event.reply(rply or "`Nothing to display.`")


async def enleech(event, args: str, client, direct=False):
    """
    Adds a link or torrent link to encoding queue:
        Requires a reply to link or the link as argument
        can also add consecutive items to queue by replying
        to the first link and a number of how many links to add to queue
    Accepts the following flags:
        -da Disables anilist for the item
        -f filter (only use if familiar with filter format)
        -rm what_to_remove (keyword to remove from torrent file_name)
        -n new_filename.mp4 (rename the processed file.)
        -tc caption_tag (tag caption type as…)
        -tf file_tag (tag file_as)
        -v number (tag according to version number)
        -pre preset_name (use saved named preset from /preset)
    Both flags override /filter & /v

    :: filter format-
        what_to_remove\\ntag_file_as\\ntag_caption_as
    ::
    """
    chat_id = event.chat_id
    user_id = event.sender_id
    if not (user_is_allowed(user_id) or direct):
        return
    if not _bot.sas:
        return await event.reply(
            "⚠️ **Direct link and torrent processing is currently disabled on this backend.**\n"
            "Please upload or forward media files directly."
        )
    anilist = True
    cust_fil = cust_v = str()
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    spoiler_flag = None
    wm_flag = None
    mode = "None"
    o_args = None
    queue = get_queue()
    topic_id = None
    invalid_msg = "`Invalid torrent/direct link`"
    no_uri_msg = (
        "`uhm you need to reply to or send command alongside a uri/direct link`"
    )
    no_dl_spt_msg = "`File to download is…\neither not a video\nor is a batch torrent which is currently not supported.`"
    ukn_err_msg = "`An unknown error occurred, might an internal issue with aria2.\nCheck logs for more info`"
    if args:
        o_args = args
        flag, args = get_args(
            "-f",
            "-rm",
            "-n",
            "-tc",
            "-tf",
            "-v",
            "-pre",
            "-target",
            ["-da", "store_false"],
            ["-spoiler", "store_true"],
            ["-wm", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += str().join(
                f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
            )
        else:
            cust_fil = str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        force_name = flag.n
        preset_name, pre_err = _resolve_preset_flag_name(flag)
        if pre_err:
            return await event.reply(pre_err)
        target_size_bytes, target_size_label, t_err = _resolve_target_size_flag(flag)
        if t_err:
            return await event.reply(t_err)
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
    if getattr(event.reply_to, "forum_topic", None):
        topic_id = (
            top if (top := event.reply_to.reply_to_top_id) else event.reply_to_msg_id
        )
    pause_token = None
    try:
        if event.is_reply and not direct and topic_id != event.reply_to_msg_id:
            rep_event = await event.get_reply_message()
            if rep_event.file:
                await event.reply("**Warning:** `Use /add for files instead.`")
                return await addqueue(event, o_args, client)
            if args:
                if not args.isdigit():
                    return await event.reply(
                        f"**Yeah No.**\n`Error: expected a number but received '{args}'.`"
                    )
                args = int(args)
                msg = None
                for _none, _id in zip(
                    range(args), itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            f"Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    if not (is_url(uri) or is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    file = await get_leech_name(uri)
                    if file.error:
                        await event2.reply(f"`{file.error}`")
                        await asyncio.sleep(10)
                        continue
                    if not is_video_file(file.name):
                        await event2.reply(no_dl_spt_msg)
                        await asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with queue_lock:
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                        if not already_in_queue:
                            if pause_token is None:
                                pause_token = acquire_pause_lease(dl_pause)
                            queue.update(
                                {
                                    (chat_id, event2.id): [
                                        file.name,
                                        (user_id, None),
                                        (
                                            cust_v or get_v(),
                                            cust_fil or get_f(),
                                            ("aria2", mode),
                                            force_name,
                                            (anilist, uri),
                                        ),
                                    ]
                                }
                            )
                            _attach_queue_meta(
                                (chat_id, event2.id),
                                size_bytes=int(getattr(file, "size", 0) or 0),
                                preset=preset_name,
                                target_size_bytes=target_size_bytes,
                                target_size_label=target_size_label,
                                spoiler=spoiler_flag,
                                watermark=wm_flag,
                            )
                            q_len = len(queue)
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await asyncio.sleep(5)
                        continue
                    await save2db()

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{q_len - 1}`\n`Please Wait , Encode will start soon`",
                    )
                    await asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    track_background_task(
                        listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await event.reply(no_uri_msg)
        if not (is_url(uri) or is_magnet(uri)):
            return await event.reply(invalid_msg)
        file = await get_leech_name(uri)
        if file.error:
            return await event.reply(f"`{file.error}`")
        if not is_video_file(file.name):
            return await event.reply(no_dl_spt_msg)
        already_in_queue = False
        async with queue_lock:
            for item in queue.values():
                if file.name in item:
                    already_in_queue = True
                    break
            if not already_in_queue:
                queue.update(
                    {
                        (chat_id, event.id): [
                            file.name,
                            (user_id, None),
                            (
                                cust_v or get_v(),
                                cust_fil or get_f(),
                                ("aria2", mode),
                                force_name,
                                (anilist, uri),
                            ),
                        ]
                    }
                )
                _attach_queue_meta(
                    (chat_id, event.id),
                    size_bytes=int(getattr(file, "size", 0) or 0),
                    preset=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler=spoiler_flag,
                    watermark=wm_flag,
                )
        if already_in_queue:
            return await event.reply(
                "**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**"
            )
        await save2db()
        if len(queue) > 1 or bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{len(queue)-1}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                track_background_task(
                    listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await logger(e)
        release_pause_lease_now(pause_token)
        return await event.reply(f"An error Occurred:\n - {e}")
    finally:
        release_pause_lease_now(pause_token)


async def enleech2(event, args: str, client, direct=False):
    """
    Adds a torrent link to encoding queue using qbittorrent:
        Requires a reply to link or the link as argument
        can also add consecutive items to queue by replying
        to the first link and a number of how many links to add to queue
        (doesn't work if -b is specified)
    Accepts the following flags:
        -b (To force encode batch)
        -d set name for batch or selected file in batch (useful to avoid duplication)
        -da Disables anilist for the item
        -y (in conjunction with -b) add all batch to queue without preview
        -f filter (only use if familiar with filter format)
        -rm what_to_remove (keyword to remove from torrent file_name)
        -n new_filename.mp4 (rename the processed file.)
        -s (select a file for encoding __ through indexing)
        -tc caption_tag (tag caption type as…)
        -tf file_tag (tag file_as)
        -v number (tag according to version number)
        -pre preset_name (use saved named preset from /preset)
    Both flags override /filter & /v

    :: filter format-
        what_to_remove\\ntag_file_as\\ntag_caption_as
    ::
    """
    chat_id = event.chat_id
    user_id = event.sender_id
    if not (user_is_allowed(user_id) or direct):
        return
    if not _bot.sqs:
        return await event.reply(
            "⚠️ **Torrent processing (qBittorrent) is currently disabled on this backend.**\n"
            "Please upload or forward media files directly."
        )
    anilist = True
    cust_fil = cust_v = flag = str()
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    spoiler_flag = None
    wm_flag = None
    queue = get_queue()
    invalid_msg = "`Invalid torrent/direct link`"
    mode = "None"
    no_uri_msg = (
        "`uhm you need to reply to or send command alongside a uri/direct link`"
    )
    no_bt_spt_msg = "`Torrent is a batch torrent.\nTo add to queue use -b`"
    no_fl_spt_msg = "`File is not a video.`"
    or_event = event
    topic_id = None
    if args:
        flag, args = get_args(
            "-d",
            "-f",
            "-rm",
            "-n",
            "-s",
            "-tc",
            "-tf",
            "-v",
            "-pre",
            "-target",
            ["-b", "store_true"],
            ["-da", "store_false"],
            ["-y", "store_true"],
            ["-spoiler", "store_true"],
            ["-wm", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += str().join(
                f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
            )
        else:
            cust_fil = str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        force_name = flag.n
        preset_name, pre_err = _resolve_preset_flag_name(flag)
        if pre_err:
            return await event.reply(pre_err)
        target_size_bytes, target_size_label, t_err = _resolve_target_size_flag(flag)
        if t_err:
            return await event.reply(t_err)
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        if flag.s and not flag.s.isdigit():
            return await event.reply("`Value for '-s' arg has to be digit.`")
    if getattr(event.reply_to, "forum_topic", None):
        topic_id = (
            top if (top := event.reply_to.reply_to_top_id) else event.reply_to_msg_id
        )
    pause_token = None
    try:
        if event.is_reply and not direct and topic_id != event.reply_to_msg_id:
            rep_event = await event.get_reply_message()
            if rep_event.file:
                return await event.reply("**Error:** `Use /add for files instead.`")
            if args:
                if not args.isdigit():
                    return await event.reply(
                        f"**Yeah No.**\n`Error: expected a number but received '{args}'.`"
                    )
                if flag.b and not flag.y:
                    await event.reply(
                        "Warning: '-b' flag ignored!\nAdd -y to bypass this warning."
                    )
                if flag.s and not flag.y:
                    await event.reply(
                        "Warning: '-s' flag ignored!\nAdd -y to bypass this warning."
                    )
                args = int(args)
                msg = None
                for _none, _id in zip(
                    range(args), itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            f"Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    if not (is_url(uri) or is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    file = await get_torrent(uri)
                    if file.error:
                        await event2.reply(file.error)
                        await asyncio.sleep(10)
                        continue
                    if (flag.b and flag.y) and file.count > 1:
                        file.name = flag.d or file.name
                        mode = "Batch."
                        force_name = None
                    elif (flag.s and flag.y) and file.count > 1:
                        if (ind := int(flag.s)) > (file.count - 1):
                            await event2.reply(
                                f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                                f"Total files in folder :- {file.count}`"
                            )
                            await asyncio.sleep(5)
                            continue
                        if not is_video_file(file.file_list[ind]):
                            await event2.reply("'-s': " + no_fl_spt_msg)
                            await asyncio.sleep(5)
                            continue
                        mode = f"Select. {flag.s}"
                        file.name = flag.d or (file.file_list[ind].split("/"))[-1]
                    if file.count > 1 and not (flag.b and flag.y):
                        await event2.reply(no_bt_spt_msg)
                        await asyncio.sleep(3)
                        continue
                    if not is_video_file(file.name):
                        await event2.reply(no_fl_spt_msg)
                        await asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with queue_lock:
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await asyncio.sleep(5)
                        continue
                    if file.count > 1 and (flag.b and flag.y):
                        result = await batch_preview(
                            event2,
                            file,
                            chat_id,
                            event2.id,
                            cust_v or get_v(),
                            cust_fil or get_f(),
                            user=user_id,
                            select_all=flag.y,
                        )
                        if not result:
                            await event2.reply(
                                "'-b': `Not added to queue due to unknown error!`"
                            )
                            await asyncio.sleep(5)
                            continue
                    async with queue_lock:
                        if pause_token is None:
                            pause_token = acquire_pause_lease(dl_pause)
                        queue.update(
                            {
                                (chat_id, event2.id): [
                                    file.name,
                                    (user_id, None),
                                    (
                                        cust_v or get_v(),
                                        cust_fil or get_f(),
                                        ("qbit", mode),
                                        force_name,
                                        (anilist, uri),
                                    ),
                                ]
                            }
                        )
                        _attach_queue_meta(
                            (chat_id, event2.id),
                            preset=preset_name,
                            target_size_bytes=target_size_bytes,
                            target_size_label=target_size_label,
                            spoiler=spoiler_flag,
                            watermark=wm_flag,
                        )
                        q_len = len(queue)
                    await save2db()

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{q_len - 1}`\n`Please Wait , Encode will start soon`",
                    )
                    await asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    track_background_task(
                        listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await event.reply(no_uri_msg)
        if not (is_url(uri) or is_magnet(uri)):
            return await event.reply(invalid_msg)
        file = await get_torrent(uri)
        if file.error:
            return await event.reply(f"`{file.error}`")
        if flag and flag.b and file.count > 1:
            file.name = flag.d or file.name
            mode = "Batch."
            force_name = None
        elif flag and flag.s and file.count > 1:
            if (ind := int(flag.s)) > (file.count - 1):
                return await event.reply(
                    f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                    f"Total files in folder :- {file.count}`"
                )
            if not is_video_file(file.file_list[ind]):
                return await event.reply("'-s': " + no_fl_spt_msg)
            mode = f"Select. {flag.s}"
            file.name = flag.d or (file.file_list[ind].split("/"))[-1]
        elif file.count > 1:
            return await event.reply(no_bt_spt_msg)
        elif not is_video_file(file.name):
            return await event.reply(no_fl_spt_msg)
        already_in_queue = False
        async with queue_lock:
            for item in queue.values():
                if file.name in item:
                    already_in_queue = True
                    break
        if already_in_queue:
            return await event.reply(
                "**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**"
            )
        if file.count > 1 and (flag and flag.b):
            result = await batch_preview(
                event,
                file,
                chat_id,
                event.id,
                cust_v or get_v(),
                cust_fil or get_f(),
                user=user_id,
                select_all=flag.y,
            )
            if not result:
                return await or_event.delete()
        async with queue_lock:
            queue.update(
                {
                    (chat_id, event.id): [
                        file.name,
                        (user_id, None),
                        (
                            cust_v or get_v(),
                            cust_fil or get_f(),
                            ("qbit", mode),
                            force_name,
                            (anilist, uri),
                        ),
                    ]
                }
            )
            _attach_queue_meta(
                (chat_id, event.id),
                preset=preset_name,
                target_size_bytes=target_size_bytes,
                target_size_label=target_size_label,
                spoiler=spoiler_flag,
                watermark=wm_flag,
            )
        await save2db()
        if len(queue) > 1 or bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{len(queue)-1}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                track_background_task(
                    listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await logger(e)
        release_pause_lease_now(pause_token)
        return await event.reply(f"An error Occurred.\n - {e}")
    finally:
        release_pause_lease_now(pause_token)


async def enselect(event, args, client):
    """
    Select files in batch to encode or skip;
    flags:
        --all "enable" or "disable"
            select or deselect all files in a batch respectively.
        -e with a list of file_ids to encode
        -d with a list of file_ids to skip
    file_ids:- numbers next to the files in batch preview
    list:- numbers separated by spaces (must be in quotes)
    *Requires a batch preview to be active.
    */batch
    """
    user = event.sender_id
    if not (user_is_owner(user) or user == get_previewer()):
        return await try_delete(event)
    preview_list = get_preview(list=True)
    preview_queue = get_preview()
    if not preview_list:
        return await event.reply("`Nothing to Select.`")
    try:
        flag, args = get_args("-e", "-d", "--all", to_parse=args, get_unknown=True)
        if not (flag.d or flag.e or flag.all):
            return await event.reply(f"`{enselect.__doc__}`")
        err = str()
        msg = str()
        sall = None
        if flag.all:
            if flag.all.casefold() == "disable":
                msg = "`Unselected all files.`"
                sall = 0
            elif flag.all.casefold() == "enable":
                msg = "`Selected all files`"
                sall = 1
            else:
                return await event.reply(f"`Invalid argument '{flag.all}' for --all.`")
            for i in list(preview_queue.keys()):
                v = preview_queue.get(i)
                if v != 3:
                    preview_queue.update({i: sall})
            reply = await event.reply(msg)
            await asyncio.sleep(10)
            await reply.delete()
            return await try_delete(event)
        if flag.e:
            if valid_range(flag.e):
                _start, _end = map(int, flag.e.split("-"))
                enable_list = [str(x) for x in range(_start, (_end + 1))]
            else:
                enable_list = flag.e.split() if "," not in flag.e else flag.e.split(",")
            msg += "**Will Encode:**\n"
            for i in enable_list:
                i = int(i) if i.isdigit() else i
                v = preview_queue.get(i, False)
                if v is False:
                    err += f"'{i}' - doesn't exist/not a valid index number.\n\n"
                elif v == 3:
                    err += (
                        f"{i} - `{preview_list[i].split('/')[-1]}` is not a video.\n"
                        "   State cannot be changed for non videos.\n\n"
                    )
                else:
                    preview_queue.update({i: 1})
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{sdict.get(v)}'"
                    msg += "\n\n"
            msg += "\n"
        if flag.d:
            if valid_range(flag.d):
                _start, _end = map(int, flag.d.split("-"))
                disable_list = [str(x) for x in range(_start, (_end + 1))]
            else:
                disable_list = (
                    flag.d.split() if "," not in flag.d else flag.d.split(",")
                )
            msg += "**Will Skip:-**\n"
            for i in disable_list:
                i = int(i) if i.isdigit() else i
                v = preview_queue.get(i, False)
                if v is False:
                    err += f"'{i}' - doesn't exist/not a valid index number.\n\n"
                elif v == 3:
                    err += (
                        f"{i} - `{preview_list[i].split('/')[-1]}` is not a video.\n"
                        "   State cannot be changed for non videos.\n\n"
                    )
                else:
                    preview_queue.update({i: 0})
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{sdict.get(v)}'"
                    msg += "\n\n"
        if err:
            msg += "\n**Errors:**\n"
            msg += err

        replies = []
        for msg_ in await split_text(msg):
            reply = await event.reply(msg_)
            replies.append(reply)
        await asyncio.sleep(10)
        for reply in replies:
            await try_delete(reply)
        await try_delete(event)
    except Exception as exc:
        await logger(exc)


async def pencode(message, args=None, sender_id=None, flag=None):
    try:
        if not (message.from_user or sender_id):
            await msg_sleep_delete(message, f"`{enquip4()}`", time=20)
            return False
        chat_id = extract_chat_id(message)
        if not chat_id:
            return False
        sender_id = sender_id or message.from_user.id
        if sender_id != chat_id and not get_var("groupenc"):
            await msg_sleep_delete(
                message,
                "**Pm me with files to encode instead\nOR\nSend** `/groupenc on` **to turn on group encoding!**\n__This message will self destruct in 10 seconds__",
            )
            return False
        if not (user_is_allowed(chat_id) or user_is_allowed(sender_id)):
            await message.delete()
            return False
        if message.document:
            if message.document.mime_type not in video_mimetype:
                return False
        xxx = None
        if get_queue() or bot_is_paused():
            xxx = await tg_gate.send_status_message(chat_id, message, "`Adding To Queue`", max_wait=2.0)
        name = get_filename(message)
        is_duplicate = False
        queue_pos = -1
        async with queue_lock:
            queue = get_queue()
            for item in queue.values():
                if name in item:
                    is_duplicate = True
                    break
            if not is_duplicate:
                anilist = True
                cust_fil = cust_v = str()
                force_name = None
                preset_name = None
                target_size_bytes = None
                target_size_label = None
                spoiler_flag = None
                wm_flag = None
                uri = None
                if args:
                    if not flag:
                        flag, args = get_args(
                            ["-da", "store_false"],
                            "-f",
                            "-rm",
                            "-n",
                            "-tc",
                            "-tf",
                            "-v",
                            "-pre",
                            "-target",
                            ["-spoiler", "store_true"],
                            ["-wm", "store_true"],
                            to_parse=args,
                            get_unknown=True,
                        )
                    if flag.rm or flag.tc or flag.tf:
                        cust_fil = flag.rm or "disabled__"
                        cust_fil += str().join(
                            f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
                        )
                    else:
                        cust_fil = str_esc(flag.f)
                    anilist = flag.da
                    cust_v = flag.v
                    force_name = flag.n
                    preset_name, pre_err = _resolve_preset_flag_name(flag)
                    if pre_err:
                        if xxx:
                            await edit_message(xxx, pre_err, force=True, min_interval=0.0)
                        else:
                            await reply_message(message, pre_err, quote=True)
                        return False
                    target_size_bytes, target_size_label, t_err = _resolve_target_size_flag(flag)
                    if t_err:
                        if xxx:
                            await edit_message(xxx, t_err, force=True, min_interval=0.0)
                        else:
                            await reply_message(message, t_err, quote=True)
                        return False
                    if getattr(flag, "spoiler", False):
                        spoiler_flag = True
                    if getattr(flag, "wm", False):
                        wm_flag = True
                queue.update(
                    {
                        (chat_id, message.id): [
                            name,
                            (sender_id, None),
                            (
                                cust_v or get_v(),
                                cust_fil or get_f(),
                                ("tg", "None"),
                                force_name,
                                (anilist, uri),
                            ),
                        ]
                    }
                )
                m_obj = getattr(message, "video", None) or getattr(message, "document", None)
                dur_val = getattr(m_obj, "duration", 0) if m_obj is not None else 0
                sz_val = getattr(m_obj, "file_size", 0) if m_obj is not None else 0
                _attach_queue_meta(
                    (chat_id, message.id),
                    size_bytes=int(sz_val or 0),
                    media_seconds=float(dur_val or 0),
                    preset=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler=spoiler_flag,
                    watermark=wm_flag,
                )
                queue_pos = len(queue) - 1

        if not is_duplicate:
            await save2db()

        if is_duplicate:
            if xxx:
                try:
                    await tg_gate.execute(xxx.edit, "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**", max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
                return False
            try:
                await tg_gate.execute(message.reply, "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**", max_retries=1, max_wait=2.0, raise_on_flood=False)
            except Exception:
                pass
            return False

        if queue_pos > 0 or bot_is_paused():
            text = (
                f"**Added To Queue ⏰, POS:** `{queue_pos}` \n`Please Wait , Encode will start soon`"
            )
            if xxx:
                try:
                    await tg_gate.execute(xxx.edit, text, max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
            elif tg_gate.get_flood_wait_remaining() == 0:
                try:
                    await tg_gate.execute(message.reply, text, max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
        await add_multi(message, args, sender_id, flag)
        return True
    except Exception as exc:
        await logger(exc)
        return False


async def add_multi(message, args, sender_id, flag):
    if args and args.isdigit():
        args = int(args) - 1
        if args < 1:
            return
        else:
            args = str(args)
        media = await message._client.get_messages(message.chat.id, message.id + 1)
        if media.empty or not (media.document or media.video):
            return

        async def _delayed_pencode_multi():
            await asyncio.sleep(3)
            await pencode(media, args, sender_id, flag)

        track_background_task(
            _delayed_pencode_multi(),
            name="pencode_multi",
        )
        return


async def addqueue(event, args, client):
    """
    Add replied video to queue with args
    Accepts the same argument as /l
    can also be used to reuse a leech command
        if user is OWNER
    """
    user_id = event.sender_id
    if not user_is_allowed(user_id):
        return
    if not event.is_reply:
        return await event.reply("Command needs to be a replied message.")
    try:
        event_2 = await event.get_reply_message()
        if event_2.file:
            media = await client.get_messages(event.chat_id, event_2.id)
            if media.empty:
                return await event.reply("Try again!")
            await pencode(media, args, user_id)
            return
        if not user_is_owner(user_id):
            return
        command, args = (
            event_2.text.split(maxsplit=1)
            if (event_2.text and len(event_2.text.split()) > 1)
            else (event_2.text, None)
        )
        if not (command and check_cmds(command, "/l", "/ql", "/qbleech", "/leech")):
            return await event.reply(addqueue.__doc__)
        if check_cmds(command, "/l", "/leech"):
            track_background_task(enleech(event_2, args, client, True), name="addqueue_enleech")
        elif check_cmds(command, "/ql", "/qbleech"):
            track_background_task(enleech2(event_2, args, client, True), name="addqueue_enleech2")
    except Exception as exc:
        await logger(exc)
    finally:
        await try_delete(event)


async def clearqueue(event, args, client):
    """
    Clears an item or all items from queue
    Now requires an argument to prevent accidents.
        - pass a number or a range of numbers representing a queue item or queue items to remove __(check with queue)__
        - pass 'all' (not case sensitive) remove all 'pending' queue items
            if bot is paused, removes all queue items.
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    if not args:
        return await event.reply(f"`{clearqueue.__doc__}`")

    btch_clr_msg = "**Cleared the following files from queue:**\n"
    queue = get_queue()
    msg = None

    def _is_active_protected(q_map, target_key):
        active_id = getattr(einfo, "queue_id", None)
        if active_id is not None and active_id in q_map:
            return target_key == active_id
        if not _bot.paused and q_map:
            return target_key == list(q_map.keys())[0]
        return False

    def _cleanup_cleared_job_state(keys_to_clean: list) -> None:
        from bot.workers.auto import transcode
        from bot.workers.downloaders.dl_helpers import cancel_prefetch

        for key in keys_to_clean:
            _bot.queue_meta.pop(key, None)
            _bot.job_map_overrides.pop(key, None)
            transcode._job_attempts.pop(key, None)
            if isinstance(key, tuple) and len(key) == 2:
                str_colon = f"{key[0]}:{key[1]}"
                str_tup = str(key)
                _bot.job_map_overrides.pop(str_colon, None)
                _bot.job_map_overrides.pop(str_tup, None)
                transcode._job_attempts.pop(str_colon, None)
                transcode._job_attempts.pop(str_tup, None)
            cancel_prefetch(target_qid=key)

    async def _execute_clear_all(actor_id: int) -> tuple[str, int]:
        cleared_lines: list[str] = []
        cleared_keys = []
        async with queue_lock:
            for key, idx_n in zip(list(queue.keys()), itertools.count(start=1)):
                val = queue.get(key)
                if not val:
                    continue
                if _is_active_protected(queue, key):
                    continue
                adder = val[1][0]
                if not user_is_owner(actor_id) and actor_id != adder:
                    continue
                cleared_lines.append(f"{idx_n}. {val[0]}")
                queue.pop(key, None)
                cleared_keys.append(key)
        _cleanup_cleared_job_state(cleared_keys)
        for key in cleared_keys:
            await clean_batch(key=key)
        await save2db()
        await save2db("batches")
        if not cleared_lines:
            return "<b>ℹ️ Nothing was cleared</b> (only active or unowned jobs remained).", 0
        summary = f"<b>🧹 Cleared <code>{len(cleared_lines)}</code> job(s) from queue:</b>\n"
        if len(cleared_lines) > 5:
            shown: list[str] = []
            char_budget = 0
            for ln in cleared_lines[:25]:
                short_ln = ln[:160] + ("…" if len(ln) > 160 else "")
                escaped_len = len(html_escape(short_ln)) + 1
                if shown and char_budget + escaped_len > 3200:
                    break
                shown.append(short_ln)
                char_budget += escaped_len
            rem_cnt = len(cleared_lines) - len(shown)
            if rem_cnt > 0:
                shown.append(f"… and +{rem_cnt} more")
            summary += expandable_quote("\n".join(shown))
        else:
            summary += "\n".join(
                f"• <code>{html_escape(line[:500] + ('…' if len(line) > 500 else ''))}</code>"
                for line in cleared_lines
            )
        return summary, len(cleared_lines)

    raw_tokens = str(args or "").split()
    force_confirm = any(t.lower() in ("-y", "--yes", "--force") for t in raw_tokens)
    clean_args = " ".join(t for t in raw_tokens if t.lower() not in ("-y", "--yes", "--force")).strip()
    if not clean_args:
        return await event.reply(f"`{clearqueue.__doc__}`")
    args = clean_args

    async with queue_lock:
        q_len = len(queue)
    if q_len == 0:
        return await event.reply("`No Queued items.`")
    if args.isdigit():
        i = int(args)
        async with queue_lock:
            if i < 0 or i >= len(queue):
                return await event.reply("Enter a valid queue number")
            key = list(queue.keys())[i]
            q_values = list(queue.values())[i]
            adder = q_values[1]
            if _is_active_protected(queue, key):
                return await event.reply(
                    "`Cannot clear the currently executing job.`"
                )
            if not user_is_owner(user) and user != adder[0]:
                return await event.reply(
                    "You didn't add this to queue so you can't remove it!"
                )
            queue.pop(key, None)
        _cleanup_cleared_job_state([key])
        await clean_batch(key=key)
        await event.reply(f"`{q_values[0]}` has been removed from queue")
        await save2db()
        return await save2db("batches")
    if "-" in args and not valid_range(args):
        return await event.reply("Send a valid range of numbers")
    elif "-" in args:
        x, y = map(int, args.split("-"))
        cleared_items: list[str] = []
        cleared_keys = []
        skipped_active = False
        async with queue_lock:
            keys_list = list(queue.keys())
            if x < 0 or y < x or x >= len(keys_list) or y >= len(keys_list):
                return await event.reply("Given range is more than total items on queue ")
            for key, i in zip(keys_list[x : y + 1], itertools.count(start=1)):
                val = queue.get(key)
                if not val:
                    continue
                if _is_active_protected(queue, key):
                    skipped_active = True
                    continue
                adder = val[1][0]
                if not user_is_owner(user) and user != adder:
                    continue
                cleared_items.append("{0}. `{1}`\n".format(i, val[0]))
                queue.pop(key, None)
                cleared_keys.append(key)
        _cleanup_cleared_job_state(cleared_keys)
        for key in cleared_keys:
            await clean_batch(key=key)
        if not cleared_items:
            if skipped_active:
                return await event.reply("`Cannot clear the currently executing job.`")
            return await event.reply("`Nothing was cleared.`")
        reply = ""
        shown_cnt = 0
        for item_ln in cleared_items[:25]:
            short_item = (item_ln[:180].rstrip("\n") + "…\n") if len(item_ln) > 180 else item_ln
            if reply and len(btch_clr_msg) + len(reply) + len(short_item) > 3400:
                break
            reply += short_item
            shown_cnt += 1
        if len(cleared_items) > shown_cnt:
            reply += f"\n_(… and +{len(cleared_items) - shown_cnt} more)_"
        if skipped_active:
            reply += "\n_(Skipped active running job.)_"
        msg = await event.reply(btch_clr_msg + reply)
    elif args.casefold() == "all":
        if not force_confirm:
            async with queue_lock:
                eligible = sum(
                    1
                    for k, v in queue.items()
                    if v and not _is_active_protected(queue, k) and (user_is_owner(user) or user == v[1][0])
                )
            if eligible == 0:
                return await reply_message(
                    event,
                    "<b>ℹ️ No clearable pending jobs</b> (active or unowned jobs are protected).",
                    quote=True,
                    parse_mode="html",
                )

            async def _on_clear_all(query, _entry):
                res_html, _ = await _execute_clear_all(user)
                await edit_message(query, res_html, buttons=[], force=True, min_interval=0.0, parse_mode="html")

            token = create_confirmation_token("clear_all", user, extract_chat_id(event), on_confirm=_on_clear_all)
            return await reply_message(
                event,
                f"<b>⚠️ Confirm Clear All Queue</b>\nThis will remove <code>{eligible}</code> pending job(s) from the queue.\n\n<i>Tip: Pass <code>/clear all -y</code> to skip confirmation. Expires in 60s.</i>",
                quote=True,
                buttons=build_confirm_keyboard(token, f"🗑 Clear {eligible} Job(s)"),
                parse_mode="html",
            )

        res_html, cleared_cnt = await _execute_clear_all(user)
        if not cleared_cnt:
            return await reply_message(event, res_html, quote=True, parse_mode="html")
        msg = await reply_message(event, res_html, quote=True, parse_mode="html")
    elif not args.isdigit():
        return await event.reply(
            "`Pass a number/range/all for an item/items on queue to be removed.`"
        )

    await save2db()
    await save2db("batches")
    await asyncio.sleep(7)
    await try_delete(event)
    if msg:
        await try_delete(msg)
    return


async def edit_batch(event, args, client):
    """
    Command for viewing queued batches;
    args:
        None - view number of queued batches
        queue number (id) of the batch :- check with /queue
            - enables live preview for the batch.
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    batch_queue = get_bqueue()
    queue = get_queue()
    try:
        if not batch_queue:
            return await event.reply("`There are no queued batches.`")
        if not args:
            return await event.reply(
                f"There are `{len(batch_queue)}` queued batches."
                "\nTo view, pass the queue number of the batch on the original queue."
            )
        async with queue_lock:
            if not (args.isdigit() and int(args) < len(queue)):
                return await event.reply(f"`{edit_batch.__doc__}`")
            idx = int(args)
            key = list(queue.keys())[idx]
            item = queue.get(key)
        if not item:
            return await event.reply(f"'{args}' - item no longer in queue")
        name, s_msg, vfm = item
        if not (user_is_owner(user) or user == s_msg[0]):
            return await event.reply("`This batch wasn't added to queue by you.`")
        v, f, m, n, au = vfm
        if not (value := batch_queue.get(key)):
            return await event.reply(f"'{idx}' - not a batch queue item")
        result = await batch_preview(event, value[0], key[0], key[1], v, f, reuse=True)
        if result:
            return await event.reply(f"Edited batch:- `{name}` successfully!")
        else:
            return await try_delete(event)
    except Exception as exc:
        await logger(exc)


async def edit_queue(event, args, client):
    """
    Edit configuration of items already in queue:
    arguments:
        -f <filter> (*raw filter) [low priority]
            to disable filter pass *'None'
        -a enable anilist (Higher priority)
        -d "new file name for item in queue"
        -da disable anilist (Lower priority)
        -n outputfile.mkv to force an output filename
        -q <int> (id of queue item to edit)
            can be checked with /queue command
            can also be passed without flags
        -rm <filter> (what_to_remove)
        -tc <filter> (tag_caption_as)
        -tf <filter> (tag_file_as)
        -u (for debugging) change uri
        -v <version> (tag file with version)
            to disable versioning pass 'None'

    *raw filter format:-
    what_to_remove\\ntag_file_as\\ntag_caption_as

    *passing 'off' and 'disable' also serve as a method to disable
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return
    queue = get_queue()
    if not queue:
        return await event.reply("`No items on queue.`")
    try:
        cust_fil = cust_v = str()
        flag, args = get_args(
            ["-a", "store_true"],
            "-d",
            ["-da", "store_true"],
            ["-e", "store_true"],
            "-f",
            "-n",
            "-q",
            "-rm",
            "-tc",
            "-tf",
            "-u",
            "-v",
            to_parse=args,
            get_unknown=True,
        )
        args = flag.q or args
        if not args or not args.isdigit():
            return await event.reply(
                "Queue id must be a digit\n\n" f"**HELP:**\n`{edit_queue.__doc__}`"
            )
        idx = int(args)

        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += str().join(
                f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
            )
        else:
            cust_fil = str_esc(flag.f)
        cust_v = flag.v
        async with queue_lock:
            if idx >= len(queue):
                return await event.reply("`Kindly pass a valid queue number.`")
            key = list(queue.keys())[idx]
            file_name, s_msg, v_f_m = list(queue.values())[idx]
            if not (user_is_owner(user) or user == s_msg[0]):
                return await event.reply("`This item wasn't added to queue by you.`")
            v, f, m, n, au = v_f_m
            anilist, uri = au
            if flag.a:
                anilist = True
            elif flag.da:
                anilist = False
            if flag.f and flag.f.casefold() in ("none", "disable", "off"):
                cust_fil = f = None
            if flag.v and flag.v.casefold() in ("none", "disable", "off"):
                cust_v = v = None
            uri = flag.u or uri
            queue.update(
                {
                    key: [
                        flag.d or file_name,
                        s_msg,
                        (cust_v or v, cust_fil or f, m, flag.n or n, (anilist, uri)),
                    ]
                }
            )
        await save2db()
        await save2db("batches")
        await event.reply("`Edited queued item successfully.`")
    except Exception as e:
        await event.reply(f"An error occurred\n  - {str(e)}")
        await logger(e)


async def promote_queue(event, args, client=None):
    """
    Promote a pending queue item to run next (position 1, right after the active job).
    Arguments:
        <idx> - 1-based pending queue number displayed by /queue (index 0 is active)
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    raw_args = str(args or "").strip()
    if not raw_args:
        return await event.reply(f"`{promote_queue.__doc__}`")

    flag, rest = get_args("-f", to_parse=raw_args, get_unknown=True)
    idx_str = (flag.f or rest or "").strip()
    if not idx_str.isdigit():
        return await event.reply("`Queue id must be a valid integer (1 or higher).`")

    target_idx = int(idx_str)
    pos1_changed = False
    promoted_name = None
    insert_at = 1

    async with queue_lock:
        queue = get_queue()
        if not queue:
            return await event.reply("`No items in queue.`")
        keys = list(queue.keys())
        active_id = getattr(einfo, "queue_id", None)
        if target_idx == 0 or (0 <= target_idx < len(keys) and keys[target_idx] == active_id):
            return await event.reply("`Cannot promote index 0 or the currently executing job.`")
        if target_idx < 1 or target_idx >= len(keys):
            upper = len(keys) - 1
            hint = f"(1..{upper})" if upper >= 1 else "(no pending items)"
            return await event.reply(f"`Kindly pass a valid pending queue number {hint}.`")

        target_key = keys[target_idx]
        if active_id is not None and active_id in keys:
            dest_pos = keys.index(active_id) + 1
        else:
            dest_pos = 1

        if target_idx == dest_pos:
            return await event.reply(f"`'{queue[target_key][0]}' is already next in queue.`")

        old_next_key = keys[dest_pos] if dest_pos < len(keys) else None
        items = list(queue.items())
        moved_item = items.pop(target_idx)
        insert_at = dest_pos - 1 if target_idx < dest_pos else dest_pos
        items.insert(insert_at, moved_item)
        queue.clear()
        queue.update(items)
        promoted_name = moved_item[1][0]
        pos1_changed = old_next_key != target_key

    if pos1_changed:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch
        cancel_prefetch(force=False, preserve_ready=True)

    await save2db()
    await event.reply(f"`Promoted '{promoted_name}' to position {insert_at} (next up).`")


def _sort_key_metric(key, val, meta_map: dict, mode: str, descending: bool):
    """Build total-order sort key ensuring missing size/duration metrics always stay at the tail."""
    if mode == "name":
        return str(val[0] or "").casefold()
    meta = meta_map.get(key) if isinstance(meta_map.get(key), dict) else {}
    raw_val = meta.get("size_bytes") if mode == "size" else meta.get("media_seconds")
    try:
        num = float(raw_val or 0.0)
    except (ValueError, TypeError):
        num = 0.0
    if num <= 0:
        return (1, 0.0, str(val[0] or "").casefold())
    return (0, -num if descending else num, str(val[0] or "").casefold())


async def sort_queue(event, args, client=None):
    """
    Sort pending queue items without disturbing index 0 or the active job.
    Usage: `/sortq size|dur|name [asc|desc]`
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    tokens = [t.strip().lower() for t in str(args or "").split() if t.strip()]
    key_aliases = {
        "size": "size",
        "sz": "size",
        "dur": "dur",
        "duration": "dur",
        "name": "name",
        "alpha": "name",
    }
    dir_aliases = {"asc": False, "up": False, "desc": True, "rev": True}

    mode = None
    descending = False
    invalid = False
    for tok in tokens:
        if tok in key_aliases and mode is None:
            mode = key_aliases[tok]
        elif tok in dir_aliases:
            descending = dir_aliases[tok]
        else:
            invalid = True
            break

    if not mode or invalid:
        return await reply_message(
            event,
            "<b>Usage:</b> <code>/sortq size|dur|name [asc|desc]</code>\n"
            "<i>Sorts pending items while preserving index 0 (active job).</i>",
            quote=True,
            parse_mode="html",
        )

    slot1_changed = False
    old_next_key = None
    top_preview: list[str] = []
    pending_count = 0

    async with queue_lock:
        queue = get_queue()
        items = list(queue.items())
        if len(items) <= 2:
            return await reply_message(
                event,
                "<b>ℹ️ Need at least 2 pending items</b> to sort the queue.",
                quote=True,
                parse_mode="html",
            )

        active_id = getattr(einfo, "queue_id", None)
        pinned = [items[0]]
        pinned_keys = {items[0][0]}
        if active_id is not None and active_id not in pinned_keys:
            for k, v in items[1:]:
                if k == active_id:
                    pinned.append((k, v))
                    pinned_keys.add(k)
                    break

        pending = [(k, v) for k, v in items if k not in pinned_keys]
        if len(pending) < 2:
            return await reply_message(
                event,
                "<b>ℹ️ Need at least 2 pending items</b> to sort the queue.",
                quote=True,
                parse_mode="html",
            )
        meta_map = dict(getattr(_bot, "queue_meta", None) or {})
        old_next_key = items[1][0] if len(items) > 1 else None

        if mode == "name":
            pending.sort(key=lambda kv: _sort_key_metric(kv[0], kv[1], meta_map, mode, False), reverse=descending)
        else:
            pending.sort(key=lambda kv: _sort_key_metric(kv[0], kv[1], meta_map, mode, descending))

        rebuilt = pinned + pending
        queue.clear()
        queue.update(rebuilt)
        new_next_key = rebuilt[1][0] if len(rebuilt) > 1 else None
        slot1_changed = old_next_key != new_next_key
        pending_count = len(pending)
        top_preview = [f"{i}. {kv[1][0]}" for i, kv in enumerate(rebuilt[1:6], start=1)]

    if slot1_changed and old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch
        cancel_prefetch(target_qid=old_next_key, preserve_ready=True)

    await save2db()
    order_lbl = "desc" if descending else "asc"
    summary = (
        f"<b>🔀 Sorted <code>{pending_count}</code> pending job(s)</b> "
        f"(<code>{html_escape(mode)} {order_lbl}</code>):\n"
        + expandable_quote("\n".join(top_preview))
    )
    return await reply_message(event, summary, quote=True, parse_mode="html")


async def move_queue(event, args, client=None):
    """
    Move a pending queue item to another pending position (1 or higher).
    Usage: `/move <from_idx> <to_idx>`
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    tokens = [t.strip() for t in str(args or "").split() if t.strip()]
    if len(tokens) != 2 or not (tokens[0].isdigit() and tokens[1].isdigit()):
        return await reply_message(
            event,
            "<b>Usage:</b> <code>/move &lt;from_idx&gt; &lt;to_idx&gt;</code>\n"
            "<i>Indices must be pending slots (&gt;= 1). Index 0 is protected.</i>",
            quote=True,
            parse_mode="html",
        )

    src_idx, dst_idx = int(tokens[0]), int(tokens[1])
    slot1_changed = False
    old_next_key = None
    moved_name = ""

    async with queue_lock:
        queue = get_queue()
        if not queue:
            return await reply_message(event, "<b>ℹ️ Queue is empty.</b>", quote=True, parse_mode="html")
        items = list(queue.items())
        active_id = getattr(einfo, "queue_id", None)
        if src_idx == 0 or dst_idx == 0 or (
            0 <= src_idx < len(items) and items[src_idx][0] == active_id
        ) or (
            0 <= dst_idx < len(items) and items[dst_idx][0] == active_id
        ):
            return await reply_message(
                event,
                "<b>⚠️ Cannot move index 0 or the currently executing job.</b>",
                quote=True,
                parse_mode="html",
            )
        if src_idx < 1 or dst_idx < 1 or src_idx >= len(items) or dst_idx >= len(items):
            upper = len(items) - 1
            return await reply_message(
                event,
                f"<b>⚠️ Indices must be between <code>1</code> and <code>{upper}</code>.</b>",
                quote=True,
                parse_mode="html",
            )
        if src_idx == dst_idx:
            return await reply_message(
                event,
                f"<b>ℹ️ Item <code>#{src_idx}</code> is already at position <code>{dst_idx}</code>.</b>",
                quote=True,
                parse_mode="html",
            )

        old_next_key = items[1][0] if len(items) > 1 else None
        moved_item = items.pop(src_idx)
        items.insert(dst_idx, moved_item)
        queue.clear()
        queue.update(items)
        new_next_key = items[1][0] if len(items) > 1 else None
        slot1_changed = old_next_key != new_next_key
        moved_name = moved_item[1][0]

    if slot1_changed and old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch
        cancel_prefetch(target_qid=old_next_key, preserve_ready=True)

    await save2db()
    return await reply_message(
        event,
        f"<b>↕️ Moved job <code>#{src_idx} → #{dst_idx}</code></b>\n"
        f"<code>{html_escape(moved_name)}</code>",
        quote=True,
        parse_mode="html",
    )


async def queue_dry_run_preview(event, args=None, client=None):
    """
    Preview `Original -> Parsed Output [Preset]` filenames across the queue without touching disk.
    Invoked via `/queue -dry`.
    """
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)

    async with queue_lock:
        items = list(get_queue().items())
        meta_snap = dict(getattr(_bot, "queue_meta", None) or {})

    if not items:
        return await reply_message(event, "<b>📋 Queue is empty.</b>", quote=True, parse_mode="html")

    from bot.utils.preset_utils import get_preset

    active_id = getattr(einfo, "queue_id", None)
    lines: list[str] = []
    budget = 0
    for idx, (key, entry) in enumerate(items[:25]):
        orig_name, _, v_f = entry
        v, f, m, n, au = v_f
        meta = meta_snap.get(key) if isinstance(meta_snap.get(key), dict) else {}
        pre = meta.get("preset")
        pre_cmd = None
        if pre:
            p_info = get_preset(pre)
            if isinstance(p_info, dict):
                pre_cmd = p_info.get("command")
        is_batch = isinstance(m, (list, tuple)) and len(m) > 1 and str(m[1]).lower() == "batch."
        if is_batch:
            parsed_name = f"[Batch] {orig_name}"
        else:
            try:
                if pre_cmd:
                    try:
                        parsed_name = await qparse(orig_name, v, f, n, au[0], cmd_override=pre_cmd)
                    except TypeError:
                        parsed_name = await qparse(orig_name, v, f, n, au[0])
                else:
                    parsed_name = await qparse(orig_name, v, f, n, au[0])
            except Exception:
                parsed_name = str(orig_name)
        pre_tag = f" [{pre}]" if pre else ""
        is_active = (active_id is not None and key == active_id) or (active_id is None and idx == 0)
        prefix_tag = "(Active) " if is_active else ""
        short_orig = str(orig_name)[:65] + ("…" if len(str(orig_name)) > 65 else "")
        short_out = str(parsed_name)[:65] + ("…" if len(str(parsed_name)) > 65 else "")
        row_txt = f"{idx}. {prefix_tag}{short_orig} → {short_out}{pre_tag}"
        esc_len = len(html_escape(row_txt)) + 1
        if lines and budget + esc_len > 3100:
            break
        lines.append(row_txt)
        budget += esc_len

    rem = len(items) - len(lines)
    if rem > 0:
        lines.append(f"… and +{rem} more")

    header = f"<b>🔍 Queue Dry-Run Rename Preview</b> (<code>{len(items)}</code> item(s))\n"
    body = expandable_quote("\n".join(lines)) if len(lines) > 3 else "\n".join(
        f"• <code>{html_escape(ln)}</code>" for ln in lines
    )
    footer = "\n<i>Use /name, /filter, or /setrename to tweak naming before encoding starts.</i>"
    return await reply_message(event, header + body + footer, quote=True, parse_mode="html")
