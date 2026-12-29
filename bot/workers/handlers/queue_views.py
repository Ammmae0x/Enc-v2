from __future__ import annotations

import math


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
    from . import queue as facade

    if deletable:
        if not facade.user_is_allowed(event.sender_id):
            return await facade.try_delete(event)
        if event.is_channel and not event.is_group:
            return
    if args:
        or_args = args
        flag, args = facade.get_args(
            ["-e", "store_true"],
            ["-f", "store_true"],
            ["-p", "store_true"],
            ["-dry", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.dry:
            return await facade.queue_dry_run_preview(event, args, client)
        if flag.e:
            if not args:
                return await event.reply(f"`{facade.edit_queue.__doc__}`")
            return await facade.edit_queue(event, or_args, client)
        if flag.f:
            if not args:
                return await event.reply(f"`{facade.promote_queue.__doc__}`")
            return await facade.promote_queue(event, args, client)
        if flag.p:
            if not args:
                return await event.reply(f"`{facade.listqueuep.__doc__}`")
            return await facade.listqueuep(event, or_args, client)
        return await event.reply(f"Unknown args: {args}")
    queue = facade.get_queue()
    empty_queue_msg = "`I'm as free as a bird 🦅`"
    lst_queue_msg = "`Listing queue pls wait…`"
    no_queued_msg = "`Nothing Here, yet! 💖`"
    if not queue:
        await facade.msg_sleep_delete(event, empty_queue_msg)
        return await facade.try_delete(event) if deletable else None
    event2 = await facade.reply_message(event, lst_queue_msg)
    if not event2:
        return
    await facade.queue_status(event2)
    await facade.asyncio.sleep(0.5)
    from bot.utils import queue_utils as _qu

    _qu.PAGE_NO = 1
    _qu.STATUS_START = 1

    for _attempt in range(3):
        try:
            _ev2_cid = getattr(getattr(event2, "chat", None), "id", None) or getattr(
                event2, "chat_id", None
            )
            _ev2_mid = getattr(event2, "id", None)
            if (_ev2_cid, _ev2_mid) in getattr(facade._bot, "queue_manage_msgs", set()):
                break
            _is_duplicate = await facade.q_dup_check(event2)
            if _is_duplicate:
                await event2.delete()
                break
            msg, button = await facade.get_queue_msg()
            if not msg:
                await facade.msg_sleep_delete(event2, no_queued_msg, edit=True)
                break
            await facade.tg_gate.safe_edit_message(
                event2,
                msg,
                buttons=button,
                force=True,
                min_interval=0.0,
                priority=facade.tg_gate.PRIORITY_P2_NORMAL,
                parse_mode="html",
                disable_preview=True,
            )
            await facade.asyncio.sleep(0)
            break
        except facade.errors.rpcerrorlist.MessageNotModifiedError:
            break
        except (facade.errors.FloodWaitError, facade.pyro_errors.FloodWait) as e:
            wait_s = getattr(e, "seconds", None)
            if wait_s is None:
                wait_s = getattr(e, "value", 30)
            wait_s = float(wait_s if wait_s is not None else 30)
            await facade.tg_gate.record_flood_wait(wait_s, method="edit")
            await facade.asyncio.sleep(min(wait_s, 30.0))
            continue
        except Exception as exc:
            await facade.logger(exc)
            break
    if deletable:
        await facade.try_delete(event)
    return


async def listqueuep(event, args, client):
    """
    Send a range of number or number of item in queue to be parsed.\nrange maximum 10.
    if using range first and last number must be within the limits of the number of items on queue and must be less than or equal to 10.
    for instance /queue -p 1-10 to print the parsed list of all queued items indexed 1-10.
    pass 0 as number to get currently encoding.
    """
    from . import queue as facade

    if not facade.user_is_allowed(event.sender_id):
        return await facade.try_delete(event)
    async with facade.queue_lock:
        queue_vals = list(facade.get_queue().values())
    empty_queue_msg = "`Nothing In Queue`"
    if not queue_vals:
        await facade.msg_sleep_delete(event, empty_queue_msg, time=3)
        return await facade.try_delete(event)
    if not args:
        return await event.reply(f"`{facade.listqueuep.__doc__}`")
    flag, args = facade.get_args(["-p", "store_true"], to_parse=args, get_unknown=True)
    rply = ""
    try:
        if args.isdigit():
            idx = int(args)
            if idx >= len(queue_vals):
                return await event.reply("`Kindly pass a valid queue number.`")
            file = queue_vals[idx]
            v, f, m, n, au = file[2]
            p_file_name = (
                await facade.qparse(file[0], v, f, n, au[0])
                if not m[1].lower() == "batch."
                else "[Batch]: " + file[0]
            )
            return await event.reply(str(idx) + ". `" + p_file_name + "`")

        if not facade.valid_range(args):
            return await event.reply(
                "Send a range of number or number of item in queue to be parsed.\n**Range:** `1-10` Maximum 10."
            )
        x, y = map(int, args.split("-"))
        if (
            x < 0
            or y < x
            or (y - x) >= 10
            or y == x
            or x >= len(queue_vals)
            or y >= len(queue_vals)
        ):
            return await event.reply(
                "First and last number must be within the limits of the number of items on queue and must be less than or equal to 10."
            )
        footer_note = "\n**Queue based on auto-generated filename if you want the actual queue use the command** /queue"
        max_len = 3900 - len(footer_note)
        for file, i in zip(queue_vals[x : y + 1], facade.itertools.count(start=x)):
            v, f, m, n, au = file[2]
            file_name = (
                await facade.qparse(file[0], v, f, n, au[0])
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
        await facade.logger(exc)
    return await event.reply(rply or "`Nothing to display.`")


# Read-only preview fields used by the filter, size/ETA and display.
# Bulk actions still resolve and validate against the live queue.
_FILTER_PREVIEW_FIELDS = (
    "preset", "target_size_label", "target_size_bytes", "spoiler", "priority",
    "size_bytes", "media_seconds", "codec", "height", "host_paused", "yt_url",
)


def _snapshot_filter_metadata(items, meta_map):
    """Copy only metadata consumed by the preview, while the queue lock is held."""
    from copy import deepcopy

    meta_map = meta_map if isinstance(meta_map, dict) else dict(meta_map)
    return {
        key: deepcopy({field: row[field] for field in _FILTER_PREVIEW_FIELDS if field in row})
        for key, _ in items
        if isinstance(row := meta_map.get(key), dict)
    }


async def qfilter_cmd(event, args, client=None):
    """Filter pending queue items with rich expressions and 1-tap bulk actions (`/qfilter <expr>`)."""
    from bot.utils.history_utils import compute_speed_averages, estimate_job_seconds
    from bot.utils.queue_query import match_queue_items, queue_item_size_bytes, register_qfilter_token
    from bot.utils.time_utils import _format_stdr

    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_allowed(user):
        return await facade.try_delete(event)

    expr = str(args or "").strip()
    sub, _, rest = expr.partition(" ")
    if sub in {"save", "views", "delview"}:
        return await facade._queue_views_command(event, user, sub, rest.strip())

    if not expr:
        usage = (
            "<b>🔎 /qfilter Usage</b>\n"
            "<code>/qfilter &lt;expr&gt;</code>\n\n"
            "<b>Supported Clauses (AND-combined):</b>\n"
            "• <code>keyword</code> — substring match on filename\n"
            "• <code>re:&lt;regex&gt;</code> — regex match\n"
            "• <code>preset:&lt;name|none&gt;</code> — match preset\n"
            "• <code>size&gt;1.5G</code> / <code>size&lt;300M</code> — file size filter\n"
            "• <code>target:&lt;spec|any|none&gt;</code> — target size filter\n"
            "• <code>spoiler:on|off</code> — spoiler flag\n"
            "• <code>host:example.org status:pending|paused</code> — host and state\n"
            "• <code>pri:high|normal|low</code> — priority lane\n"
            "• <code>range:50-120</code> — queue index range"
        )
        return await facade.reply_message(event, usage, quote=True, parse_mode="html")

    async with facade.queue_lock:
        items = list(facade.get_queue().items())
        meta_snap = _snapshot_filter_metadata(
            items, getattr(facade._bot, "queue_meta", None) or {}
        )

    active_id = getattr(facade.einfo, "queue_id", None)
    in_flight = facade._get_in_flight_upload_qids()
    try:
        matches = match_queue_items(
            items,
            meta_snap,
            expr,
            active_id=active_id,
            in_flight_qids=in_flight,
            include_active=False,
        )
    except ValueError as exc:
        return await facade.reply_message(
            event,
            f"<b>⚠️ Invalid filter:</b> <code>{facade.html_escape(str(exc))}</code>",
            quote=True,
            parse_mode="html",
        )

    if not matches:
        return await facade.reply_message(
            event,
            f"<b>🔎 Queue Filter</b>\n• <b>Query:</b> <code>{facade.html_escape(expr)}</code>\n• <b>Matches:</b> <code>0</code> pending jobs.",
            quote=True,
            parse_mode="html",
        )

    precomputed = compute_speed_averages()
    total_bytes = 0
    total_eta_s = 0.0
    preview_lines: list[str] = []
    for idx, key, entry in matches:
        m = meta_snap.get(key) if isinstance(meta_snap.get(key), dict) else {}
        size_bytes = queue_item_size_bytes(m)
        total_bytes += size_bytes
        est_s, _ = estimate_job_seconds(
            m.get("media_seconds"),
            preset=m.get("preset"),
            codec=m.get("codec"),
            height=m.get("height"),
            _precomputed=precomputed,
        )
        total_eta_s += est_s
        if len(preview_lines) < 15:
            fname = str(entry[0])
            short_fn = fname[:58] + ("…" if len(fname) > 58 else "")
            tags = []
            if m.get("priority") == 2:
                tags.append("🔺HIGH")
            elif m.get("priority") == 0:
                tags.append("🔻LOW")
            if m.get("preset"):
                tags.append(f"[{m['preset']}]")
            if size_bytes:
                tags.append(facade.hbs(size_bytes))
            t_str = f" ({' · '.join(tags)})" if tags else ""
            preview_lines.append(f"#{idx}. {short_fn}{t_str}")

    if len(matches) > 15:
        preview_lines.append(f"… and +{len(matches) - 15} more")

    if len(matches) > 5000:
        return await facade.reply_message(event, "Narrow the selection to at most 5000 jobs.", quote=True)
    tok = register_qfilter_token(expr, user, (key for _, key, _ in matches))
    sz_txt = facade.hbs(total_bytes) if total_bytes > 0 else "N/A"
    eta_txt = f"~{_format_stdr(int(round(total_eta_s)))}" if math.isfinite(total_eta_s) else "N/A"
    html = (
        f"<b>🔎 Queue Filter Results</b> (<code>{len(matches)}</code> match(es))\n"
        f"• <b>Query:</b> <code>{facade.html_escape(expr)}</code>\n"
        f"• <b>Combined Size:</b> <code>{facade.html_escape(sz_txt)}</code> | "
        f"<b>Est. Time:</b> <code>{facade.html_escape(eta_txt)}</code>\n\n"
        + facade.expandable_quote("\n".join(preview_lines))
    )
    buttons = [
        [
            facade.ui_button(
                f"⬆️ Promote All ({len(matches)})", data=f"qf_top_{tok}", style="primary"
            ),
            facade.ui_button(
                f"🗑 Remove All ({len(matches)})", data=f"qf_del_{tok}", style="danger"
            ),
        ]
    ]
    return await facade.reply_message(
        event, html, buttons=buttons, quote=True, parse_mode="html"
    )


async def qfilter_callback(client, query):
    """Handle `qf_top_<tok>` and `qf_del_<tok>` inline buttons from `/qfilter`."""
    from bot.utils.queue_query import resolve_qfilter_token

    from . import queue as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(
            query, "You're not allowed to do this!", show_alert=True
        )

    raw = str(data or "").strip()
    parts = raw.split("_", 2)
    if len(parts) != 3 or parts[1] not in ("top", "del"):
        return await facade.safe_callback_answer(
            query, "Unknown qfilter action.", show_alert=True
        )

    act, tok = parts[1], parts[2]
    info = resolve_qfilter_token(tok)
    if not info:
        await facade.safe_callback_answer(
            query, "Filter session expired. Re-run /qfilter.", show_alert=True
        )
        await facade.edit_message(
            query,
            "<b>⏱ Filter action expired.</b> Re-run <code>/qfilter</code>.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return
    tok_owner = info.get("user_id")
    if not facade.user_is_owner(user_id) and (tok_owner is None or int(tok_owner) != int(user_id)):
        return await facade.safe_callback_answer(
            query, "Only the owner or requester can run this filter action!", show_alert=True
        )

    ok, html, cnt = await facade._execute_bulk_queue_action(
        act, info["expr"], actor_id=user_id, reviewed_ids=info.get("ids")
    )
    toast = (
        f"{'Promoted' if act == 'top' else 'Removed'} {cnt} job(s)."
        if ok
        else "No changes applied."
    )
    await facade.safe_callback_answer(query, toast, show_alert=not ok)
    await facade.edit_message(
        query, html, buttons=[], force=True, min_interval=0.0, parse_mode="html"
    )


def _saved_view_matches(expr):
    from bot.utils.queue_query import match_queue_items

    from . import queue as facade

    return match_queue_items(
        list(facade.get_queue().items()),
        facade._bot.queue_meta,
        expr,
        active_id=getattr(facade.einfo, "queue_id", None),
        in_flight_qids=facade._get_in_flight_upload_qids(),
        include_active=False,
    )


async def _queue_views_command(event, user, sub, rest):
    from bot.utils.queue_query import (
        delete_queue_view,
        list_queue_views,
        save_queue_view,
    )

    from . import queue as facade

    if not facade.user_is_owner(user):
        return await facade.reply_message(
            event, "Only the owner can manage saved views."
        )
    buttons = []
    try:
        if sub == "save":
            name, _, expr = rest.partition(" ")
            save_queue_view(name, expr)
            html = f"Saved <code>{facade.html_escape(name)}</code> ({len(facade._saved_view_matches(expr))} pending matches)."
        elif sub == "delview":
            html = "View deleted." if delete_queue_view(rest) else "View not found."
        else:
            buttons = [
                [
                    facade.ui_button(
                        f"{name} ({len(facade._saved_view_matches(expr))})",
                        data=f"qv_open_{name}",
                    )
                ]
                for name, expr in list_queue_views().items()
            ]
            html = "<b>Saved queue views</b>" if buttons else "No saved queue views."
    except (ValueError, TypeError, OSError) as exc:
        html = f"Saved view error · {facade.html_escape(str(exc))}"
    return await facade.reply_message(event, html, buttons=buttons, parse_mode="html")


async def saved_queue_view_callback(client, query):
    from bot.utils.queue_query import (
        list_queue_views,
        register_qfilter_token,
        resolve_qfilter_token,
    )

    from . import queue as facade

    user, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_owner(user):
        return await facade.safe_callback_answer(
            query, "Only the owner can use saved views.", show_alert=True
        )
    _, _, tail = data.partition("_")
    action, _, value = tail.partition("_")
    buttons = []
    if action == "open":
        try:
            expr = list_queue_views()[value]
            matches = facade._saved_view_matches(expr)
        except (KeyError, OSError, ValueError, TypeError):
            return await facade.safe_callback_answer(
                query, "View unavailable.", show_alert=True
            )
        token = register_qfilter_token(
            expr, user, reviewed_ids=[key for _, key, _ in matches]
        )
        rows = "\n".join(
            facade.html_escape(str(entry[0])[:70]) for _, _, entry in matches[:20]
        )
        html = f"<b>{facade.html_escape(value)}</b> · {len(matches)} matches\n<code>{facade.html_escape(expr)}</code>\n{rows}"
        if matches:
            buttons = [
                [
                    facade.ui_button(f"Promote {len(matches)}", data=f"qv_top_{token}"),
                    facade.ui_button(f"Remove {len(matches)}", data=f"qv_del_{token}"),
                ]
            ]
    elif action in ("top", "del"):
        info = resolve_qfilter_token(value)
        if not info or info["user_id"] != user or "ids" not in info:
            return await facade.safe_callback_answer(
                query, "View expired. Open it again.", show_alert=True
            )
        resolve_qfilter_token(value, consume=True)
        ok, result, applied = await facade._execute_bulk_queue_action(
            action,
            info["expr"],
            actor_id=user,
            reviewed_ids=info["ids"],
        )
        if not ok:
            return await facade.safe_callback_answer(query, result, show_alert=True)
        html = f"Applied to {applied} · Skipped or gone {len(info['ids']) - applied}"
    else:
        return await facade.safe_callback_answer(
            query, "Unknown view action.", show_alert=True
        )
    await facade.safe_callback_answer(query, "Queue view updated.")
    await facade.edit_message(
        query, html, buttons=buttons, force=True, min_interval=0, parse_mode="html"
    )
