from __future__ import annotations

import math
from contextlib import nullcontext
from typing import Any

from bot import batch_lock
from bot.utils.file_io import await_worker_completion
from bot.utils.queue_utils import QUEUE_SAVE_ERROR, QueueSnapshot, report_cancelled_queue_save


def _natural_tokens(text: str) -> tuple:
    from . import queue as facade

    parts = facade.re.split(r"(\d+)", str(text or ""))
    out = []
    for p in parts:
        if not p:
            continue
        if p.isdecimal() and len(p) < 20:
            out.append((0, int(p), ""))
        else:
            out.append((1, 0, p.casefold()))
    return tuple(out)


def _parse_leading_num(raw: Any, default: float) -> float:
    from . import queue as facade

    if raw is None:
        return default
    if isinstance(raw, (list, tuple)) and raw:
        raw = raw[0]
    m = facade.re.search(r"(\d+(?:\.\d+)?)", str(raw))
    if not m:
        return default
    try:
        return float(m.group(1))
    except (ValueError, TypeError):
        return default


def _series_sort_key(fname: str) -> tuple:
    """Sort key grouping by series title, season, and numeric episode via anitopy + natural fallback."""
    from . import queue as facade

    raw = str(fname or "")
    parsed: dict[str, Any] = {}
    try:
        import anitopy

        res = anitopy.parse(raw)
        if isinstance(res, dict):
            parsed = res
    except Exception:
        parsed = {}

    title = str(parsed.get("anime_title") or raw).strip().casefold()
    season_raw = parsed.get("anime_season")
    ep_raw = parsed.get("episode_number")
    from bot.utils.queue_utils import parse_tagged_episode

    tagged = parse_tagged_episode(raw, parsed_episode=ep_raw)
    if tagged is not None:
        title_prefix, tagged_season, ep_raw = tagged
        season_raw = tagged_season or season_raw
        if title_prefix and parse_tagged_episode(title) is not None:
            bare_title = facade.re.sub(r"^(?:\s*\[[^\]]+\])+\s*", "", title_prefix)
            title = (bare_title or title_prefix).strip().casefold()
    if season_raw is None:
        m_s = facade.re.search(
            r"\bS(\d{1,2})(?:E\d+|\b)", raw, flags=facade.re.IGNORECASE
        )
        if m_s:
            season_raw = m_s.group(1)
    if ep_raw is None:
        m_e = facade.re.search(
            r"\b(?:E|EP|Episode)[\s._-]*(\d+(?:\.\d+)?)\b",
            raw,
            flags=facade.re.IGNORECASE,
        )
        if m_e:
            ep_raw = m_e.group(1)

    has_ep = ep_raw is not None
    season_num = facade._parse_leading_num(season_raw, 1.0 if has_ep else 0.0)
    ep_num = facade._parse_leading_num(ep_raw, 999999.0)
    return (title, season_num, 0 if has_ep else 1, ep_num, facade._natural_tokens(raw))


def _sort_key_metric(key, val, meta_map: dict, mode: str, descending: bool):
    """Build total-order sort key ensuring missing size/duration metrics always stay at the tail."""
    from . import queue as facade

    if mode == "name":
        return str(val[0] or "").casefold()
    if mode == "series":
        return facade._series_sort_key(str(val[0] or ""))
    meta = meta_map.get(key) if isinstance(meta_map.get(key), dict) else {}
    raw_val = meta.get("size_bytes") if mode == "size" else meta.get("media_seconds")
    try:
        num = float(raw_val or 0.0)
    except (ValueError, TypeError, OverflowError):
        num = 0.0
    if not math.isfinite(num) or num <= 0:
        return (1, 0.0, str(val[0] or "").casefold())
    return (0, -num if descending else num, str(val[0] or "").casefold())


def _protected_telegram_slots(items: list[tuple[Any, Any]]) -> set[Any]:
    from . import queue as facade

    pinned = set(facade._get_in_flight_upload_qids())
    active = getattr(facade.einfo, "queue_id", None)
    if active is not None:
        pinned.add(active)
    if items:
        pinned.add(items[0][0])
    return pinned


def _fill_pending_slots(items, pinned, ordered_pending):
    pending = iter(ordered_pending)
    return [item if item[0] in pinned else next(pending) for item in items]


async def sort_queue(event, args, client=None):
    """
    Sort pending queue items without disturbing index 0 or the active job.
    Preserves priority lanes (`HIGH` -> `NORMAL` -> `LOW`).
    Usage: `/sortq size|dur|name|series [asc|desc]`
    """
    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_allowed(user):
        return await facade.try_delete(event)

    tokens = [t.strip().lower() for t in str(args or "").split() if t.strip()]
    key_aliases = {
        "size": "size",
        "sz": "size",
        "dur": "dur",
        "duration": "dur",
        "name": "name",
        "alpha": "name",
        "series": "series",
        "anime": "series",
        "ep": "series",
        "episode": "series",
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
        return await facade.reply_message(
            event,
            "<b>Usage:</b> <code>/sortq size|dur|name|series [asc|desc]</code>\n"
            "<i>Sorts pending items per priority lane while preserving index 0 (active job).</i>",
            quote=True,
            parse_mode="html",
        )

    slot1_changed = False
    old_next_key = None
    top_preview: list[str] = []
    pending_count = 0

    async with (
        report_cancelled_queue_save(lambda: facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)),
        facade.queue_lock,
    ):
        queue = facade.get_queue()
        items = list(queue.items())
        if len(items) <= 2:
            return await facade.reply_message(
                event,
                "<b>ℹ️ Need at least 2 pending items</b> to sort the queue.",
                quote=True,
                parse_mode="html",
            )

        pinned_keys = _protected_telegram_slots(items)
        pending = [(k, v) for k, v in items if k not in pinned_keys]
        if len(pending) < 2:
            return await facade.reply_message(
                event,
                "<b>ℹ️ Need at least 2 pending items</b> to sort the queue.",
                quote=True,
                parse_mode="html",
            )
        meta_map = dict(getattr(facade._bot, "queue_meta", None) or {})
        old_next_key = pending[0][0]

        # Sort independently inside each priority tier so HIGH -> NORMAL -> LOW lanes stay intact
        tiers: dict[int, list[tuple[Any, Any]]] = {2: [], 1: [], 0: []}
        for kv in pending:
            p = facade._get_item_priority(meta_map, kv[0])
            tiers.setdefault(p, []).append(kv)

        sorted_pending: list[tuple[Any, Any]] = []
        for p_tier in sorted(tiers.keys(), reverse=True):
            bucket = tiers[p_tier]
            if not bucket:
                continue
            if mode in ("name", "series"):
                bucket.sort(
                    key=lambda kv: facade._sort_key_metric(
                        kv[0], kv[1], meta_map, mode, False
                    ),
                    reverse=descending,
                )
            else:
                bucket.sort(
                    key=lambda kv: facade._sort_key_metric(
                        kv[0], kv[1], meta_map, mode, descending
                    )
                )
            sorted_pending.extend(bucket)

        rebuilt = _fill_pending_slots(items, pinned_keys, sorted_pending)
        before = QueueSnapshot()
        queue.clear()
        queue.update(rebuilt)
        facade.bump_queue_version()
        slot1_changed = old_next_key != sorted_pending[0][0]
        pending_count = len(sorted_pending)
        top_preview = [
            f"{i}. {kv[1][0]}" for i, kv in enumerate(sorted_pending[:5], start=1)
        ]

        saved = await before.persist(facade.save2db)
    if not saved:
        return await facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)
    if slot1_changed and old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

        reconcile_prefetch_with_queue(facade.get_queue())

    order_lbl = "desc" if descending else "asc"
    summary = (
        f"<b>🔀 Sorted <code>{pending_count}</code> pending job(s)</b> "
        f"(<code>{facade.html_escape(mode)} {order_lbl}</code>):\n"
        + facade.expandable_quote("\n".join(top_preview))
    )
    return await facade.reply_message(event, summary, quote=True, parse_mode="html")


async def move_queue(event, args, client=None):
    """
    Move a pending queue item to another pending position (1 or higher).
    Usage: `/move <from_idx> <to_idx>`
    """
    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_allowed(user):
        return await facade.try_delete(event)

    tokens = [t.strip() for t in str(args or "").split() if t.strip()]
    if len(tokens) != 2 or not (tokens[0].isdigit() and tokens[1].isdigit()):
        return await facade.reply_message(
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

    async with (
        report_cancelled_queue_save(lambda: facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)),
        facade.queue_lock,
    ):
        queue = facade.get_queue()
        if not queue:
            return await facade.reply_message(
                event, "<b>ℹ️ Queue is empty.</b>", quote=True, parse_mode="html"
            )
        items = list(queue.items())
        pinned_keys = _protected_telegram_slots(items)
        if any(
            0 <= index < len(items) and items[index][0] in pinned_keys
            for index in (src_idx, dst_idx)
        ):
            return await facade.reply_message(
                event,
                "<b>⚠️ Cannot move index 0 or the currently executing job.</b>",
                quote=True,
                parse_mode="html",
            )
        if src_idx < 1 or dst_idx < 1 or src_idx >= len(items) or dst_idx >= len(items):
            upper = len(items) - 1
            return await facade.reply_message(
                event,
                f"<b>⚠️ Indices must be between <code>1</code> and <code>{upper}</code>.</b>",
                quote=True,
                parse_mode="html",
            )
        if src_idx == dst_idx:
            return await facade.reply_message(
                event,
                f"<b>ℹ️ Item <code>#{src_idx}</code> is already at position <code>{dst_idx}</code>.</b>",
                quote=True,
                parse_mode="html",
            )

        slots = [idx for idx, (qid, _) in enumerate(items) if qid not in pinned_keys]
        pending = [items[idx] for idx in slots]
        old_next_key = pending[0][0]
        moved_item = pending.pop(slots.index(src_idx))
        pending.insert(slots.index(dst_idx), moved_item)
        rebuilt = _fill_pending_slots(items, pinned_keys, pending)
        before = QueueSnapshot()
        queue.clear()
        queue.update(rebuilt)
        facade.bump_queue_version()
        slot1_changed = old_next_key != pending[0][0]
        moved_name = moved_item[1][0]

        saved = await before.persist(facade.save2db)
    if not saved:
        return await facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)
    if slot1_changed and old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

        reconcile_prefetch_with_queue(facade.get_queue())

    return await facade.reply_message(
        event,
        f"<b>↕️ Moved job <code>#{src_idx} → #{dst_idx}</code></b>\n"
        f"<code>{facade.html_escape(moved_name)}</code>",
        quote=True,
        parse_mode="html",
    )


async def _execute_bulk_queue_action(
    action: str,
    expr: str,
    *,
    action_arg: str | None = None,
    actor_id: Any = None,
    reviewed_ids: frozenset | None = None,
    expected_revision: int | None = None,
) -> tuple[bool, str, int]:
    """Execute an atomic bulk queue mutation under `queue_lock` with 1-step 10m undo + single DB write."""
    from bot.utils.queue_query import match_queue_items, save_queue_undo_snapshot

    from . import queue as facade

    act = str(action or "").strip().lower()
    dedup = act == "dedup"
    if dedup:
        act = "del"
    if act not in ("top", "bottom", "del", "preset", "target", "pri", "pause", "resume"):
        return False, f"Unknown bulk action <code>{facade.html_escape(act)}</code>.", 0

    resolved_preset: str | None = None
    clear_preset = False
    if act == "preset":
        raw_p = str(action_arg or "").strip()
        if not raw_p:
            return (
                False,
                "<b>Usage:</b> <code>/qbulk preset &lt;name|none&gt; &lt;expr&gt;</code>",
                0,
            )
        if raw_p.lower() in ("none", "default", "off", "-"):
            clear_preset = True
        else:
            from bot.utils.preset_utils import get_preset

            p_entry = get_preset(raw_p)
            if not p_entry:
                return (
                    False,
                    f"<b>⚠️ Unknown preset:</b> <code>{facade.html_escape(raw_p)}</code>",
                    0,
                )
            resolved_preset = p_entry["name"]

    resolved_target_bytes: int | None = None
    resolved_target_label: str | None = None
    clear_target = False
    if act == "target":
        raw_t = str(action_arg or "").strip()
        if not raw_t:
            return (
                False,
                "<b>Usage:</b> <code>/qbulk target &lt;spec|none&gt; &lt;expr&gt;</code>",
                0,
            )
        if raw_t.lower() in ("none", "off", "-"):
            clear_target = True
        else:
            from bot.utils.target_size import parse_target_size_spec

            try:
                resolved_target_bytes, resolved_target_label = parse_target_size_spec(
                    raw_t
                )
            except ValueError as exc:
                return (
                    False,
                    f"<b>⚠️ Invalid target size:</b> <code>{facade.html_escape(str(exc))}</code>",
                    0,
                )

    resolved_pri = 1
    if act == "pri":
        raw_pr = str(action_arg or "").strip().lower()
        if raw_pr not in facade._PRIORITY_MAP:
            return (
                False,
                "<b>Usage:</b> <code>/qbulk pri high|normal|low &lt;expr&gt;</code>",
                0,
            )
        resolved_pri = facade._PRIORITY_MAP[raw_pr]

    deleted_keys: list[Any] = []
    old_next_key: Any = None
    slot1_changed = False
    affected = 0

    async with facade.queue_lock, (batch_lock if act == "del" else nullcontext()):
        if expected_revision is not None and facade._bot.queue_version != expected_revision:
            raise QueueRevisionConflict("Refresh queue")
        queue = facade.get_queue()
        if not queue:
            return False, "<b>ℹ️ Queue is empty.</b>", 0
        items = list(queue.items())
        active_id = getattr(facade.einfo, "queue_id", None)
        meta_map = getattr(facade._bot, "queue_meta", None)
        if not isinstance(meta_map, dict):
            meta_map = {}
            facade._bot.queue_meta = meta_map

        in_flight_uploads = facade._get_in_flight_upload_qids()
        if reviewed_ids is not None:
            matches = [
                (idx, key, entry)
                for idx, (key, entry) in enumerate(items)
                if (idx > 0 or (act == "resume" and (meta_map.get(key) or {}).get("host_paused")))
                and key in reviewed_ids
                and key != active_id
                and key not in in_flight_uploads
            ]
        else:
            try:
                matches = match_queue_items(
                    items,
                    meta_map,
                    expr,
                    active_id=active_id,
                    in_flight_qids=in_flight_uploads,
                    include_active=act == "resume",
                )
            except ValueError as exc:
                return (
                    False,
                    f"<b>⚠️ Invalid filter:</b> <code>{facade.html_escape(str(exc))}</code>",
                    0,
                )

        if act in ("pause", "resume"):
            matches = [m for m in matches if m[1] != active_id and m[1] not in in_flight_uploads
                       and isinstance(meta_map.get(m[1], {}), dict)
                       and bool(meta_map.get(m[1],{}).get("host_paused")) == (act == "resume")]
        if act in ("preset", "target"):
            from bot.workers.uploaders.receipts import has_receipt_state

            matches = [m for m in matches if not has_receipt_state(meta_map.get(m[1]))]
        if dedup:
            from bot.utils.ytdlp_utils import find_duplicate_queue_qids
            protected = {items[0][0], active_id, *in_flight_uploads}
            duplicates = set(find_duplicate_queue_qids(queue,meta_map,protected_qids=protected,scope="queue_only"))
            matches = [m for m in matches if m[1] in duplicates]
        if expected_revision is not None and reviewed_ids is not None and len(matches) != len(reviewed_ids):
            raise QueueRevisionConflict("Selection changed")
        if len(matches)>5000:
            return False, "Narrow the selection to at most 5000 jobs.", 0
        if actor_id is not None and not facade.user_is_owner(actor_id):
            matches = [
                m
                for m in matches
                if isinstance(m[2], (list, tuple))
                and len(m[2]) > 1
                and m[2][1][0] == actor_id
            ]

        if not matches:
            return (
                False,
                f"<b>ℹ️ 0 pending jobs matched</b> <code>{facade.html_escape(expr)}</code>.",
                0,
            )

        # Publish undo only for a committed mutation.
        label_str = (
            f"/qbulk {act}" + (f" {action_arg}" if action_arg else "") + f" {expr}"
        )
        before = QueueSnapshot(deleting=act == "del")

        from bot.utils.queue_utils import get_first_pending_slot

        _, old_next_key = get_first_pending_slot(items, include_slot_zero=True)
        matched_keys = {k for _, k, _ in matches}
        affected = len(matched_keys)

        pinned = [items[0]]
        pinned_keys = {items[0][0]}
        for k, v in items[1:]:
            if (active_id is not None and k == active_id) or k in in_flight_uploads:
                if k not in pinned_keys:
                    pinned.append((k, v))
                    pinned_keys.add(k)
        pending = [(k, v) for k, v in items if k not in pinned_keys]

        def _mark_bulk_explicit_field(m: dict[str, Any], field: str) -> None:
            exp = {
                str(x).strip().lower() for x in (m.get("explicit_fields") or ()) if x
            }
            exp.add(field)
            m["explicit_fields"] = sorted(exp)

        if act in ("pause","resume"):
            for k in matched_keys:
                row = dict(meta_map.get(k) or {})
                if act == "pause":
                    row["host_paused"] = True
                else:
                    row.pop("host_paused",None)
                meta_map[k] = row
        elif act == "top":
            if getattr(facade._bot,"queue_scheduler","fifo") != "fifo":
                for k in matched_keys:
                    meta_map[k] = dict(meta_map.get(k) or {},queue_front=True)
            chosen = [kv for kv in pending if kv[0] in matched_keys]
            rest = [kv for kv in pending if kv[0] not in matched_keys]
            rebuilt = pinned + chosen + rest
            queue.clear()
            queue.update(rebuilt)
        elif act == "bottom":
            chosen = [kv for kv in pending if kv[0] in matched_keys]
            rest = [kv for kv in pending if kv[0] not in matched_keys]
            rebuilt = pinned + rest + chosen
            queue.clear()
            queue.update(rebuilt)
        elif act == "del":
            deleted_keys = list(matched_keys)
            facade._remove_job_metadata(deleted_keys)
            for k in deleted_keys:
                queue.pop(k, None)
                await facade.clean_batch(key=k)
        elif act == "preset":
            for k in matched_keys:
                m = dict(meta_map.get(k) or {})
                if clear_preset:
                    m.pop("preset", None)
                else:
                    m["preset"] = resolved_preset
                _mark_bulk_explicit_field(m, "preset")
                meta_map[k] = m
        elif act == "target":
            for k in matched_keys:
                m = dict(meta_map.get(k) or {})
                m.pop("target_size", None)
                if clear_target:
                    m.pop("target_size_bytes", None)
                    m.pop("target_size_label", None)
                else:
                    m["target_size_bytes"] = int(resolved_target_bytes)
                    m["target_size_label"] = str(resolved_target_label)
                _mark_bulk_explicit_field(m, "target")
                meta_map[k] = m
        elif act == "pri":
            for k in matched_keys:
                m = dict(meta_map.get(k) or {})
                if resolved_pri == 1:
                    m.pop("priority", None)
                else:
                    m["priority"] = resolved_pri
                _mark_bulk_explicit_field(m, "pri")
                meta_map[k] = m
            # Re-order pending items stably by priority lane (HIGH -> NORMAL -> LOW)
            re_pending = sorted(
                pending,
                key=lambda kv: -facade._get_item_priority(meta_map, kv[0]),
            )
            queue.clear()
            queue.update(pinned + re_pending)

        new_items = list(queue.items())
        _, new_next_key = get_first_pending_slot(new_items, include_slot_zero=True)
        slot1_changed = old_next_key != new_next_key
        facade.bump_queue_version()

        save = facade.save2db_queue_and_batches if deleted_keys else facade.save2db
        if not await before.persist(save, finalize_removals=False):
            return False, QUEUE_SAVE_ERROR, 0
        # Record deletions before capturing the undo sequence; they belong to
        # this operation, not to a later, independent removal.
        removed = before.record_removals()
        save_queue_undo_snapshot(
            before.queue, before.meta, label_str,
            batches=before.batches, deleted_keys=deleted_keys,
            action=act, matched_keys=matched_keys,
        )
        if deleted_keys:
            facade._finish_removals(deleted_keys)
        await before.discard_removed_subtitles(removed)

    if not deleted_keys and (act in ("pause","resume") or (slot1_changed and old_next_key is not None)):
        from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

        reconcile_prefetch_with_queue(facade.get_queue())

    verb_map = {
        "pause": f"Paused {affected} pending jobs",
        "resume": f"Resumed {affected} pending jobs",
        "top": f"⬆️ Promoted <code>{affected}</code> job(s) to top of queue",
        "bottom": f"⬇️ Moved <code>{affected}</code> job(s) to bottom of queue",
        "del": f"🗑 Removed <code>{affected}</code> job(s) from queue",
        "preset": (
            f"🎛 Reset preset to Default on <code>{affected}</code> job(s)"
            if clear_preset
            else f"🎛 Set preset <code>{facade.html_escape(resolved_preset)}</code> on <code>{affected}</code> job(s)"
        ),
        "target": (
            f"🎯 Cleared target size on <code>{affected}</code> job(s)"
            if clear_target
            else f"🎯 Set target <code>{facade.html_escape(resolved_target_label)}</code> on <code>{affected}</code> job(s)"
        ),
        "pri": f"🚦 Set priority <code>{facade.html_escape(str(action_arg))}</code> on <code>{affected}</code> job(s)",
    }
    html = (
        f"<b>{verb_map[act]}</b>\n"
        f"• <b>Filter:</b> <code>{facade.html_escape(expr)}</code>\n"
        f"<i>Use <code>/qundo</code> within 10 minutes to revert this change.</i>"
    )
    if affected:
        from bot.utils.operations_audit import actor_scope, record
        from bot.utils.msg_utils import user_is_owner

        if actor_id is None:
            record("bulk_queue_edit", count=affected)
        else:
            with actor_scope(actor_id, "owner" if user_is_owner(actor_id) else "operator"):
                record("bulk_queue_edit", count=affected)
    return True, html, affected


async def qbulk_cmd(event, args, client=None):
    """Apply atomic bulk mutations to matching pending queue items (`/qbulk top|bottom|del|preset|target|pri ...`)."""
    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_allowed(user):
        return await facade.try_delete(event)

    raw = str(args or "").strip()
    if raw.casefold() in ("sort episode", "sort natural"):
        if not facade.user_is_owner(user):
            return await facade.reply_message(event, "Owner only!", quote=True)
        try:
            result = await sort_pending("natural")
        except RuntimeError:
            return await event.reply(QUEUE_SAVE_ERROR)
        return await event.reply(f"Sorted {result['sorted']} pending jobs and {result['batches']} batches.")
    if not raw:
        usage = (
            "<b>⚡ /qbulk Usage</b>\n"
            "• <code>/qbulk pause|resume|dedup host:example.org</code> — matching pending jobs\n"
            "• <code>/qbulk sort episode</code> — Sort pending jobs and batches\n"
            "• <code>/qbulk top &lt;expr&gt;</code> — Promote all matches to top\n"
            "• <code>/qbulk bottom &lt;expr&gt;</code> — Push all matches to bottom\n"
            "• <code>/qbulk del &lt;expr&gt;</code> — Delete all matching pending jobs\n"
            "• <code>/qbulk preset &lt;name|none&gt; &lt;expr&gt;</code> — Assign/clear preset\n"
            "• <code>/qbulk target &lt;spec|none&gt; &lt;expr&gt;</code> — Assign/clear target size\n"
            "• <code>/qbulk pri &lt;high|normal|low&gt; &lt;expr&gt;</code> — Assign priority lane\n\n"
            "<i>Never touches active slot #0. Use <code>/qundo</code> within 10m to undo.</i>"
        )
        return await facade.reply_message(event, usage, quote=True, parse_mode="html")

    parts = raw.split(maxsplit=1)
    act = parts[0].strip().lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    action_arg = None
    expr = rest

    if act in ("preset", "target", "pri"):
        sub = rest.split(maxsplit=1)
        if len(sub) < 2:
            return await facade.reply_message(
                event,
                f"<b>Usage:</b> <code>/qbulk {facade.html_escape(act)} &lt;value&gt; &lt;filter_expr&gt;</code>",
                quote=True,
                parse_mode="html",
            )
        action_arg, expr = sub[0].strip(), sub[1].strip()
    elif not expr:
        return await facade.reply_message(
            event,
            f"<b>Usage:</b> <code>/qbulk {facade.html_escape(act)} &lt;filter_expr&gt;</code>",
            quote=True,
            parse_mode="html",
        )

    async with report_cancelled_queue_save(lambda: facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)):
        _, html, _ = await facade._execute_bulk_queue_action(
            act, expr, action_arg=action_arg, actor_id=user
        )
    return await facade.reply_message(event, html, quote=True, parse_mode="html")


async def qundo_cmd(event, args, client=None):
    """Revert the last `/qbulk` (or `/qfilter` bulk) mutation within 10 minutes (`/qundo`)."""
    from bot.utils.queue_query import (
        get_completed_qids_since_snapshot,
        peek_queue_undo_snapshot,
        pop_queue_undo_snapshot,
    )

    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_allowed(user):
        return await facade.try_delete(event)
    if not facade.user_is_owner(user):
        return await facade.reply_message(
            event,
            "<b>🔒 Only the owner can run /qundo.</b>",
            quote=True,
            parse_mode="html",
        )

    async with (
        report_cancelled_queue_save(lambda: facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)),
        facade.queue_lock,
        batch_lock,
    ):
        snap = peek_queue_undo_snapshot(max_age_s=600.0)
        if not snap:
            return await facade.reply_message(
                event,
                "<b>ℹ️ Nothing to undo</b> (no recent bulk queue change within the last 10 minutes).",
                quote=True,
                parse_mode="html",
            )

        old_next_key = None
        restored_count = 0
        queue = facade.get_queue()
        cur_items = list(queue.items())
        from bot.utils.queue_utils import get_first_pending_slot

        _, old_next_key = get_first_pending_slot(cur_items, include_slot_zero=True)
        active_id = getattr(facade.einfo, "queue_id", None)

        # Preserve current active running slot 0 and any Stage 2 / Stage 3 active job
        in_flight_uploads = facade._get_in_flight_upload_qids()
        pinned: list[tuple[Any, Any]] = []
        pinned_keys: set[Any] = set()
        if cur_items:
            pinned.append(cur_items[0])
            pinned_keys.add(cur_items[0][0])
            for k, v in cur_items[1:]:
                if (active_id is not None and k == active_id) or k in in_flight_uploads:
                    if k not in pinned_keys:
                        pinned.append((k, v))
                        pinned_keys.add(k)

        if snap["action"] == "sort":
            from bot.utils.queue_utils import get_protected_qids

            pinned_keys = get_protected_qids(queue, include_slot_zero=not facade._bot.paused)
        snap_items = snap.get("queue_items") or []
        snap_meta = snap.get("queue_meta") or {}
        deleted = snap["deleted_keys"]
        removed = get_completed_qids_since_snapshot(snap) | snap["removed_again"]
        # A live key previously removed and re-enqueued belongs to a new job.
        snap_pending = [
            (k, queue.get(k, v)) for k, v in snap_items
            if k not in pinned_keys and k not in removed
            and ((k in queue) != (k in deleted))
        ]
        restored = {k for k, _ in snap_pending}
        new_since_snap = [
            (k, v) for k, v in cur_items if k not in pinned_keys and k not in restored
        ]
        rebuilt = pinned + snap_pending + new_since_snap
        before = QueueSnapshot(batches=True)
        if snap["action"] == "sort":
            # Keep protected and newly inserted jobs at their current positions.
            pending = iter(snap_pending)
            rebuilt = [next(pending) if k in restored else (k, v) for k, v in cur_items]
            for key in restored & snap["batches"].keys() & before.batches.keys():
                info, flags = before.batches[key]
                order = dict.fromkeys([*snap["batches"][key], *flags])
                facade._bot.batch_queue[key] = [info, {i: flags[i] for i in order if i in flags}]
        for key in restored & deleted:
            if key in snap["batches"]:
                facade._bot.batch_queue[key] = facade.copy.deepcopy(snap["batches"][key])
        queue.clear()
        queue.update(rebuilt)

        cur_meta = facade._bot.queue_meta
        for key in snap_meta.keys() - queue.keys():
            cur_meta.pop(key, None)
        detached = 0
        for key in restored & deleted:
            if key in snap_meta:
                meta = facade.copy.deepcopy(snap_meta[key])
                # Committed deletions already discarded the uploaded file.
                if meta.pop("web_subtitle", None):
                    meta.pop("subtitle_mode", None)
                    detached += 1
                cur_meta[key] = meta

        # Undo only the fields the bulk action owned. Keep later studio edits.
        action = snap["action"]
        fields = {
            "pause": ("host_paused",), "resume": ("host_paused",), "top": ("queue_front",),
            "pri": ("priority",),
            "preset": ("preset",),
            "target": ("target_size", "target_size_bytes", "target_size_label"),
        }.get(action)
        if fields:
            from bot.workers.uploaders.receipts import has_receipt_state

            for key in restored & snap["matched_keys"]:
                if action in ("preset", "target") and has_receipt_state(cur_meta.get(key)):
                    continue
                old = snap_meta.get(key) or {}
                meta = dict(cur_meta.get(key) or {})
                for field in fields:
                    if field in old:
                        meta[field] = old[field]
                    else:
                        meta.pop(field, None)
                explicit = set(meta.get("explicit_fields") or ())
                if action not in (old.get("explicit_fields") or ()):
                    explicit.discard(action)
                if explicit or "explicit_fields" in old:
                    meta["explicit_fields"] = sorted(explicit)
                else:
                    meta.pop("explicit_fields", None)
                if meta or key in snap_meta:
                    cur_meta[key] = meta
                else:
                    cur_meta.pop(key, None)

        # Restore metadata first so the lane helper sees the pre-bulk priorities.
        if new_since_snap:
            for key, _ in new_since_snap:
                queue.pop(key)
            for key, entry in new_since_snap:
                facade._insert_queue_item_with_priority(
                    queue, key, entry, facade._get_item_priority(cur_meta, key), cur_meta
                )

        saved = await before.persist(facade.save2db_queue_and_batches)
        if saved:
            pop_queue_undo_snapshot()
            facade.sync_active_queue_uids()
            facade.bump_queue_version()
            restored_count = len(queue)

    if not saved:
        return await facade.reply_message(event, QUEUE_SAVE_ERROR, quote=True)
    if old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

        reconcile_prefetch_with_queue(facade.get_queue())

    label = str(snap.get("label") or "bulk operation")
    note = f"\nRe-upload subtitles for {detached} restored job(s)." if detached else ""
    return await facade.reply_message(
        event,
        f"<b>↩️ Queue Undo Complete</b>\n"
        f"• <b>Reverted:</b> <code>{facade.html_escape(label)}</code>\n"
        f"• <b>Queue Size:</b> <code>{restored_count}</code> item(s){note}",
        quote=True,
        parse_mode="html",
    )


class QueueRevisionConflict(ValueError):
    """The queue changed since the caller loaded its rows."""


async def sort_pending(mode, revision=None, *, descending: bool = False):
    """Keep protected positions and torrent indices stable. Reorder only pending selections."""
    from bot.utils.queue_utils import get_protected_qids, natural_episode_sort_key
    from . import queue as facade

    norm_mode = str(mode or "").strip().lower()
    if norm_mode == "duration":
        norm_mode = "dur"
    if norm_mode not in ("natural", "size", "dur", "name", "series"):
        raise ValueError("Invalid sort mode")
    async with facade.queue_lock, batch_lock:
        if revision is not None and revision != facade._bot.queue_version:
            raise QueueRevisionConflict("Queue changed, refresh before sorting")
        queue = facade.get_queue()
        pinned = get_protected_qids(queue, include_slot_zero=not facade._bot.paused)
        meta = facade._bot.queue_meta
        pending = [qid for qid in queue if qid not in pinned]
        batches = facade._bot.batch_queue

        def sorted_items():
            tiers: dict[int, list[Any]] = {}
            for qid in pending:
                p = facade._get_item_priority(meta, qid)
                tiers.setdefault(p, []).append(qid)
            order: list[Any] = []
            for p_tier in sorted(tiers.keys(), reverse=True):
                bucket = tiers[p_tier]
                if norm_mode == "natural":
                    bucket.sort(key=lambda qid: natural_episode_sort_key(queue[qid][0]), reverse=descending)
                elif norm_mode in ("name", "series"):
                    bucket.sort(
                        key=lambda qid: _sort_key_metric(qid, queue[qid], meta, norm_mode, False),
                        reverse=descending,
                    )
                else:
                    bucket.sort(
                        key=lambda qid: _sort_key_metric(qid, queue[qid], meta, norm_mode, descending)
                    )
                order.extend(bucket)
            selected = {}
            for qid in pending:
                if norm_mode == "natural" and qid in batches:
                    info, flags = batches[qid]
                    files = getattr(info, "file_list", None)
                    # Legacy batches can retain selections without file names.
                    # Preserve their selection and let the remaining queue sort.
                    if not isinstance(files, (list, tuple)) or any(
                        type(idx) is not int or not 0 <= idx < len(files) for idx in flags
                    ):
                        continue
                    indices = sorted(flags, key=lambda idx: natural_episode_sort_key(files[idx]), reverse=descending)
                    selected[qid] = [info, {idx: flags[idx] for idx in indices}]
            return order, selected

        # The worker reads live maps owned by both locks. Cancellation must
        # not release those locks until the read has actually finished.
        order, selected = await await_worker_completion(facade.asyncio.to_thread(sorted_items))
        before = QueueSnapshot(batches=True)
        it = iter(order)
        keys = [k if k in pinned else next(it) for k in queue]
        queue.clear()
        queue.update((k, before.queue[k]) for k in keys)
        batches.update(selected)
        if not await before.persist(facade.save2db_queue_and_batches if selected else facade.save2db):
            raise RuntimeError(QUEUE_SAVE_ERROR)
        from bot.utils.queue_query import save_queue_undo_snapshot

        # Sorting owns only order. Avoid snapshotting live Telegram handles or later edits.
        save_queue_undo_snapshot(
            dict.fromkeys(pending), {}, f"sort {norm_mode}", action="sort",
            batches={key: list(before.batches[key][1]) for key in selected},
        )
        facade.bump_queue_version()
        rev = facade._bot.queue_version
    if pending != order:
        from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

        reconcile_prefetch_with_queue(facade.get_queue())
    return {"ok": True, "sorted": len(order), "batches": len(selected), "revision": rev}
