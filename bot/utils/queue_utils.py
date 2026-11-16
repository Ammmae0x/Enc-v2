from telethon import events

from bot import asyncio, Button, conf, itertools, pyro, queue_lock, re, tele
from bot.config import _bot

from .callback_protocol import extract_callback_identity, safe_callback_answer
from .log_utils import logger
from .msg_utils import user_is_allowed
from .tg_gate import tg_gate

STATUS_START = 1
PAGES = 1
PAGE_NO = 1
STATUS_LIMIT = 10
_queue_status_lock = asyncio.Lock()


async def q_dup_check(event):
    try:
        async with _queue_status_lock:
            if _bot.queue_status:
                check = True
                for q_id in list(_bot.queue_status):
                    _q_id = str(event.chat_id) + " " + str(event.id)
                    if q_id == _q_id:
                        check = False
            else:
                check = True
    except Exception as exc:
        check = True
        await logger(exc)
    return check


async def queue_status(event):
    try:
        msg_ids_to_delete = []
        q_ids_to_remove = []
        async with _queue_status_lock:
            for q_id in list(_bot.queue_status):
                _chat_id, _msg_id = q_id.split()
                if event.chat_id == int(_chat_id):
                    msg_ids_to_delete.append(int(_msg_id))
                    q_ids_to_remove.append(q_id)
            for q_id in q_ids_to_remove:
                try:
                    _bot.queue_status.remove(q_id)
                except ValueError:
                    pass
            _bot.queue_status.append(str(event.chat_id) + " " + str(event.id))

        if msg_ids_to_delete:
            try:
                await tg_gate.execute(
                    pyro.delete_messages,
                    event.chat_id,
                    msg_ids_to_delete,
                    max_retries=1,
                    raise_on_flood=False,
                )
            except Exception:
                pass
    except Exception as exc:
        await logger(exc)


async def get_queue_msg():
    msg = str()
    button = None
    cmd_s = conf.CMD_SUFFIX.strip()
    try:
        async with queue_lock:
            queue_items = list(_bot.queue.items())
            i = len(queue_items)
            globals()["PAGES"] = max(1, (i + STATUS_LIMIT - 2) // STATUS_LIMIT)
            if PAGE_NO > PAGES and PAGES != 0:
                globals()["STATUS_START"] = max(1, (STATUS_LIMIT * PAGES) - 9)
                globals()["PAGE_NO"] = PAGES
            start_idx = STATUS_START
            page_pairs = queue_items[start_idx : STATUS_LIMIT + start_idx]

        user_ids = set()
        for _, file in page_pairs:
            _, u_msg, _ = file
            user_id, _ = u_msg
            user_id = (
                777000 if not user_id or str(user_id).startswith("-100") else user_id
            )
            user_ids.add(user_id)

        users_map = {}
        if user_ids:
            async def _fetch_user(uid):
                try:
                    u = await tg_gate.get_cached_user(pyro, uid)
                    if u:
                        users_map[uid] = u
                except Exception:
                    pass

            await asyncio.gather(*[_fetch_user(uid) for uid in user_ids])

        for (chat_id, msg_id), file, _no in zip(
            [k for k, _ in page_pairs],
            [v for _, v in page_pairs],
            itertools.count(start_idx),
        ):
            file_name, u_msg, ver_fil = file
            user_id, message = u_msg
            user_id = (
                777000 if not user_id or str(user_id).startswith("-100") else user_id
            )
            user = users_map.get(user_id)
            user_name = user.first_name if user else "Unknown"
            ver, fil, mode, rname, ani_uri = ver_fil

            if fil and len(fil.split("\n")) > 2:
                rm, ftag, ctag = fil.split("\n", maxsplit=2)
                fil = f"[-rm: `{rm}`, -tf: `{ftag}`, -tc: `{ctag}`]"

            batch = "  ├**Batch:** Yes\n" if mode[1].lower() == "batch." else ""
            force_rnm = f"  ├**Force rename to:** `{rname}`\n" if rname else ""
            anilist = "  ├**Anilist:** Off\n" if not ani_uri[0] else ""

            msg += (
                f"{_no}. `{file_name}`\n  ├**Filter:** {fil}\n  ├**Release version:** {ver}\n"
                f"{batch}{force_rnm}{anilist}"
                f"  └**Added by:** [{user_name}](tg://user?id={user_id})\n\n"
            )

        if not msg:
            return None, None
        if (i - 1) > STATUS_LIMIT:
            # Create the Inline button
            btn_prev = Button.inline("<<", data="status prev")
            btn_info = Button.inline(f"{PAGE_NO}/{PAGES} ({i - 1})", data="status 🙆")
            btn_next = Button.inline(">>", data="status next")
            # Define the button layout
            button = [[btn_prev, btn_info, btn_next]]
        else:
            msg += f"**Pending Tasks:** {i - 1}\n"
        msg += f"\n**📌 Tip: To remove an item from queue use** /clear{cmd_s} <queue number>"

    except Exception as exc:
        await logger(exc)
        msg = "__An error occurred.__"
    return msg, button


async def turn_page(event):
    try:
        user_id, _, _, data = extract_callback_identity(event)
        if not user_is_allowed(user_id):
            return await safe_callback_answer(
                event, "You're not allowed to do this!", show_alert=True
            )

        if hasattr(event, "pattern_match") and event.pattern_match:
            try:
                data = event.pattern_match.group(1).decode().strip()
            except Exception:
                data = str(event.pattern_match.group(1)).strip()
        else:
            data = data.replace("status", "").strip()

        global STATUS_START, PAGE_NO
        async with queue_lock:
            if data == "next":
                if PAGE_NO == PAGES:
                    STATUS_START = 1
                    PAGE_NO = 1
                else:
                    STATUS_START += STATUS_LIMIT
                    PAGE_NO += 1
            elif data == "prev":
                if PAGE_NO == 1:
                    STATUS_START = (STATUS_LIMIT * (PAGES - 1)) + 1
                    PAGE_NO = PAGES
                else:
                    STATUS_START -= STATUS_LIMIT
                    PAGE_NO -= 1

        await safe_callback_answer(event, f"{data}…")

    except Exception as _exc:
        await logger(_exc)
