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
            button = [
                [btn_prev, btn_info, btn_next],
                [ui_button("🛠 Manage Queue", data="qm_open_1", style="primary")],
            ]
        else:
            msg += f"<b>• Pending Tasks:</b> <code>{i - 1}</code>\n"
            if i > 1:
                button = [[ui_button("🛠 Manage Queue", data="qm_open_1", style="primary")]]
        msg += f"\n<b>📌 Tip:</b> Use <code>/clear{html_escape(cmd_s)} &lt;queue number&gt;</code> or tap <b>Manage Queue</b>."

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


# ======================================================================
# E-13: Interactive Paginated Queue Inline Manager (`qm_*`)
# ======================================================================

_QM_PAGE_SIZE = 5


def _pending_queue_snapshot() -> list[tuple[int, Any, Any]]:
    """Return `[(actual_index, key, entry), ...]` for pending (non-active, index >= 1) items."""
    from bot.utils.bot_utils import encode_info as einfo

    items = list((_bot.queue or {}).items())
    active_id = getattr(einfo, "queue_id", None)
    pending = []
    for idx, (k, val) in enumerate(items):
        if idx == 0 or (active_id is not None and k == active_id):
            continue
        pending.append((idx, k, val))
    return pending


def render_queue_manager_page(page: int = 1) -> tuple[str, list[list[Any]]]:
    """Render compact interactive page of pending jobs with `#1..#5` 1-tap buttons."""
    pending = _pending_queue_snapshot()
    if not pending:
        return (
            "<b>🛠 Queue Manager</b>\n\n<i>No pending jobs available to manage.</i>",
            [[ui_button("⬅️ Back to Queue", data="qm_back", style="primary")]],
        )

    total_pages = max(1, (len(pending) + _QM_PAGE_SIZE - 1) // _QM_PAGE_SIZE)
    cur_page = max(1, min(total_pages, int(page)))
    start = (cur_page - 1) * _QM_PAGE_SIZE
    slice_items = pending[start : start + _QM_PAGE_SIZE]
    meta_map = getattr(_bot, "queue_meta", None) or {}

    lines = [f"<b>🛠 Queue Manager</b> (Page <code>{cur_page}/{total_pages}</code> · <code>{len(pending)}</code> pending)\n"]
    pick_row = []
    for actual_idx, key, entry in slice_items:
        fname = str(entry[0])
        short_fn = fname[:52] + ("…" if len(fname) > 52 else "")
        meta = meta_map.get(key) if isinstance(meta_map.get(key), dict) else {}
        tags = []
        if meta.get("preset"):
            tags.append(f"[{meta['preset']}]")
        if meta.get("target_size_label"):
            tags.append(f"[🎯 {meta['target_size_label']}]")
        tag_str = f" <i>{html_escape(' '.join(tags))}</i>" if tags else ""
        lines.append(f"<b>#{actual_idx}.</b> <code>{html_escape(short_fn)}</code>{tag_str}")
        pick_row.append(ui_button(f"#{actual_idx}", data=f"qm_sel_{actual_idx}_{cur_page}", style="primary"))

    lines.append("\n<i>Tap a job number below to promote, change preset, or remove.</i>")

    buttons: list[list[Any]] = [pick_row]
    if total_pages > 1:
        prev_p = total_pages if cur_page == 1 else cur_page - 1
        next_p = 1 if cur_page == total_pages else cur_page + 1
        buttons.append([
            ui_button("◀️ Prev", data=f"qm_p_{prev_p}", style="default"),
            ui_button(f"📄 {cur_page}/{total_pages}", data="noop"),
            ui_button("Next ▶️", data=f"qm_p_{next_p}", style="default"),
        ])
    buttons.append([
        ui_button("⬅️ Back to Queue", data="qm_back", style="default"),
        ui_button("✖️ Close", data="qm_close", style="danger"),
    ])
    return "\n".join(lines), buttons


def render_queue_item_actions(idx: int, page: int = 1) -> tuple[str, list[list[Any]]]:
    """Render 1-tap action card (`Move Top`, `Change Preset`, `Remove`) for pending queue slot `idx`."""
    from bot.utils.bot_utils import encode_info as einfo, hbs
    from bot.utils.time_utils import _format_stdr

    items = list((_bot.queue or {}).items())
    active_id = getattr(einfo, "queue_id", None)
    if idx < 1 or idx >= len(items) or (active_id is not None and items[idx][0] == active_id):
        return render_queue_manager_page(page)

    key, entry = items[idx]
    fname = str(entry[0])
    meta = (getattr(_bot, "queue_meta", None) or {}).get(key) or {}
    pre = meta.get("preset") or "Default (ffmpeg.txt)"
    sz = hbs(int(meta["size_bytes"])) if meta.get("size_bytes") else "-"
    dur = _format_stdr(int(meta["media_seconds"])) if meta.get("media_seconds") else "-"
    tgt = meta.get("target_size_label") or "-"

    html = (
        f"<b>🎛 Managing Job <code>#{idx}</code></b>\n"
        f"<code>{html_escape(fname[:120])}</code>\n\n"
        f"• <b>Preset:</b> <code>{html_escape(pre)}</code>\n"
        f"• <b>Size / Duration:</b> <code>{html_escape(sz)}</code> | <code>{html_escape(dur)}</code>\n"
        f"• <b>Target Size:</b> <code>{html_escape(tgt)}</code>"
    )
    buttons = [
        [
            ui_button("⬆️ Move Top (#1)", data=f"qm_top_{idx}_{page}", style="primary"),
            ui_button("🎛 Change Preset", data=f"qm_pre_{idx}_{page}", style="success"),
        ],
        [
            ui_button("🗑 Remove Job", data=f"qm_del_{idx}_{page}", style="danger"),
            ui_button("⬅️ Back", data=f"qm_p_{page}", style="default"),
        ],
    ]
    return html, buttons


def render_queue_item_presets(idx: int, page: int = 1) -> tuple[str, list[list[Any]]]:
    """Render compact preset picker buttons for pending job `idx`."""
    from bot.utils.preset_utils import load_presets

    items = list((_bot.queue or {}).items())
    if idx < 1 or idx >= len(items):
        return render_queue_manager_page(page)

    key, entry = items[idx]
    presets = load_presets()
    cur_pre = ((getattr(_bot, "queue_meta", None) or {}).get(key) or {}).get("preset")
    html = (
        f"<b>🎛 Select Preset for Job <code>#{idx}</code></b>\n"
        f"<code>{html_escape(str(entry[0])[:100])}</code>\n"
        f"<i>Current: <code>{html_escape(cur_pre or 'Default')}</code></i>"
    )
    buttons: list[list[Any]] = []
    row: list[Any] = []
    for pname in list(presets.keys())[:10]:
        cb = f"qm_setp_{idx}_{page}_{pname}"
        if len(cb.encode("utf-8")) > 64:
            continue
        lbl = f"✓ {pname}" if pname == cur_pre else pname
        row.append(ui_button(lbl, data=cb, style="success" if pname == cur_pre else "primary"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([
        ui_button("🔄 Reset to Default", data=f"qm_setp_{idx}_{page}_-", style="default"),
        ui_button("⬅️ Back", data=f"qm_sel_{idx}_{page}", style="default"),
    ])
    return html, buttons


async def handle_queue_manage_callback(client, query):
    """Callback handler for `qm_*` Interactive Queue Manager inline buttons."""
    from bot.utils.bot_utils import encode_info as einfo
    from bot.utils.db_utils import save2db
    from bot.utils.msg_utils import edit_message
    from bot.workers.downloaders.dl_helpers import cancel_prefetch

    user_id, chat_id, msg_id, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    manage_set = getattr(_bot, "queue_manage_msgs", None)
    if not isinstance(manage_set, set):
        manage_set = set()
        _bot.queue_manage_msgs = manage_set
    if len(manage_set) > 200:
        manage_set.clear()

    raw = str(data or "").strip()
    if raw == "qm_close":
        manage_set.discard((chat_id, msg_id))
        await safe_callback_answer(query, "Closed.")
        await edit_message(query, "<b>🛠 Queue Manager Closed.</b>", buttons=[], force=True, min_interval=0.0, parse_mode="html")
        return

    if raw == "qm_back":
        manage_set.discard((chat_id, msg_id))
        await safe_callback_answer(query, "Back to queue.")
        q_msg, q_btns = await get_queue_msg()
        await edit_message(
            query,
            q_msg or "<b>📋 Queue is empty.</b>",
            buttons=q_btns or [],
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
        return

    if raw.startswith("qm_open_") or raw.startswith("qm_p_"):
        manage_set.add((chat_id, msg_id))
        try:
            page = int(raw.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            page = 1
        html, btns = render_queue_manager_page(page)
        await safe_callback_answer(query, f"Page {page}")
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_sel_"):
        manage_set.add((chat_id, msg_id))
        parts = raw.split("_")
        if len(parts) < 4 or not parts[2].isdigit():
            return await safe_callback_answer(query, "Invalid queue selection.", show_alert=True)
        idx, page = int(parts[2]), int(parts[3]) if parts[3].isdigit() else 1
        html, btns = render_queue_item_actions(idx, page)
        await safe_callback_answer(query, f"Job #{idx}")
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_pre_"):
        parts = raw.split("_")
        if len(parts) < 4 or not parts[2].isdigit():
            return await safe_callback_answer(query, "Invalid selection.", show_alert=True)
        idx, page = int(parts[2]), int(parts[3]) if parts[3].isdigit() else 1
        html, btns = render_queue_item_presets(idx, page)
        await safe_callback_answer(query, "Select preset")
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_setp_"):
        parts = raw.split("_", 4)
        if len(parts) < 5 or not parts[2].isdigit():
            return await safe_callback_answer(query, "Invalid preset action.", show_alert=True)
        idx = int(parts[2])
        page = int(parts[3]) if parts[3].isdigit() else 1
        chosen = parts[4]
        async with queue_lock:
            items = list(_bot.queue.items())
            if idx < 1 or idx >= len(items):
                return await safe_callback_answer(query, "Job no longer in queue.", show_alert=True)
            key = items[idx][0]
            meta = dict((_bot.queue_meta or {}).get(key) or {})
            if chosen == "-":
                meta.pop("preset", None)
                toast = f"Job #{idx} preset reset to Default"
            else:
                meta["preset"] = chosen
                toast = f"Job #{idx} preset → {chosen}"
            if meta:
                _bot.queue_meta[key] = meta
            else:
                _bot.queue_meta.pop(key, None)
        await save2db()
        html, btns = render_queue_item_actions(idx, page)
        await safe_callback_answer(query, toast)
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_top_"):
        parts = raw.split("_")
        if len(parts) < 4 or not parts[2].isdigit():
            return await safe_callback_answer(query, "Invalid move.", show_alert=True)
        idx = int(parts[2])
        old_next_key = None
        moved = False
        async with queue_lock:
            items = list(_bot.queue.items())
            active_id = getattr(einfo, "queue_id", None)
            if idx >= 1 and idx < len(items) and items[idx][0] != active_id:
                dst = 1 if (len(items) > 1 and items[1][0] != active_id) else 2
                if dst < len(items) and idx != dst:
                    old_next_key = items[1][0] if len(items) > 1 else None
                    item = items.pop(idx)
                    items.insert(dst, item)
                    _bot.queue.clear()
                    _bot.queue.update(items)
                    moved = True
        if moved:
            if old_next_key is not None:
                cancel_prefetch(target_qid=old_next_key)
            await save2db()
            toast = f"Moved job #{idx} to top!"
        else:
            toast = "Already at top or protected."
        html, btns = render_queue_manager_page(1)
        await safe_callback_answer(query, toast)
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    if raw.startswith("qm_del_"):
        parts = raw.split("_")
        if len(parts) < 4 or not parts[2].isdigit():
            return await safe_callback_answer(query, "Invalid remove.", show_alert=True)
        idx = int(parts[2])
        page = int(parts[3]) if parts[3].isdigit() else 1
        removed_key = None
        async with queue_lock:
            items = list(_bot.queue.items())
            active_id = getattr(einfo, "queue_id", None)
            if idx >= 1 and idx < len(items) and items[idx][0] != active_id:
                removed_key = items[idx][0]
                _bot.queue.pop(removed_key, None)
                _bot.queue_meta.pop(removed_key, None)
                _bot.job_map_overrides.pop(removed_key, None)
        if removed_key is not None:
            cancel_prefetch(target_qid=removed_key)
            await save2db()
            toast = f"Removed job #{idx} from queue."
        else:
            toast = "Cannot remove active or missing job."
        html, btns = render_queue_manager_page(page)
        await safe_callback_answer(query, toast)
        await edit_message(query, html, buttons=btns, force=True, min_interval=0.0, parse_mode="html", disable_preview=True)
        return

    await safe_callback_answer(query, "Unknown queue action.")
