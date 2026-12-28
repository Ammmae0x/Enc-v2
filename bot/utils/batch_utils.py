import copy

from bot import (
    Button,
    asyncio,
    batch_lock,
    conf,
    errors,
    itertools,
    os,
    pyro_errors,
    queue_lock,
)
from bot.config import _bot

from .ani_utils import qparse
from .bot_utils import (
    encode_job,
    get_bqueue,
    get_preview,
    get_previewer,
    get_queue,
    is_video_file,
    sdict,
)
from .callback_protocol import extract_callback_identity, safe_callback_answer
from .db_utils import save2db
from .log_utils import log, logger
from .msg_utils import edit_message, extract_chat_id, extract_message_id, user_is_owner
from .tg_gate import tg_gate
from .ui_utils import clamp_telegram_caption

STATUS_START = 0
PAGES = 1
PAGE_NO = 1
STATUS_LIMIT = 12
PARSE_STATUS = False
_preview_reservation = asyncio.Lock()
_preview_starting = object()
_preview_message = None


async def clean_batch(args=None, key=None):
    batch_queue = get_bqueue()
    if args is None and key is None:
        return
    if key is not None:
        if batch_lock.owned_by_current_task():
            batch_queue.pop(key, None)
        else:
            async with batch_lock:
                batch_queue.pop(key, None)
        return
    arg_str = str(args).strip()
    if not arg_str.isdigit():
        return
    idx = int(arg_str)
    target_key = None
    async with queue_lock:
        queue = get_queue()
        vals = list(queue.values())
        if idx < 0 or idx >= len(vals):
            return
        _none, none_, vfm = vals[idx]
        if (vfm[2])[1].lower() != "batch.":
            return
        target_key = list(queue.keys())[idx]
    if target_key is not None:
        async with batch_lock:
            batch_queue.pop(target_key, None)


def _valid_file_id(file_id, file_count):
    return isinstance(file_id, int) and not isinstance(file_id, bool) and 0 <= file_id < file_count


async def get_preview_msg(file_list, batch_queue, ver=None, fil=None):
    msg = ""
    button = []
    cmd_s = conf.CMD_SUFFIX.strip()
    try:
        valid_ids = [file_id for file_id in batch_queue if _valid_file_id(file_id, len(file_list))]
        qn = sum(batch_queue[file_id] == 1 for file_id in valid_ids)
        i = len(valid_ids)
        globals()["PAGES"] = (i + STATUS_LIMIT - 1) // STATUS_LIMIT
        if PAGE_NO > PAGES and PAGES != 0:
            globals()["STATUS_START"] = (PAGES - 1) * STATUS_LIMIT
            globals()["PAGE_NO"] = PAGES

        # /select expects the torrent file ID, not the visible row's position.
        visible_ids = valid_ids[STATUS_START : STATUS_LIMIT + STATUS_START]
        # Count matches across the entire file list, but retain only names
        # that can affect this page. Large batches need no full basename index.
        basenames = dict.fromkeys(
            (os.path.basename(file_list[file_id]).casefold() for file_id in visible_ids),
            0,
        )
        for name in file_list:
            folded = os.path.basename(name).casefold()
            if folded in basenames:
                basenames[folded] += 1
        for index_no in visible_ids:
            status = batch_queue.get(index_no)
            folder, file_name = os.path.split(file_list[index_no])
            needs_folder = basenames.get(file_name.casefold(), 0) > 1
            if PARSE_STATUS and status != 3:
                file_name = await qparse(file_name, ver=ver, fil=fil)
            if needs_folder and folder:
                # Torrent names are relative; only show the immediate folder of any legacy absolute path.
                folder = os.path.basename(folder) if os.path.isabs(folder) else folder
                if folder:
                    folder = clamp_telegram_caption(folder, 96, parse_mode="disabled")
                    file_name = f"{folder}/{file_name}"
            # Leave room for all twelve row IDs, statuses and the selection tip.
            file_name = clamp_telegram_caption(str(file_name), 270, parse_mode="disabled")
            msg += f"{index_no}. `{file_name}`\n  └**Status:** `{sdict.get(status)}`\n\n"

        if not msg:
            return None, None
        if i > STATUS_LIMIT:
            # Create the Inline button
            btn_prev = Button.inline("<<", data="preview prev")
            btn_info = Button.inline(
                f"{PAGE_NO}/{PAGES} ({qn} of {i})", data="status 🙆"
            )
            btn_next = Button.inline(">>", data="preview next")
            # Define the button layout
            button.append([btn_prev, btn_info, btn_next])
        else:
            msg += f"**Pending Tasks:** {qn} of {i}\n"
        btn_cancel = Button.inline("Cancel", data="preview cancel")
        btn_done = Button.inline("Done", data="preview done")
        btn_parse = Button.inline(
            f"{'Parse' if not PARSE_STATUS else 'Raw'}", data="preview parse"
        )
        button.append([btn_parse, btn_done])
        button.append([btn_cancel])
        msg += f"\n**📌 Tip: To change the state of an item use** /select{cmd_s} <item number(s)>"

    except Exception as _exc:
        await logger(_exc)
        msg = "__An error occurred.__"
    return msg, button


async def preview_actions(event):
    try:
        user_id, chat_id, msg_id, cb_data = extract_callback_identity(event)
        if not (user_is_owner(user_id) or (user_id is not None and user_id == get_previewer())):
            return await safe_callback_answer(
                event, "You're not allowed to do this!", show_alert=True
            )

        if hasattr(event, "pattern_match") and event.pattern_match:
            try:
                data = event.pattern_match.group(1).decode().strip()
            except Exception:
                data = str(event.pattern_match.group(1)).strip()
        else:
            data = cb_data.replace("preview", "").strip()

        global STATUS_START, PAGE_NO, PARSE_STATUS
        async with batch_lock:
            if _preview_message is _preview_starting:
                return await safe_callback_answer(
                    event, "Batch preview expired or finished.", show_alert=True
                )
            if _preview_message is not None:
                preview_chat, preview_id = _preview_message
                if (
                    not _bot.batch_ing or str(msg_id) != str(preview_id)
                    or (preview_chat is not None and str(chat_id) != str(preview_chat))
                ):
                    return await safe_callback_answer(
                        event, "Batch preview expired or finished.", show_alert=True
                    )
            if not get_preview(list=True) and not _bot.batch_ing:
                return await safe_callback_answer(
                    event, "Batch preview expired or finished.", show_alert=True
                )
            if data == "next":
                if PAGES <= 1 or PAGE_NO >= PAGES:
                    STATUS_START = 0
                    PAGE_NO = 1
                else:
                    STATUS_START += STATUS_LIMIT
                    PAGE_NO += 1
            elif data == "prev":
                if PAGES <= 1:
                    STATUS_START = 0
                    PAGE_NO = 1
                elif PAGE_NO <= 1:
                    STATUS_START = STATUS_LIMIT * (PAGES - 1)
                    PAGE_NO = PAGES
                else:
                    STATUS_START -= STATUS_LIMIT
                    PAGE_NO -= 1
            elif data == "cancel":
                get_preview().clear()
                get_preview(list=True).clear()
                _bot.batch_ing.clear()
            elif data == "done":
                _bot.batch_ing.clear()
            elif data == "parse":
                PARSE_STATUS = not PARSE_STATUS

        await safe_callback_answer(event, f"{data}…")

    except Exception as _exc:
        await logger(_exc)
        await safe_callback_answer(event, "Error updating batch preview.", show_alert=True)


async def batch_preview(
    event, torrent, chat_id, e_id, v, f, reuse=False, user=None, select_all=False, *, defer_save=False
):
    global _preview_message
    if not select_all and (_bot.batch_ing or _preview_reservation.locked()):
        await event.reply("`Cannot edit two batches simultaneously.`")
        return
    user = user or event.sender_id
    acquired_batch_ing = False
    if not select_all:
        # Done and Cancel clear batch_ing before this coroutine copies or clears the selection.
        await _preview_reservation.acquire()
        _preview_message = _preview_starting
        _bot.batch_ing.append(user)
        acquired_batch_ing = True
        global STATUS_START, PAGE_NO
        STATUS_START = 0
        PAGE_NO = 1
    event2 = None
    preview_queue = {} if select_all else get_preview()
    preview_list = [] if select_all else get_preview(list=True)
    result = None
    try:
        event2 = await event.reply("…")
        if not select_all:
            preview_id = extract_message_id(event2)
            _preview_message = (
                (extract_chat_id(event2, fallback=chat_id), preview_id) if preview_id is not None else None
            )
        preview_list.extend(torrent.file_list)
        if not reuse:
            for file, no in zip(torrent.file_list, itertools.count()):
                state = 1 if select_all else None
                preview_queue.update({no: state if is_video_file(file) else 3})
        else:
            async with batch_lock:
                batch_db = get_bqueue().get((chat_id, e_id))
                if not batch_db:
                    return None
                original = dict(batch_db[1])
                preview_queue.update(original)
        await asyncio.sleep(3)
        while True:
            if select_all:
                break
            if reuse and not get_queue().get((chat_id, e_id)):
                await edit_message(
                    event2, "`Batch no longer present in queue, exiting…`"
                )
                get_preview().clear()
                get_preview(list=True).clear()
                _bot.batch_ing.clear()
                return None
            if not _bot.batch_ing:
                if not preview_queue:
                    return None
                break
            async with batch_lock:
                preview_snapshot = copy.deepcopy(preview_queue)
            msg, button = await get_preview_msg(
                torrent.file_list, preview_snapshot, v, f
            )
            try:
                await edit_message(event2, msg, buttons=button, min_interval=0.0)
                await asyncio.sleep(5)
            except errors.rpcerrorlist.MessageNotModifiedError:
                await asyncio.sleep(8)
                continue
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

        pre_queue = copy.deepcopy(preview_queue)
        if not reuse and not select_all and not any(
            state == 1 and _valid_file_id(file_id, len(torrent.file_list))
            for file_id, state in pre_queue.items()
        ):
            await event.reply("No video files were selected. Batch not added.")
            return None
        if defer_save:
            # Enqueue publishes the selection together with the parent job.
            return [torrent, pre_queue]
        from .queue_utils import QueueSnapshot, bump_queue_version

        async with queue_lock, batch_lock:
            key = (chat_id, e_id)
            batch_queue = get_bqueue()
            if reuse and (
                key not in get_queue() or batch_queue.get(key) is not batch_db
                or batch_db[1] != original
            ):
                return None
            before = QueueSnapshot(batches=True)
            batch_queue[key] = [torrent, pre_queue]
            if await before.persist(lambda: save2db("batches")):
                bump_queue_version()
                result = 1
    except Exception as _exc:
        await logger(_exc)
    finally:
        if not select_all:
            preview_list.clear()
            preview_queue.clear()
            if acquired_batch_ing:
                try:
                    _bot.batch_ing.remove(user)
                except ValueError:
                    pass
                _preview_message = None
                _preview_reservation.release()
        try:
            if event2 is not None:
                await event2.delete()
        except Exception:
            pass
    return result


async def get_batch_list(
    exclude=None, limit=6, v=None, f=None, get_nleft=False, parse=True, *,
    queue_id=None, exclude_index=None,
):
    try:
        async with batch_lock:
            bqueue = get_bqueue()
            if not bqueue:
                return ([], None) if get_nleft else []
            from bot.utils.bot_utils import encode_info

            active = queue_id if queue_id is not None else encode_info.queue_id
            if active is None:
                active = next(iter(get_queue()), None)
            first_entry = bqueue.get(active)
            if not first_entry:
                return ([], None) if get_nleft else []
            raw_batch = first_entry[1]
            raw_files = first_entry[0].file_list
            # Project the count and visible immutable names before releasing
            # the lock. There is no await during this scan; only the bounded
            # names survive into the potentially asynchronous name parsing.
            # Keep iterable conversion for unusual legacy container types.
            q_batch = raw_batch if type(raw_batch) is dict else dict(raw_batch)
            q_list = raw_files if type(raw_files) in (list, tuple) else list(raw_files)
            allwd_list = []
            bounded = type(limit) in (int, bool) and limit >= 0
            length = 0
            for k, state in q_batch.items():
                if state != 1 or k == exclude_index or not _valid_file_id(k, len(q_list)):
                    continue
                file_name = os.path.basename(q_list[k])
                if exclude_index is None and file_name == exclude:
                    continue
                if not bounded or length < limit:
                    allwd_list.append(file_name)
                length += 1
        # Drop references to the full batch before potentially awaiting parsers.
        del first_entry, bqueue, raw_batch, raw_files, q_batch, q_list
        rtn_list = []
        # Preserve Python slicing and legacy unusual-limit behavior.
        for name in allwd_list if bounded else allwd_list[:limit]:
            q = await qparse(name, ver=v, fil=f) if parse else name
            rtn_list.append(q)
        if get_nleft:
            nleft = (length - limit) if length > limit else None
            return rtn_list, nleft
        return rtn_list
    except Exception as exc:
        log(exc)
        return ([], None) if get_nleft else []


def get_downloadable_batch(q_id):
    bqueue = get_bqueue()
    value = bqueue.get(q_id)
    if not value:
        return None, None, None
    q_batch = value[1]
    q_list = value[0].file_list
    for k, state in q_batch.items():
        if state == 1 and _valid_file_id(k, len(q_list)):
            return q_list[k], k, os.path.basename(q_list[k])
    return None, None, None


def retry_needs_batch_selection(qid, entry):
    """A retired torrent batch cannot run again without a pending selection."""
    try:
        mode = entry[2][2][1]
    except (IndexError, KeyError, TypeError):
        return False
    if str(mode or "").lower() != "batch.":
        return False
    try:
        path, _, name = get_downloadable_batch(qid)
        return not (path and name)
    except (AttributeError, IndexError, KeyError, TypeError):
        return True


def mark_file_as_done(file_id, q_id, *, force: bool = False):
    if file_id is None:
        return
    if not force and encode_job.pending():
        return
    bqueue = get_bqueue()
    value = bqueue.get(q_id, False)
    if value is False:
        return
    q_batch = value[1]
    q_batch.update({file_id: 2})
