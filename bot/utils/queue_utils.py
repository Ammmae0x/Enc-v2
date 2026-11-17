from typing import Any

from telethon import events

from bot import asyncio, Button, conf, itertools, pyro, queue_lock, re, tele
from bot.config import _bot

from .callback_protocol import extract_callback_identity, safe_callback_answer
from .history_utils import estimate_job_seconds
from .log_utils import logger
from .msg_utils import user_is_allowed
from .tg_gate import tg_gate
from .time_utils import _format_stdr, format_finish_clock
from .ui_utils import html_escape, ui_button

STATUS_START = 1
PAGES = 1
PAGE_NO = 1
STATUS_LIMIT = 10
_queue_status_lock = asyncio.Lock()


def estimate_queue_totals(queue: dict, active_encoder: Any = None) -> dict:
    """Estimate combined remaining ETA and local finish clock across active + pending queue items."""
    from bot.utils.bot_utils import encode_info as einfo
    from bot.workers.encoders.encode import get_active_encoder, get_all_active_encoders

    keys = list(queue.keys()) if queue else []
    if not keys:
        return {
            "total_eta_s": 0,
            "eta_str": "00:00:00",
            "finish_clock": format_finish_clock(0),
            "approx": False,
            "job_count": 0,
        }

    meta_map = getattr(_bot, "queue_meta", None)
    if not isinstance(meta_map, dict):
        meta_map = {}

    active_key = getattr(einfo, "queue_id", None)
    if active_key not in queue:
        active_key = keys[0]

    enc = active_encoder
    if enc is None:
        enc = get_active_encoder(getattr(einfo, "id", ""))
        if enc is None:
            actives = get_all_active_encoders()
            if actives:
                enc = actives[0]

    total_s = 0.0
    any_approx = False

    for idx, k in enumerate(keys):
        meta = meta_map.get(k) if isinstance(meta_map.get(k), dict) else {}
        media_s = meta.get("media_seconds")
        if k == active_key and idx == 0 and enc is not None:
            try:
                proc_s = enc._progress_state.get_processed_seconds()
                el_s = enc._get_active_elapsed_seconds()
                rem_s = enc._compute_eta_seconds(proc_s, el_s)
            except Exception:
                rem_s = None
            if rem_s is not None and rem_s >= 0:
                total_s += float(rem_s)
                continue
        est_s, is_approx = estimate_job_seconds(media_s)
        total_s += est_s
        if is_approx:
            any_approx = True

    total_int = max(0, int(round(total_s)))
    return {
        "total_eta_s": total_int,
        "eta_str": _format_stdr(total_int),
        "finish_clock": format_finish_clock(total_int),
        "approx": any_approx,
        "job_count": len(keys),
    }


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
                fil_str = f"[-rm: {rm}, -tf: {ftag}, -tc: {ctag}]"
            else:
                fil_str = str(fil)

            badges = []
            if mode[1].lower() == "batch.":
                badges.append("[Batch]")
            if rname:
                badges.append(f"[Rename: {rname}]")
            if not ani_uri[0]:
                badges.append("[No AniList]")
            badge_txt = f" <i>{html_escape(' '.join(badges))}</i>" if badges else ""
            user_link = f'<a href="tg://user?id={user_id}">{html_escape(user_name)}</a>'

            msg += (
                f"<b>{_no}.</b> <code>{html_escape(file_name)}</code>{badge_txt}\n"
                f"  ├ <b>Filter:</b> <code>{html_escape(fil_str)}</code> | <b>Ver:</b> <code>{html_escape(ver)}</code>\n"
                f"  └ <b>Added by:</b> {user_link}\n\n"
            )

        if not msg:
            return None, None
        async with queue_lock:
            q_totals = estimate_queue_totals(_bot.queue)
        prefix_approx = "~" if q_totals["approx"] else ""
        header = (
            f"<b>📋 Encoding Queue</b> (<code>{i - 1}</code> pending)\n"
            f"<b>⏳ Queue ETA:</b> <code>{prefix_approx}{html_escape(q_totals['eta_str'])}</code> "
            f"(All finish ~<code>{html_escape(q_totals['finish_clock'])}</code>)\n\n"
        )
        msg = header + msg
        if (i - 1) > STATUS_LIMIT:
            btn_prev = ui_button("◀️ Prev", data="status prev", style="primary")
            btn_info = ui_button(f"📄 {PAGE_NO}/{PAGES} ({i - 1})", data="status 🙆")
            btn_next = ui_button("Next ▶️", data="status next", style="primary")
            button = [[btn_prev, btn_info, btn_next]]
        else:
            msg += f"<b>• Pending Tasks:</b> <code>{i - 1}</code>\n"
        msg += f"\n<b>📌 Tip:</b> Use <code>/clear{html_escape(cmd_s)} &lt;queue number&gt;</code> to remove a job."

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
