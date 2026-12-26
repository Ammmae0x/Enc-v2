from __future__ import annotations

from bot.utils.file_io import file_io
import asyncio
from contextlib import nullcontext
from typing import Any

from bot import batch_lock
from bot.utils.queue_utils import QUEUE_SAVE_ERROR, QueueSnapshot, report_cancelled_queue_save


def sync_active_queue_uids() -> dict[str, Any]:
    """Rebuild O(1) `_active_queue_uids` from current `_bot.queue` and `_bot.queue_meta`."""
    from . import queue as facade

    facade._active_queue_uids.clear()
    q_map = getattr(facade._bot, "queue", None) or {}
    meta_map = getattr(facade._bot, "queue_meta", None) or {}
    for qid in q_map:
        meta = meta_map.get(qid)
        if isinstance(meta, dict):
            uid = str(meta.get("file_unique_id") or "").strip()
            if uid:
                facade._active_queue_uids[uid] = qid
    return facade._active_queue_uids


def remove_active_queue_uid(qid: Any, uid: str | None = None) -> None:
    """Remove `qid` (and optional `uid`) from `_active_queue_uids`."""
    from . import queue as facade

    if uid:
        u_str = str(uid).strip()
        if facade._active_queue_uids.get(u_str) == qid:
            facade._active_queue_uids.pop(u_str, None)
            return
    for k, v in list(facade._active_queue_uids.items()):
        if v == qid:
            facade._active_queue_uids.pop(k, None)


def _extract_media_unique_id(message: Any) -> str | None:
    """Return real string `file_unique_id` from Telegram video/document (ignores mock placeholders)."""
    for attr in ("video", "document"):
        media = getattr(message, attr, None)
        if media is None:
            continue
        raw = getattr(media, "file_unique_id", None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _disambiguate_filename(
    name: str, unique_id: str | None, existing_names: set[str]
) -> str:
    """Auto-disambiguate colliding generic filenames (`video.mp4` -> `video_a1b2.mp4`) for distinct files."""
    from . import queue as facade

    if name not in existing_names:
        return name
    stem, ext = facade.os.path.splitext(str(name or "video.mp4"))
    seed = f"{unique_id or name}:{facade.time.time_ns()}".encode(
        "utf-8", errors="ignore"
    )
    h4 = facade.hashlib.blake2s(seed, digest_size=2).hexdigest()
    cand = f"{stem}_{h4}{ext}"
    counter = 1
    while cand in existing_names:
        cand = f"{stem}_{h4}{counter}{ext}"
        counter += 1
    return cand


def _format_age_short(ts: float) -> str:
    from . import queue as facade

    delta = max(0.0, facade.time.time() - float(ts or 0.0))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _register_dup_force_token(
    chat_id: Any, msg_id: Any, args: Any, sender_id: Any, flag: Any = None,
    *, track_map: list[str] | None = None,
) -> str:
    from . import queue as facade

    now = facade.time.time()
    for k in list(facade._DUP_FORCE_TOKENS.keys()):
        if (
            now - float(facade._DUP_FORCE_TOKENS[k].get("ts", 0.0))
        ) > facade._DUP_FORCE_TTL:
            facade._DUP_FORCE_TOKENS.pop(k, None)
    # Strip multi-video numeric countdown so Force Enqueue only re-queues this single message
    safe_args = None if (args is not None and str(args).strip().isdigit()) else args
    tok = facade.secrets.token_hex(4)
    facade._DUP_FORCE_TOKENS[tok] = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "args": safe_args,
        "flag": flag,
        "sender_id": sender_id,
        "ts": now,
    }
    if track_map:
        facade._DUP_FORCE_TOKENS[tok]["track_map"] = list(track_map)
    while len(facade._DUP_FORCE_TOKENS) > facade._DUP_FORCE_CAP:
        facade._DUP_FORCE_TOKENS.popitem(last=False)
    return tok


def _extract_yt_collection_flags(
    raw_args: str,
) -> tuple[str, int | None, int | None, int | None, str, bool, str | None]:
    """Strip --limit/-limit, --start/-start, --end/-end, --order/-order, and -y from -yt args."""
    import shlex

    try:
        tokens = shlex.split(raw_args)
    except ValueError:
        tokens = raw_args.split()
    kept: list[str] = []
    limit_val: int | None = None
    start_val: int | None = None
    end_val: int | None = None
    order_val = "as-listed"
    skip_preview = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-y", "--yes"):
            skip_preview = True
            i += 1
            continue
        matched = False
        for key, names in (
            ("limit", ("--limit", "-limit")),
            ("start", ("--start", "-start")),
            ("end", ("--end", "-end")),
            ("order", ("--order", "-order")),
        ):
            val = None
            for nm in names:
                if low == nm:
                    if i + 1 >= len(tokens):
                        return raw_args, None, None, None, order_val, skip_preview, f"Missing value for {nm}"
                    val = tokens[i + 1]
                    i += 2
                    matched = True
                    break
                if low.startswith(nm + "="):
                    val = tok.split("=", 1)[1]
                    i += 1
                    matched = True
                    break
            if matched:
                if key == "order":
                    ov = str(val).strip().lower()
                    if ov not in ("as-listed", "newest", "oldest"):
                        return (
                            raw_args,
                            None,
                            None,
                            None,
                            order_val,
                            skip_preview,
                            "Order must be one of: as-listed, newest, oldest",
                        )
                    order_val = ov
                else:
                    raw_val = str(val).strip()
                    if key == "limit" and raw_val.lower() == "all":
                        from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT

                        limit_val = MAX_PLAYLIST_ITEMS_LIMIT
                    elif not raw_val.isdigit():
                        return (
                            raw_args,
                            None,
                            None,
                            None,
                            order_val,
                            skip_preview,
                            f"Invalid integer for --{key}: {val}",
                        )
                    else:
                        num = int(raw_val)
                        if key == "limit":
                            from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT

                            if not 1 <= num <= MAX_PLAYLIST_ITEMS_LIMIT:
                                return (
                                    raw_args,
                                    None,
                                    None,
                                    None,
                                    order_val,
                                    skip_preview,
                                    f"Item limit must be between 1 and {MAX_PLAYLIST_ITEMS_LIMIT} (or 'all')",
                                )
                            limit_val = num
                        elif key == "start":
                            if num < 1:
                                return raw_args, None, None, None, order_val, skip_preview, "Start index must be >= 1"
                            start_val = num
                        elif key == "end":
                            if num < 1:
                                return raw_args, None, None, None, order_val, skip_preview, "End index must be >= 1"
                            end_val = num
                break
        if not matched:
            kept.append(tok)
            i += 1
    if start_val is not None and end_val is not None and end_val < start_val:
        return raw_args, None, None, None, order_val, skip_preview, "End index must be >= start index"
    cleaned = " ".join(shlex.quote(t) for t in kept)
    return cleaned, limit_val, start_val, end_val, order_val, skip_preview, None


def _register_yt_collection_token(
    *,
    chat_id: Any,
    sender_id: Any,
    base_msg_id: Any,
    items: list[dict[str, Any]],
    options: dict[str, Any],
    title: str,
    kind: str,
    total_discovered: int,
    skipped_dups: int,
) -> str:
    from . import queue as facade

    now = facade.time.time()
    for k in list(facade._YT_COLLECTION_TOKENS.keys()):
        if (now - float(facade._YT_COLLECTION_TOKENS[k].get("ts", 0.0))) > facade._YT_COLLECTION_TTL:
            facade._YT_COLLECTION_TOKENS.pop(k, None)
    tok = facade.secrets.token_hex(4)
    facade._YT_COLLECTION_TOKENS[tok] = {
        "chat_id": chat_id,
        "sender_id": sender_id,
        "base_msg_id": base_msg_id,
        "items": list(items),
        "options": dict(options),
        "title": title,
        "kind": kind,
        "total_discovered": total_discovered,
        "skipped_dups": skipped_dups,
        "ts": now,
    }
    while len(facade._YT_COLLECTION_TOKENS) > facade._YT_COLLECTION_CAP:
        facade._YT_COLLECTION_TOKENS.popitem(last=False)
    return tok


async def _enqueue_yt_collection_items(
    items: list[dict[str, Any]],
    *,
    chat_id: Any,
    user_id: Any,
    base_msg_id: Any,
    options: dict[str, Any],
) -> tuple[int, int, bool]:
    """Lazily enqueue yt-dlp collection entries with dedup and rollback-safe persistence."""
    from bot.utils.history_utils import history_records_for_dedup
    from bot.utils.ytdlp_utils import configured_url_dedup_scope, partition_duplicates

    from . import queue as facade

    queue = facade.get_queue()
    hist = getattr(facade._bot, "encode_history", None)
    seen_ids = (
        hist.get("seen_unique_ids")
        if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict)
        else {}
    )
    hist_records = history_records_for_dedup()
    default_v = options.get("cust_v") or facade.get_v()
    default_f = options.get("cust_fil") or await file_io(facade.get_f)
    explicit_ar = set(options.get("explicit_ar_fields") or ())
    yt_height = options.get("yt_height") or getattr(facade._bot, "ytdlp_default_quality", "best")
    coll_title = str(options.get("collection_title") or "")
    force_name = options.get("force_name")
    added = 0
    async with facade.queue_lock:
        fresh, skipped = partition_duplicates(
            items, queue, facade._bot.queue_meta, seen_ids, hist_records, scope=configured_url_dedup_scope()
        )
        if not fresh:
            return 0, len(skipped), True
        existing_names = {
            str(item[0]) for item in queue.values() if isinstance(item, (list, tuple)) and item
        }
        before = QueueSnapshot()
        staged_by_pri: dict[int, list[tuple[Any, list[Any]]]] = {2: [], 1: [], 0: []}
        for idx, item in enumerate(fresh):
            from bot.utils import media_naming

            if force_name and len(fresh) == 1:
                item_name = force_name
                item_provisional = False
            else:
                item_name, item_provisional = media_naming.derive_provisional_filename(
                    item["url"],
                    known_title=item.get("title"),
                    ext=".mkv",
                    existing_names=existing_names,
                    prefer_direct_leaf=False,
                )
            existing_names.add(item_name)
            seed = f"yt_{base_msg_id}_{idx}_{facade.secrets.token_hex(4)}"
            _l_qid = (chat_id, seed)
            while _l_qid in queue or _l_qid in facade._bot.queue_meta:
                _l_qid = (chat_id, f"{seed}_{facade.secrets.token_hex(2)}")
            _l_entry = [
                item_name,
                (user_id, None),
                (
                    default_v,
                    default_f,
                    ("yt-dlp", options.get("mode") or "None"),
                    force_name if (force_name and len(fresh) == 1) else None,
                    (bool(options.get("anilist", True)), item["url"]),
                ),
            ]
            (
                _eff_pre,
                _eff_tb,
                _eff_tl,
                _eff_sp,
                _eff_pri,
                _eff_tm,
                _eff_ac,
                _ar_actions,
            ) = facade._apply_enqueue_autorules(
                chat_id=chat_id,
                filename=item_name,
                size_bytes=0,
                explicit_fields=explicit_ar,
                preset_name=options.get("preset_name"),
                target_size_bytes=options.get("target_size_bytes"),
                target_size_label=options.get("target_size_label"),
                spoiler_flag=options.get("spoiler_flag"),
                priority_val=options.get("priority_val", 1),
                tonemap_flag=options.get("tonemap_flag"),
                autocrop_flag=options.get("autocrop_flag"),
            )
            facade._attach_queue_meta(
                _l_qid,
                media_seconds=float(item.get("duration") or 0.0),
                preset=_eff_pre,
                target_size_bytes=_eff_tb,
                target_size_label=_eff_tl,
                spoiler=_eff_sp,
                watermark=options.get("wm_flag"),
                priority=_eff_pri,
                file_unique_id=item.get("canonical_id"),
                tonemap=_eff_tm,
                autocrop=_eff_ac,
                norm=options.get("norm_flag"),
                hardsub=options.get("hardsub_flag"),
                smart_audio=options.get("sa_flag"),
                adaptive_crf=options.get("acrf_flag"),
                auto_sub_mode=options.get("autosub_flag"),
                autorule_actions=_ar_actions,
                source_chat_id=chat_id,
                explicit_fields=explicit_ar,
            )
            meta = facade._bot.queue_meta.setdefault(_l_qid, {})
            meta["yt_height"] = yt_height
            meta["yt_url"] = item["canonical_url"]
            if item_provisional:
                meta["name_provisional"] = True
            if item.get("id"):
                meta["yt_id"] = item["id"]
            if item.get("extractor"):
                meta["yt_extractor"] = item["extractor"]
            if item.get("title"):
                meta["yt_title"] = item["title"]
            if item.get("uploader"):
                meta["yt_uploader"] = item["uploader"]
            if coll_title:
                meta["yt_collection"] = coll_title
            pri_bucket = 2 if _eff_pri >= 2 else 0 if _eff_pri <= 0 else 1
            staged_by_pri[pri_bucket].append((_l_qid, _l_entry))
            added += 1
        _batch_insert_queue_items(queue, staged_by_pri, facade._bot.queue_meta, facade)
        saved = await before.persist(facade.save2db)
    return (added if saved else 0), len(skipped), saved


async def yt_collection_callback(client, query):
    """Handle `ytc_<all|10|no>_<tok>` callbacks for yt-dlp collection confirmation previews."""
    from . import queue as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(
            query, "You're not allowed to do this!", show_alert=True
        )
    parts = str(data or "").split("_", 2)
    if len(parts) != 3 or parts[0] != "ytc":
        return await facade.safe_callback_answer(query, "Invalid action.", show_alert=True)
    action, tok = parts[1], parts[2].strip()
    if action not in ("all", "10", "no"):
        return await facade.safe_callback_answer(query, "Unknown action", show_alert=True)
    existing = facade._YT_COLLECTION_TOKENS.get(tok)
    if existing:
        tok_sender = existing.get("sender_id")
        if not facade.user_is_owner(user_id) and (
            tok_sender is None or int(tok_sender) != int(user_id)
        ):
            return await facade.safe_callback_answer(
                query, "Only the owner or submitter can confirm this collection!", show_alert=True
            )
    entry = facade._YT_COLLECTION_TOKENS.pop(tok, None)
    if (
        not entry
        or (facade.time.time() - float(entry.get("ts", 0.0))) > facade._YT_COLLECTION_TTL
    ):
        await facade.safe_callback_answer(query, "Collection preview expired.", show_alert=True)
        return await facade.edit_message(
            query,
            "<b>⏱ Collection preview expired.</b> Re-send the URL with <code>/l -yt</code>.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    if action == "no":
        await facade.safe_callback_answer(query, "Cancelled.")
        return await facade.edit_message(
            query,
            "<b>Cancelled collection import.</b>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    items = entry["items"][:10] if action == "10" else entry["items"]
    await facade.safe_callback_answer(query, f"Queuing {len(items)} video(s)…")
    added_n, dup_n, saved = await _enqueue_yt_collection_items(
        items,
        chat_id=entry["chat_id"],
        user_id=entry["sender_id"] or user_id,
        base_msg_id=entry["base_msg_id"],
        options=entry["options"],
    )
    if not saved:
        return await facade.edit_message(
            query,
            f"<b>⚠️ {facade.html_escape(QUEUE_SAVE_ERROR)}</b>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    skipped_total = int(entry.get("skipped_dups") or 0) + dup_n
    status_html = (
        f"<b>✅ Enqueued {added_n} video(s)</b> from "
        f"<code>{facade.html_escape(str(entry.get('title') or 'Collection'))}</code>\n"
        f"• Quality: <code>{facade.html_escape(str(entry['options'].get('yt_height') or 'best'))}</code> · "
        f"Skipped duplicates: <code>{skipped_total}</code>\n"
        f"• Videos will download lazily when their queue turn arrives."
    )
    await facade.edit_message(
        query,
        status_html,
        buttons=[],
        force=True,
        min_interval=0.0,
        parse_mode="html",
    )


def _resolve_priority_flag(flag) -> tuple[int, str | None]:
    from . import queue as facade

    raw = getattr(flag, "pri", None) if flag is not None else None
    if raw is None or str(raw).strip() == "":
        return 1, None
    key = str(raw).strip().lower()
    if key not in facade._PRIORITY_MAP:
        return (
            1,
            f"Unknown priority `{raw}`. Use `-pri high`, `-pri normal`, or `-pri low`.",
        )
    return facade._PRIORITY_MAP[key], None


def _get_item_priority(meta_map: dict, qid: Any) -> int:
    meta = meta_map.get(qid)
    if isinstance(meta, dict):
        value = meta.get("priority", 1)
        # Restored legacy rows can contain booleans or non-finite numbers.
        # Treat those as normal priority rather than stopping the scheduler.
        if isinstance(value, bool):
            return 1
        try:
            return int(value)
        except (ValueError, TypeError, OverflowError):
            return 1
    return 1


def _get_in_flight_upload_qids() -> frozenset[Any]:
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        return upload_pipeline.in_flight_qids
    except Exception:
        return frozenset()


def _batch_insert_queue_items(
    queue: dict,
    staged_by_pri: dict[int, list[tuple[Any, list[Any]]]],
    meta_map: dict,
    facade: Any,
) -> None:
    """Insert staged (HIGH=2, NORMAL=1, LOW=0) items into `queue` in one O(N) pass."""
    high_items = staged_by_pri.get(2) or []
    normal_items = staged_by_pri.get(1) or []
    low_items = staged_by_pri.get(0) or []
    if not queue:
        for group in (high_items, normal_items, low_items):
            for qid, entry in group:
                queue[qid] = entry
        return
    if not high_items:
        has_low_tail = False
        if normal_items:
            items_view = list(queue.items())
            active_id = getattr(facade.einfo, "queue_id", None)
            protected_ids = set(facade._get_in_flight_upload_qids())
            if active_id is not None:
                protected_ids.add(active_id)
            start_pending = 1
            if protected_ids:
                for idx, (k, _) in enumerate(items_view):
                    if k in protected_ids:
                        start_pending = max(start_pending, idx + 1)
            has_low_tail = any(
                facade._get_item_priority(meta_map, k) < 1 for k, _ in items_view[start_pending:]
            )
        if not has_low_tail:
            for qid, entry in normal_items:
                queue[qid] = entry
            for qid, entry in low_items:
                queue[qid] = entry
            return

    items = list(queue.items())
    active_id = getattr(facade.einfo, "queue_id", None)
    protected_ids = set(facade._get_in_flight_upload_qids())
    if active_id is not None:
        protected_ids.add(active_id)
    start_pending = 1
    if protected_ids:
        for idx, (k, _) in enumerate(items):
            if k in protected_ids:
                start_pending = max(start_pending, idx + 1)

    prefix = items[:start_pending]
    tail = items[start_pending:]
    ex_high: list[tuple[Any, Any]] = []
    ex_norm: list[tuple[Any, Any]] = []
    ex_low: list[tuple[Any, Any]] = []
    for k, v in tail:
        p = facade._get_item_priority(meta_map, k)
        if p >= 2:
            ex_high.append((k, v))
        elif p <= 0:
            ex_low.append((k, v))
        else:
            ex_norm.append((k, v))

    rebuilt = [*prefix, *ex_high, *high_items, *ex_norm, *normal_items, *ex_low, *low_items]
    queue.clear()
    queue.update(rebuilt)


def insert_restore_rows(queue, rows, meta_map):
    """Batch sequential insertion while preserving manually ordered existing rows."""
    from bisect import bisect_right

    from . import queue as facade

    protected = set(facade._get_in_flight_upload_qids())
    protected.add(getattr(facade.einfo, "queue_id", None))

    def insert_run(run):
        if not run:
            return
        existing = list(queue.items())
        prefix_end = 1 + max((i for i, (qid, _) in enumerate(existing) if qid in protected), default=0)
        # Store where each new prefix minimum appears. This locates the first
        # existing row below a new row's priority without sorting the old rows.
        minima, offsets = [], []
        for i in range(prefix_end, len(existing)):
            rank = -facade._get_item_priority(meta_map, existing[i][0])
            if not minima or rank > minima[-1]:
                minima.append(rank)
                offsets.append(i)
        at = {}
        for qid, entry in run:
            priority = facade._get_item_priority(meta_map, qid)
            slot = bisect_right(minima, -priority) if priority > 0 else len(offsets)
            offset = offsets[slot] if slot < len(offsets) else len(existing)
            at.setdefault(offset, []).append((max(0, priority), qid, entry))
        queue.clear()
        for i in range(len(existing) + 1):
            for _, qid, entry in sorted(at.get(i, ()), key=lambda row: -row[0]):
                queue[qid] = entry
            if i < len(existing):
                qid, entry = existing[i]
                queue[qid] = entry

    run = []
    for qid, entry in rows:
        if qid in protected or (not queue and not run):
            insert_run(run)
            run.clear()
            facade._insert_queue_item_with_priority(
                queue, qid, entry, facade._get_item_priority(meta_map, qid), meta_map
            )
        else:
            run.append((qid, entry))
    insert_run(run)


def _insert_queue_item_with_priority(
    queue: dict,
    qid: Any,
    entry: list,
    priority: int,
    meta_map: dict,
) -> int:
    """Insert `(qid, entry)` into `queue` respecting priority lanes (HIGH=2 > NORMAL=1 > LOW=0)
    without ever displacing index 0 / active Stage 2 or Stage 3 upload jobs."""
    from . import queue as facade

    if not queue:
        queue[qid] = entry
        return 0
    if priority <= 0:
        queue[qid] = entry
        return len(queue) - 1

    items = list(queue.items())
    active_id = getattr(facade.einfo, "queue_id", None)
    protected_ids = set(facade._get_in_flight_upload_qids())
    if active_id is not None:
        protected_ids.add(active_id)
    # Find protected prefix end (at least index 0, plus any active Stage 2 / Stage 3 job)
    start_pending = 1
    if protected_ids:
        for idx, (k, _) in enumerate(items):
            if k in protected_ids:
                start_pending = max(start_pending, idx + 1)

    # Fast path for NORMAL priority when no LOW items exist in pending tail
    if priority == 1:
        has_low = any(
            facade._get_item_priority(meta_map, k) < 1 for k, _ in items[start_pending:]
        )
        if not has_low:
            queue[qid] = entry
            return len(queue) - 1

    # Find insertion slot after all pending items with priority >= new item's priority
    insert_at = start_pending
    for idx in range(start_pending, len(items)):
        k = items[idx][0]
        if facade._get_item_priority(meta_map, k) >= priority:
            insert_at = idx + 1
        else:
            break

    items.insert(insert_at, (qid, entry))
    queue.clear()
    queue.update(items)
    return insert_at


def _resolve_preset_flag_name(flag) -> tuple[str | None, str | None]:
    raw = getattr(flag, "pre", None) if flag is not None else None
    if not raw:
        return None, None
    from bot.utils.preset_utils import get_preset

    entry = get_preset(raw)
    if not entry:
        return None, f"Unknown preset `{raw}`. Use `/preset` to view saved presets."
    return entry["name"], None


def _resolve_target_size_flag(flag) -> tuple[int | None, str | None, str | None]:
    raw = getattr(flag, "target", None) if flag is not None else None
    if not raw:
        return None, None, None
    from bot.utils.target_size import parse_target_size_spec

    try:
        t_bytes, t_label = parse_target_size_spec(raw)
        return t_bytes, t_label, None
    except ValueError as exc:
        return None, None, f"`{exc}`"


def _resolve_tonemap_flag(flag) -> tuple[str | None, str | None]:
    raw = getattr(flag, "tonemap", None) if flag is not None else None
    if raw is None or str(raw).strip() == "":
        return None, None
    from bot.utils.video_filters import VALID_HDR_MODES

    val = str(raw).strip().lower()
    if val not in VALID_HDR_MODES:
        return (
            None,
            f"Unknown tonemap mode `{raw}`. Use `-tonemap auto|hable|mobius|preserve|off`.",
        )
    return val, None


def _extract_preencode_intel_flags(
    raw_args: str | None,
) -> tuple[str, str | None, str | None, str | None]:
    """Extract per-job `-sa [off|copy|surround]` and `-acrf [on|nudge|skip|off]` flags cleanly.

    Returns `(remaining_args_str, sa_flag_or_None, acrf_flag_or_None, err_msg_or_None)`.
    """
    import shlex as _shlex

    from . import queue as facade

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    sa_val: str | None = None
    acrf_val: str | None = None
    kept: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if low == "-sa" or low.startswith("-sa="):
            from bot.utils.audio_utils import parse_smart_audio_flag

            if "=" in tok:
                val_str = tok.split("=", 1)[1].strip()
                try:
                    sa_val = parse_smart_audio_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                if sa_val is None:
                    return raw, None, None, "`-sa requires off, copy, or surround.`"
                i += 1
                continue
            if (
                nxt is not None
                and not facade.is_url(nxt)
                and not facade.is_magnet(nxt)
                and not nxt.startswith("-")
            ):
                try:
                    sa_val = parse_smart_audio_flag(nxt)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                i += 2
                continue
            return raw, None, None, "`-sa requires off, copy, or surround.`"

        if low == "-acrf" or low.startswith("-acrf="):
            from bot.utils.target_size import parse_adaptive_crf_flag

            if "=" in tok:
                val_str = tok.split("=", 1)[1].strip()
                try:
                    acrf_val = parse_adaptive_crf_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                if acrf_val is None:
                    return raw, None, None, "`-acrf requires on, nudge, skip, or off.`"
                i += 1
                continue
            if nxt is not None and nxt.strip().lower() in facade._ACRF_INLINE_VALUES:
                try:
                    acrf_val = parse_adaptive_crf_flag(nxt)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                i += 2
                continue
            acrf_val = "nudge"
            i += 1
            continue

        kept.append(tok)
        i += 1

    def _quote_for_line_split(tok: str) -> str:
        if not tok:
            return '""'
        if any(ch.isspace() for ch in tok):
            return f'"{tok}"'
        return tok

    remaining = " ".join(_quote_for_line_split(t) for t in kept)
    return remaining, sa_val, acrf_val, None


def _extract_studio_job_flags(
    raw_args: str | None,
) -> tuple[str, Any, str | None, str | None]:
    """Extract optional-value `-norm [mode]` and `-hardsub [idx|lang]` flags cleanly before `get_args()`.

    Returns `(remaining_args_str, norm_value_or_None, hardsub_selector_or_None, err_msg_or_None)`.
    """
    import shlex as _shlex

    from . import queue as facade

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    norm_val: Any = None
    hardsub_val: str | None = None
    kept: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if low == "-norm" or low.startswith("-norm="):
            from bot.utils.audio_utils import parse_norm_flag

            if "=" in tok:
                val_str = tok.split("=", 1)[1].strip()
                try:
                    parsed = parse_norm_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                norm_val = val_str.lower() if parsed else None
                i += 1
                continue
            if nxt is not None and (
                nxt.strip().lower() in facade._NORM_INLINE_VALUES
                or (
                    nxt.strip().startswith("-")
                    and nxt.strip()[1:].rstrip("lufsdbf").replace(".", "", 1).isdigit()
                )
            ):
                val_str = nxt.strip().lower()
                try:
                    parsed = parse_norm_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                norm_val = val_str if parsed else None
                i += 2
                continue
            norm_val = True
            i += 1
            continue

        if low == "-hardsub" or low.startswith("-hardsub="):
            if "=" in tok:
                sel = tok.split("=", 1)[1].strip()
                hardsub_val = sel if sel else "auto"
                i += 1
                continue
            if (
                nxt is not None
                and not nxt.startswith("-")
                and not facade.is_url(nxt)
                and not facade.is_magnet(nxt)
            ):
                hardsub_val = nxt.strip()
                i += 2
                continue
            hardsub_val = "auto"
            i += 1
            continue

        kept.append(tok)
        i += 1

    def _quote_for_line_split(tok: str) -> str:
        if not tok:
            return '""'
        if any(ch.isspace() for ch in tok):
            return f'"{tok}"'
        return tok

    remaining = " ".join(_quote_for_line_split(t) for t in kept)
    return remaining, norm_val, hardsub_val, None


def _extract_autosub_flag(raw_args: str | None) -> tuple[str, str | None, str | None]:
    """Extract `--autosub` / `--autosub-hard` (or `--autosub=soft|hard|off`) flags cleanly."""
    import shlex as _shlex

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None
    if "autosub" not in raw.lower():
        return raw, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    mode: str | None = None
    kept: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in ("--autosub-hard", "-autosub-hard"):
            mode = "hard"
        elif low in ("--autosub", "-autosub"):
            mode = "soft"
        elif low.startswith(("--autosub=", "-autosub=")):
            val = tok.split("=", 1)[1].strip().lower()
            if val in ("soft", "hard", "off"):
                mode = val
            else:
                return raw, None, "`Invalid --autosub value (use soft, hard, or off)`"
        else:
            kept.append(tok)

    def _quote_tok(t: str) -> str:
        if not t:
            return '""'
        if any(ch.isspace() for ch in t):
            return f'"{t}"'
        return t

    return " ".join(_quote_tok(t) for t in kept), mode, None


def _extract_explicit_autorule_fields(
    flag: Any,
    *,
    norm: Any = None,
    hardsub: Any = None,
) -> set[str]:
    """Return the set of autorule action fields explicitly specified via CLI flags."""
    explicit: set[str] = set()
    if flag is not None:
        if getattr(flag, "pre", None):
            explicit.add("preset")
        if getattr(flag, "target", None):
            explicit.add("target")
        if getattr(flag, "spoiler", False):
            explicit.add("spoiler")
        raw_pri = getattr(flag, "pri", None)
        if raw_pri is not None and str(raw_pri).strip() != "":
            explicit.add("pri")
        if getattr(flag, "autocrop", False):
            explicit.add("autocrop")
        raw_tm = getattr(flag, "tonemap", None)
        if raw_tm is not None and str(raw_tm).strip() != "":
            explicit.add("tonemap")
        if getattr(flag, "wm", False):
            explicit.add("wm")
    if norm is not None:
        explicit.add("norm")
    if hardsub is not None:
        explicit.add("hardsub")
    return explicit


def _apply_enqueue_autorules(
    *,
    chat_id: Any,
    filename: str,
    size_bytes: int = 0,
    forward_from_chat_id: int | None = None,
    explicit_fields: set[str] | None = None,
    preset_name: str | None = None,
    target_size_bytes: int | None = None,
    target_size_label: str | None = None,
    spoiler_flag: bool | None = None,
    priority_val: int = 1,
    tonemap_flag: str | None = None,
    autocrop_flag: bool | None = None,
) -> tuple[
    str | None,
    int | None,
    str | None,
    bool | None,
    int,
    str | None,
    bool | None,
    dict[str, Any],
]:
    """Evaluate enqueue-time autorules (`chat`/`re`/`size`) without overriding explicit CLI flags."""
    try:
        from bot.utils.autorule_utils import PRIORITY_CANON_TO_INT, evaluate_autorules
        from bot.utils.target_size import parse_target_size_spec

        explicit_set = set(explicit_fields or ())
        ctx = {
            "chat_id": chat_id,
            "forward_from_chat_id": forward_from_chat_id,
            "filename": str(filename or ""),
            "size_bytes": int(size_bytes or 0),
        }
        ev = evaluate_autorules(ctx, stage="enqueue", explicit_fields=explicit_set)
        actions = ev.get("actions") or {}
        if not actions:
            return (
                preset_name,
                target_size_bytes,
                target_size_label,
                spoiler_flag,
                priority_val,
                tonemap_flag,
                autocrop_flag,
                {},
            )

        if "preset" in actions and "preset" not in explicit_set:
            preset_name = str(actions["preset"])
        if "target" in actions and "target" not in explicit_set:
            try:
                t_b, t_lbl = parse_target_size_spec(actions["target"])
                target_size_bytes, target_size_label = int(t_b), str(t_lbl)
            except ValueError:
                pass
        if "spoiler" in actions and "spoiler" not in explicit_set:
            spoiler_flag = bool(actions["spoiler"])
        if "pri" in actions and "pri" not in explicit_set:
            priority_val = PRIORITY_CANON_TO_INT.get(str(actions["pri"]).lower(), 1)
        if "tonemap" in actions and "tonemap" not in explicit_set:
            tonemap_flag = str(actions["tonemap"]).lower()
        if "autocrop" in actions and "autocrop" not in explicit_set:
            autocrop_flag = bool(actions["autocrop"])

        return (
            preset_name,
            target_size_bytes,
            target_size_label,
            spoiler_flag,
            priority_val,
            tonemap_flag,
            autocrop_flag,
            actions,
        )
    except Exception:
        return (
            preset_name,
            target_size_bytes,
            target_size_label,
            spoiler_flag,
            priority_val,
            tonemap_flag,
            autocrop_flag,
            {},
        )


def _attach_queue_meta(
    qid,
    *,
    size_bytes: int = 0,
    media_seconds: float = 0.0,
    preset: str | None = None,
    target_size_bytes: int | None = None,
    target_size_label: str | None = None,
    spoiler: bool | None = None,
    watermark: bool | None = None,
    priority: int | None = None,
    file_unique_id: str | None = None,
    height: int = 0,
    tonemap: str | None = None,
    autocrop: bool | None = None,
    norm: Any = None,
    hardsub: str | None = None,
    smart_audio: str | None = None,
    adaptive_crf: str | None = None,
    fchannel: int | None = None,
    skip: str | None = None,
    autorule_actions: dict[str, Any] | None = None,
    source_chat_id: int | None = None,
    forward_from_chat_id: int | None = None,
    explicit_fields: set[str] | list[str] | tuple[str, ...] | None = None,
    force_dup: bool | None = None,
    auto_sub_mode: str | None = None,
) -> None:
    from . import queue as facade

    if qid is None:
        return
    try:
        meta = dict(facade._bot.queue_meta.get(qid) or {})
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
        if priority is not None and int(priority) != 1:
            meta["priority"] = int(priority)
        elif priority == 1 and "priority" in meta:
            meta.pop("priority", None)
        if file_unique_id:
            meta["file_unique_id"] = str(file_unique_id)
        if height and int(height) > 0:
            meta["height"] = int(height)
        if tonemap:
            meta["tonemap"] = str(tonemap)
        if autocrop is not None:
            meta["autocrop"] = bool(autocrop)
        if norm:
            meta["norm"] = norm if isinstance(norm, (bool, str)) else True
        if hardsub:
            meta["hardsub"] = str(hardsub).strip()
        if auto_sub_mode in ("off", "soft", "hard"):
            meta["auto_sub_mode"] = auto_sub_mode
        if smart_audio is not None:
            meta["smart_audio"] = str(smart_audio).strip().lower()
        if adaptive_crf is not None:
            meta["adaptive_crf"] = str(adaptive_crf).strip().lower()
        if fchannel is not None and not isinstance(fchannel, bool):
            meta["fchannel"] = int(fchannel)
        if skip is not None:
            meta["skip"] = str(skip).strip().lower()
        if isinstance(autorule_actions, dict) and autorule_actions:
            exp_set = {str(x).strip().lower() for x in (explicit_fields or ()) if x}
            if "norm" in autorule_actions and "norm" not in exp_set:
                meta["norm"] = autorule_actions["norm"]
            if "hardsub" in autorule_actions and "hardsub" not in exp_set:
                meta["hardsub"] = autorule_actions["hardsub"]
            if "wm" in autorule_actions and "wm" not in exp_set:
                meta["watermark"] = bool(autorule_actions["wm"])
            if "fchannel" in autorule_actions and "fchannel" not in exp_set:
                meta["fchannel"] = int(autorule_actions["fchannel"])
            if "skip" in autorule_actions and "skip" not in exp_set:
                meta["skip"] = str(autorule_actions["skip"]).strip().lower()
        if (
            source_chat_id is not None
            and isinstance(source_chat_id, int)
            and not isinstance(source_chat_id, bool)
        ):
            meta["source_chat_id"] = int(source_chat_id)
        if (
            forward_from_chat_id is not None
            and isinstance(forward_from_chat_id, int)
            and not isinstance(forward_from_chat_id, bool)
        ):
            meta["forward_from_chat_id"] = int(forward_from_chat_id)
        if explicit_fields:
            meta["explicit_fields"] = sorted(
                {str(x).strip().lower() for x in explicit_fields if x}
            )
        if force_dup:
            meta["force_dup"] = True
        if meta:
            facade._bot.queue_meta[qid] = meta
    except Exception:
        pass


async def _pencode_worker(loop, q: asyncio.Queue):
    from . import queue as facade

    try:
        while True:
            msg = await q.get()
            try:
                await facade.pencode(msg)
            except Exception as exc:
                await facade.logger(exc)
            finally:
                q.task_done()
    except facade.asyncio.CancelledError:
        pass
    finally:
        if facade._pencode_workers.get(loop) is facade.asyncio.current_task():
            facade._pencode_workers.pop(loop, None)


def enqueue_pencode_message(message) -> None:
    """Enqueue an incoming Pyro media message for ordered background queuing without blocking HandlerTasks."""
    from . import queue as facade

    loop = facade.asyncio.get_running_loop()
    q = facade._pencode_queues.get(loop)
    if q is None:
        q = facade.asyncio.Queue()
        facade._pencode_queues[loop] = q
    q.put_nowait(message)
    worker = facade._pencode_workers.get(loop)
    if worker is None or worker.done():
        facade._pencode_workers[loop] = facade.track_background_task(
            facade._pencode_worker(loop, q),
            name="pencode_fifo_worker",
        )


def _available_link_qid(queue, chat_id, source_id, command_id):
    """Allocate under queue_lock, preserving the source ID when still available."""
    import secrets
    from bot.config import _bot
    from bot.utils.queue_utils import get_protected_qids

    active = get_protected_qids(queue)
    qid = (chat_id, source_id)
    while qid in queue or qid in active or qid in _bot.batch_queue:
        if qid[1] == source_id and source_id != command_id:
            qid = (chat_id, f"{source_id}_{command_id}")
        else:
            qid = (chat_id, f"{source_id}_{secrets.token_hex(6)}")
    return qid


async def enleech(event, args: str, client, direct=False, *, force_dup: bool = False):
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
    from . import queue as facade

    chat_id = event.chat_id
    user_id = event.sender_id
    if not (facade.user_is_allowed(user_id) or direct):
        return

    async def _fail_reply(msg):
        res = await event.reply(msg)
        return False if direct else res

    _arg_tokens = str(args or "").split()
    yt_requested = "-yt" in _arg_tokens
    has_collection_flags = any(
        tok.lower().split("=", 1)[0] in ("--limit", "-limit", "--start", "-start", "--end", "-end", "--order", "-order")
        for tok in _arg_tokens
    )
    yt_height = None
    yt_limit = yt_start = yt_end = None
    yt_order = "as-listed"
    yt_skip_preview = False
    if not facade._bot.sas and not yt_requested:
        from bot.utils import media_registry

        looks_yt = any(
            tok.lower().startswith(("http://", "https://"))
            and (media_registry.is_known_extractor_url(tok) or media_registry.is_manifest_url(tok))
            for tok in _arg_tokens
        )
        if not looks_yt:
            return await _fail_reply(
                "⚠️ **Direct link and torrent processing is currently disabled on this backend.**\n"
                "Please upload or forward media files directly."
            )
    anilist = True
    cust_fil = cust_v = ""
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    tonemap_flag = None
    autocrop_flag = None
    norm_flag = None
    hardsub_flag = None
    autosub_flag = None
    sa_flag = None
    acrf_flag = None
    spoiler_flag = None
    wm_flag = None
    priority_val = 1
    explicit_ar_fields: set[str] = set()
    mode = "None"
    o_args = None
    queue = facade.get_queue()
    or_event = event
    topic_id = None
    invalid_msg = "`Invalid torrent/direct link`"
    no_uri_msg = (
        "`uhm you need to reply to or send command alongside a uri/direct link`"
    )
    no_dl_spt_msg = "`File to download is…\neither not a video\nor is a batch torrent which is currently not supported.`"
    explicit_q = None
    if args:
        o_args = args
        args, norm_flag, hardsub_flag, studio_err = facade._extract_studio_job_flags(
            args
        )
        if studio_err:
            return await _fail_reply(studio_err)
        args, autosub_flag, autosub_err = _extract_autosub_flag(args)
        if autosub_err:
            return await _fail_reply(autosub_err)
        args, sa_flag, acrf_flag, intel_err = facade._extract_preencode_intel_flags(
            args
        )
        if intel_err:
            return await _fail_reply(intel_err)
        if yt_requested or has_collection_flags:
            args, yt_limit, yt_start, yt_end, yt_order, yt_skip_preview, yt_flag_err = (
                _extract_yt_collection_flags(args)
            )
            if yt_flag_err:
                return await _fail_reply(yt_flag_err)
        flag, args = facade.get_args(
            ["-yt", "store_true"],
            "-q",
            "-f",
            "-rm",
            "-n",
            "-tc",
            "-tf",
            "-v",
            "-pre",
            "-target",
            "-pri",
            "-tonemap",
            ["-da", "store_false"],
            ["-autocrop", "store_true"],
            ["-spoiler", "store_true"],
            ["-wm", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        explicit_q = getattr(flag, "q", None)
        if yt_requested:
            yt_height = explicit_q or getattr(
                facade._bot, "ytdlp_default_quality", "best"
            )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += "".join(f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc])
        else:
            cust_fil = facade.str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        if flag.n:
            from bot.utils import media_naming

            force_name = media_naming.sanitize_explicit_rename(flag.n, default_ext="") or flag.n
        else:
            force_name = None
        preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
        if pre_err:
            return await _fail_reply(pre_err)
        target_size_bytes, target_size_label, t_err = facade._resolve_target_size_flag(
            flag
        )
        if t_err:
            return await _fail_reply(t_err)
        priority_val, pri_err = facade._resolve_priority_flag(flag)
        if pri_err:
            return await _fail_reply(pri_err)
        tonemap_flag, tm_err = facade._resolve_tonemap_flag(flag)
        if tm_err:
            return await _fail_reply(tm_err)
        if getattr(flag, "autocrop", False):
            autocrop_flag = True
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        explicit_ar_fields = facade._extract_explicit_autorule_fields(
            flag, norm=norm_flag, hardsub=hardsub_flag
        )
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
                return await facade.addqueue(event, o_args, client)
            if args and yt_requested:
                return await event.reply("Reply with /l -yt [-q best|1080|720] [--limit N] to one media/playlist/profile URL.")
            if args:
                if not args.isdigit():
                    return await event.reply(
                        f"**Yeah No.**\n`Error: expected a number but received '{args}'.`"
                    )
                args = int(args)
                msg = None
                for _none, _id in zip(
                    range(args), facade.itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            "Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await facade.release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    if not (facade.is_url(uri) or facade.is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    file = await facade.get_leech_name(uri)
                    if file.error:
                        await event2.reply(f"`{file.error}`")
                        await facade.asyncio.sleep(10)
                        continue
                    if not facade.is_video_file(file.name):
                        await event2.reply(no_dl_spt_msg)
                        await facade.asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with (
                        report_cancelled_queue_save(lambda: event2.reply(QUEUE_SAVE_ERROR)),
                        facade.queue_lock,
                    ):
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                        if not already_in_queue:
                            if pause_token is None:
                                pause_token = facade.acquire_pause_lease(
                                    facade.dl_pause
                                )
                            _l_qid = _available_link_qid(queue, chat_id, event2.id, or_event.id)
                            _l_entry = [
                                file.name,
                                (user_id, None),
                                (
                                    cust_v or facade.get_v(),
                                    cust_fil or await file_io(facade.get_f),
                                    ("aria2", mode),
                                    force_name,
                                    (anilist, uri),
                                ),
                            ]
                            _l_sz = int(getattr(file, "size", 0) or 0)
                            (
                                _eff_pre,
                                _eff_tb,
                                _eff_tl,
                                _eff_sp,
                                _eff_pri,
                                _eff_tm,
                                _eff_ac,
                                _ar_actions,
                            ) = facade._apply_enqueue_autorules(
                                chat_id=chat_id,
                                filename=file.name,
                                size_bytes=_l_sz,
                                explicit_fields=explicit_ar_fields,
                                preset_name=preset_name,
                                target_size_bytes=target_size_bytes,
                                target_size_label=target_size_label,
                                spoiler_flag=spoiler_flag,
                                priority_val=priority_val,
                                tonemap_flag=tonemap_flag,
                                autocrop_flag=autocrop_flag,
                            )
                            before = QueueSnapshot()
                            facade._attach_queue_meta(
                                _l_qid,
                                size_bytes=_l_sz,
                                preset=_eff_pre,
                                target_size_bytes=_eff_tb,
                                target_size_label=_eff_tl,
                                spoiler=_eff_sp,
                                watermark=wm_flag,
                                priority=_eff_pri,
                                tonemap=_eff_tm,
                                autocrop=_eff_ac,
                                norm=norm_flag,
                                hardsub=hardsub_flag,
                                smart_audio=sa_flag,
                                adaptive_crf=acrf_flag,
                                auto_sub_mode=autosub_flag,
                                autorule_actions=_ar_actions,
                                source_chat_id=chat_id,
                                explicit_fields=explicit_ar_fields,
                            )
                            l_pos = facade._insert_queue_item_with_priority(
                                queue,
                                _l_qid,
                                _l_entry,
                                _eff_pri,
                                facade._bot.queue_meta,
                            )
                            saved = await before.persist(facade.save2db)
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await facade.asyncio.sleep(5)
                        continue
                    if not saved:
                        return await event2.reply(QUEUE_SAVE_ERROR)

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{l_pos}`\n`Please Wait , Encode will start soon`",
                    )
                    await facade.asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    facade.track_background_task(
                        facade.listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await facade.release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await _fail_reply(no_uri_msg)
        if not (facade.is_url(uri) or facade.is_magnet(uri)):
            return await _fail_reply(invalid_msg)
        if not yt_requested and not facade.is_magnet(uri) and facade.is_url(uri):
            from bot.web.intake import detect_url_intake_mode
            from bot.web.ops import APIError as _IntakeAPIError

            try:
                _detected = await detect_url_intake_mode(uri)
            except _IntakeAPIError as _ssrf_err:
                return await _fail_reply(str(_ssrf_err))
            if _detected.get("yt") or has_collection_flags:
                yt_requested = True
                yt_height = explicit_q or getattr(
                    facade._bot, "ytdlp_default_quality", "best"
                )
        if yt_requested:
            from types import SimpleNamespace
            from bot.utils.ytdlp_utils import (
                dedup_url_key,
                extract_collection,
                looks_like_collection_url,
                normalize_media_url,
                partition_duplicates,
                validate,
            )
            from bot.web.ops import APIError
            try:
                uri, yt_height = await validate(uri, yt_height)
            except (ValueError, APIError) as error:
                return await _fail_reply(str(error))
            want_collection = bool(
                yt_limit is not None
                or yt_start is not None
                or yt_end is not None
                or yt_order != "as-listed"
                or looks_like_collection_url(uri)
            )
            if want_collection:
                try:
                    extracted = await extract_collection(
                        uri,
                        max_items=yt_limit,
                        start=yt_start,
                        end=yt_end,
                        order=yt_order,
                    )
                except (ValueError, RuntimeError, APIError) as error:
                    return await _fail_reply(str(error))
                from bot.utils.history_utils import history_records_for_dedup
                from bot.utils.ytdlp_utils import configured_url_dedup_scope

                hist = getattr(facade._bot, "encode_history", None)
                seen_ids = hist.get("seen_unique_ids") if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict) else {}
                hist_records = history_records_for_dedup()
                async with facade.queue_lock:
                    fresh, skipped = partition_duplicates(
                        extracted["items"],
                        queue,
                        facade._bot.queue_meta,
                        seen_ids,
                        hist_records,
                        scope=configured_url_dedup_scope(),
                    )
                if not fresh:
                    return await facade.reply_message(
                        event,
                        f"<b>No new videos to enqueue.</b>\n"
                        f"Detected: <code>{extracted['total_discovered']}</code> · "
                        f"Skipped duplicates: <code>{len(skipped)}</code>",
                        parse_mode="html",
                    )
                options = {
                    "yt_height": yt_height,
                    "collection_title": extracted.get("title") if extracted["kind"] != "single" else "",
                    "cust_v": cust_v,
                    "cust_fil": cust_fil,
                    "mode": mode,
                    "force_name": force_name if len(fresh) == 1 else None,
                    "anilist": anilist,
                    "preset_name": preset_name,
                    "target_size_bytes": target_size_bytes,
                    "target_size_label": target_size_label,
                    "spoiler_flag": spoiler_flag,
                    "wm_flag": wm_flag,
                    "priority_val": priority_val,
                    "tonemap_flag": tonemap_flag,
                    "autocrop_flag": autocrop_flag,
                    "norm_flag": norm_flag,
                    "hardsub_flag": hardsub_flag,
                    "autosub_flag": autosub_flag,
                    "sa_flag": sa_flag,
                    "acrf_flag": acrf_flag,
                    "explicit_ar_fields": list(explicit_ar_fields),
                }
                from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT

                trunc_hint = (
                    f" (limit reached — use --limit {MAX_PLAYLIST_ITEMS_LIMIT} or --limit all)"
                    if extracted.get("truncated")
                    else ""
                )
                if len(fresh) == 1 or yt_skip_preview or direct:
                    added_n, dup_n, saved = await _enqueue_yt_collection_items(
                        fresh,
                        chat_id=chat_id,
                        user_id=user_id,
                        base_msg_id=event.id,
                        options=options,
                    )
                    if not saved:
                        return await _fail_reply(QUEUE_SAVE_ERROR)
                    total_skip = len(skipped) + dup_n
                    return await facade.reply_message(
                        event,
                        f"<b>✅ Enqueued {added_n} video(s)</b> from "
                        f"<code>{facade.html_escape(extracted.get('title') or extracted['kind'])}</code>\n"
                        f"• Discovered: <code>{extracted['total_discovered']}</code>{trunc_hint}\n"
                        f"• Quality: <code>{facade.html_escape(str(yt_height))}</code> · "
                        f"Skipped duplicates: <code>{total_skip}</code>",
                        parse_mode="html",
                    )
                tok = _register_yt_collection_token(
                    chat_id=chat_id,
                    sender_id=user_id,
                    base_msg_id=event.id,
                    items=fresh,
                    options=options,
                    title=extracted.get("title") or extracted["kind"],
                    kind=extracted["kind"],
                    total_discovered=extracted["total_discovered"],
                    skipped_dups=len(skipped),
                )
                sample_lines = "\n".join(
                    f"  {i + 1}. <code>{facade.html_escape(str(it.get('title') or 'Untitled')[:60])}</code>"
                    for i, it in enumerate(fresh[:3])
                )
                btns = [
                    [
                        facade.ui_button(
                            f"Enqueue All ({len(fresh)})",
                            data=f"ytc_all_{tok}",
                            style="primary",
                        )
                    ]
                ]
                if len(fresh) > 10:
                    btns[0].append(
                        facade.ui_button("First 10", data=f"ytc_10_{tok}")
                    )
                btns.append(
                    [facade.ui_button("Cancel", data=f"ytc_no_{tok}", style="danger")]
                )
                safe_title = facade.html_escape(str(extracted.get("title") or "Collection")[:160])
                preview_html = (
                    f"<b>📥 {facade.html_escape(extracted['kind'].title())} Detected</b>\n"
                    f"<b>{safe_title}</b>\n"
                    f"• Discovered: <code>{extracted['total_discovered']}</code>{trunc_hint}\n"
                    f"• Skipped duplicates: <code>{len(skipped)}</code>\n"
                    f"• Ready to queue (lazy): <code>{len(fresh)}</code> · "
                    f"Quality: <code>{facade.html_escape(str(yt_height))}</code>\n"
                    f"{sample_lines}"
                )[:3900]
                return await facade.reply_message(
                    event,
                    preview_html,
                    buttons=btns,
                    parse_mode="html",
                )
            from bot.utils import media_naming

            rss_title = getattr(event, "_rss_entry_title", None)
            prov_name, name_is_provisional = media_naming.derive_provisional_filename(
                uri,
                known_title=str(rss_title).strip() if rss_title else None,
                ext=".mkv",
                prefer_direct_leaf=False,
            )
            file = SimpleNamespace(name=prov_name, error=None)
        else:
            file = await facade.get_leech_name(uri)
            name_is_provisional = False
            rss_title = getattr(event, "_rss_entry_title", None)
            if not getattr(file, "error", None) and rss_title:
                from bot.utils import media_naming

                if media_naming.is_provisional_name(getattr(file, "name", "")):
                    upgraded, prov_flag = media_naming.derive_provisional_filename(
                        uri,
                        known_title=str(rss_title).strip(),
                        ext=".mkv",
                        prefer_direct_leaf=False,
                    )
                    file.name = upgraded
                    name_is_provisional = prov_flag
            elif not getattr(file, "error", None):
                from bot.utils import media_naming

                name_is_provisional = media_naming.is_provisional_name(getattr(file, "name", ""))
        if file.error:
            return await _fail_reply(f"`{file.error}`")
        if not facade.is_video_file(file.name):
            return await _fail_reply(no_dl_spt_msg)
        from bot.utils.history_utils import history_records_for_dedup
        from bot.utils.ytdlp_utils import (
            collect_existing_dedup_keys,
            configured_url_dedup_scope,
            dedup_url_key,
            entry_dedup_keys,
            normalize_media_url,
        )

        already_in_queue = False
        already_duplicate_url = False
        is_http_url = isinstance(uri, str) and uri.lower().startswith(("http://", "https://"))
        yt_norm_url = normalize_media_url(uri) if yt_requested else ""
        url_uid = dedup_url_key(uri) if is_http_url else ""
        seen_ids: dict[str, object] = {}
        hist_records = ()
        if not force_dup and url_uid:
            hist = getattr(facade._bot, "encode_history", None)
            seen_ids = (
                hist.get("seen_unique_ids")
                if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict)
                else {}
            )
            hist_records = history_records_for_dedup()
        async with (
            report_cancelled_queue_save(lambda: event.reply(QUEUE_SAVE_ERROR)),
            facade.queue_lock,
        ):
            if not force_dup and url_uid:
                existing_keys = collect_existing_dedup_keys(
                    queue=queue,
                    queue_meta=facade._bot.queue_meta,
                    history_seen=seen_ids,
                    history_records=hist_records,
                    scope=configured_url_dedup_scope(),
                )
                cand_keys = entry_dedup_keys(
                    {"url": uri, "webpage_url": uri, "file_unique_id": url_uid}
                )
                if cand_keys & existing_keys:
                    already_duplicate_url = True
            existing_names = {
                str(item[0]) for item in queue.values() if isinstance(item, (list, tuple)) and item
            }
            if not already_duplicate_url and not yt_requested and file.name in existing_names:
                already_in_queue = True
            elif not already_duplicate_url and yt_requested and file.name in existing_names:
                from bot.utils import media_naming

                stem_p, ext_p = facade.os.path.splitext(file.name)
                file.name = media_naming.disambiguate_filename(stem_p, ext_p or ".mkv", existing_names)
            if not already_in_queue and not already_duplicate_url:
                _l_qid = _available_link_qid(queue, chat_id, event.id, or_event.id)
                _l_entry = [
                    file.name,
                    (user_id, None),
                    (
                        cust_v or facade.get_v(),
                        cust_fil or await file_io(facade.get_f),
                        ("yt-dlp" if yt_requested else "aria2", mode),
                        force_name,
                        (anilist, uri),
                    ),
                ]
                _l_sz = int(getattr(file, "size", 0) or 0)
                (
                    _eff_pre,
                    _eff_tb,
                    _eff_tl,
                    _eff_sp,
                    _eff_pri,
                    _eff_tm,
                    _eff_ac,
                    _ar_actions,
                ) = facade._apply_enqueue_autorules(
                    chat_id=chat_id,
                    filename=file.name,
                    size_bytes=_l_sz,
                    explicit_fields=explicit_ar_fields,
                    preset_name=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler_flag=spoiler_flag,
                    priority_val=priority_val,
                    tonemap_flag=tonemap_flag,
                    autocrop_flag=autocrop_flag,
                )
                before = QueueSnapshot()
                facade._attach_queue_meta(
                    _l_qid,
                    size_bytes=_l_sz,
                    preset=_eff_pre,
                    target_size_bytes=_eff_tb,
                    target_size_label=_eff_tl,
                    spoiler=_eff_sp,
                    watermark=wm_flag,
                    priority=_eff_pri,
                    tonemap=_eff_tm,
                    autocrop=_eff_ac,
                    norm=norm_flag,
                    hardsub=hardsub_flag,
                    smart_audio=sa_flag,
                    adaptive_crf=acrf_flag,
                    auto_sub_mode=autosub_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    explicit_fields=explicit_ar_fields,
                    **({"file_unique_id": url_uid} if url_uid else {}),
                    **({"force_dup": True} if force_dup else {}),
                )
                if yt_requested:
                    _qm = facade._bot.queue_meta.setdefault(_l_qid, {})
                    _qm["yt_height"] = yt_height
                    if yt_norm_url:
                        _qm["yt_url"] = yt_norm_url
                if name_is_provisional and not force_name:
                    _qm = facade._bot.queue_meta.setdefault(_l_qid, {})
                    _qm["name_provisional"] = True
                if rss_title:
                    _qm = facade._bot.queue_meta.setdefault(_l_qid, {})
                    _qm.setdefault("yt_title", str(rss_title).strip()[:200])
                l_pos = facade._insert_queue_item_with_priority(
                    queue, _l_qid, _l_entry, _eff_pri, facade._bot.queue_meta
                )
                saved = await before.persist(facade.save2db)
        if already_duplicate_url:
            return await event.reply("**Duplicate URL skipped — already in queue or history.**")
        if already_in_queue:
            return await event.reply("**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**")
        if not saved:
            return await _fail_reply(QUEUE_SAVE_ERROR)
        if len(queue) > 1 or facade.bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{l_pos}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                facade.track_background_task(
                    facade.listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await facade.logger(e)
        facade.release_pause_lease_now(pause_token)
        return await _fail_reply(f"An error Occurred:\n - {e}")
    finally:
        facade.release_pause_lease_now(pause_token)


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
    from . import queue as facade

    chat_id = event.chat_id
    user_id = event.sender_id
    if not (facade.user_is_allowed(user_id) or direct):
        return

    async def _fail_reply(msg):
        res = await event.reply(msg)
        return False if direct else res

    if not facade._bot.sqs:
        return await _fail_reply(
            "⚠️ **Torrent processing (qBittorrent) is currently disabled on this backend.**\n"
            "Please upload or forward media files directly."
        )
    anilist = True
    cust_fil = cust_v = flag = ""
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    tonemap_flag = None
    autocrop_flag = None
    norm_flag = None
    hardsub_flag = None
    autosub_flag = None
    sa_flag = None
    acrf_flag = None
    spoiler_flag = None
    wm_flag = None
    priority_val = 1
    explicit_ar_fields: set[str] = set()
    queue = facade.get_queue()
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
        args, norm_flag, hardsub_flag, studio_err = facade._extract_studio_job_flags(
            args
        )
        if studio_err:
            return await _fail_reply(studio_err)
        args, autosub_flag, autosub_err = _extract_autosub_flag(args)
        if autosub_err:
            return await _fail_reply(autosub_err)
        args, sa_flag, acrf_flag, intel_err = facade._extract_preencode_intel_flags(
            args
        )
        if intel_err:
            return await _fail_reply(intel_err)
        flag, args = facade.get_args(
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
            "-pri",
            "-tonemap",
            ["-b", "store_true"],
            ["-da", "store_false"],
            ["-y", "store_true"],
            ["-autocrop", "store_true"],
            ["-spoiler", "store_true"],
            ["-wm", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += "".join(f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc])
        else:
            cust_fil = facade.str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        force_name = flag.n
        preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
        if pre_err:
            return await _fail_reply(pre_err)
        target_size_bytes, target_size_label, t_err = facade._resolve_target_size_flag(
            flag
        )
        if t_err:
            return await _fail_reply(t_err)
        priority_val, pri_err = facade._resolve_priority_flag(flag)
        if pri_err:
            return await _fail_reply(pri_err)
        tonemap_flag, tm_err = facade._resolve_tonemap_flag(flag)
        if tm_err:
            return await _fail_reply(tm_err)
        if getattr(flag, "autocrop", False):
            autocrop_flag = True
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        explicit_ar_fields = facade._extract_explicit_autorule_fields(
            flag, norm=norm_flag, hardsub=hardsub_flag
        )
        if flag.s and not flag.s.isdigit():
            return await _fail_reply("`Value for '-s' arg has to be digit.`")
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
                    range(args), facade.itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            "Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await facade.release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    if not (facade.is_url(uri) or facade.is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    file = await facade.get_torrent(uri)
                    if file.error:
                        await event2.reply(file.error)
                        await facade.asyncio.sleep(10)
                        continue
                    item_mode = "None"
                    item_force_name = force_name
                    if (flag.b and flag.y) and file.count > 1:
                        file.name = flag.d or file.name
                        item_mode = "Batch."
                        item_force_name = None
                    elif (flag.s and flag.y) and file.count > 1:
                        if (ind := int(flag.s)) > (file.count - 1):
                            await event2.reply(
                                f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                                f"Total files in folder :- {file.count}`"
                            )
                            await facade.asyncio.sleep(5)
                            continue
                        if not facade.is_video_file(file.file_list[ind]):
                            await event2.reply("'-s': " + no_fl_spt_msg)
                            await facade.asyncio.sleep(5)
                            continue
                        item_mode = f"Select. {flag.s}"
                        file.name = flag.d or (file.file_list[ind].split("/"))[-1]
                    elif file.count > 1:
                        await event2.reply(no_bt_spt_msg)
                        await facade.asyncio.sleep(3)
                        continue
                    elif not facade.is_video_file(file.name):
                        await event2.reply(no_fl_spt_msg)
                        await facade.asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with facade.queue_lock:
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await facade.asyncio.sleep(5)
                        continue
                    batch_entry = None
                    if file.count > 1 and (flag.b and flag.y):
                        batch_entry = await facade.batch_preview(
                            event2,
                            file,
                            chat_id,
                            event2.id,
                            cust_v or facade.get_v(),
                            cust_fil or await file_io(facade.get_f),
                            user=user_id,
                            select_all=flag.y,
                            defer_save=True,
                        )
                        if not batch_entry:
                            await event2.reply(
                                "'-b': `Not added to queue due to unknown error!`"
                            )
                            await facade.asyncio.sleep(5)
                            continue
                    async with (
                        report_cancelled_queue_save(lambda: event2.reply(QUEUE_SAVE_ERROR)),
                        facade.queue_lock,
                        (batch_lock if batch_entry else nullcontext()),
                    ):
                        if pause_token is None:
                            pause_token = facade.acquire_pause_lease(facade.dl_pause)
                        _ql_qid = _available_link_qid(queue, chat_id, event2.id, or_event.id)
                        _ql_entry = [
                            file.name,
                            (user_id, None),
                            (
                                cust_v or facade.get_v(),
                                cust_fil or await file_io(facade.get_f),
                                ("qbit", item_mode),
                                item_force_name,
                                (anilist, uri),
                            ),
                        ]
                        (
                            _eff_pre,
                            _eff_tb,
                            _eff_tl,
                            _eff_sp,
                            _eff_pri,
                            _eff_tm,
                            _eff_ac,
                            _ar_actions,
                        ) = facade._apply_enqueue_autorules(
                            chat_id=chat_id,
                            filename=file.name,
                            size_bytes=int(getattr(file, "size", 0) or 0),
                            explicit_fields=explicit_ar_fields,
                            preset_name=preset_name,
                            target_size_bytes=target_size_bytes,
                            target_size_label=target_size_label,
                            spoiler_flag=spoiler_flag,
                            priority_val=priority_val,
                            tonemap_flag=tonemap_flag,
                            autocrop_flag=autocrop_flag,
                        )
                        before = QueueSnapshot(batches=bool(batch_entry))
                        facade._attach_queue_meta(
                            _ql_qid,
                            preset=_eff_pre,
                            target_size_bytes=_eff_tb,
                            target_size_label=_eff_tl,
                            spoiler=_eff_sp,
                            watermark=wm_flag,
                            priority=_eff_pri,
                            tonemap=_eff_tm,
                            autocrop=_eff_ac,
                            norm=norm_flag,
                            hardsub=hardsub_flag,
                            auto_sub_mode=autosub_flag,
                            smart_audio=sa_flag,
                            adaptive_crf=acrf_flag,
                            autorule_actions=_ar_actions,
                            source_chat_id=chat_id,
                            explicit_fields=explicit_ar_fields,
                        )
                        ql_pos = facade._insert_queue_item_with_priority(
                            queue, _ql_qid, _ql_entry, _eff_pri, facade._bot.queue_meta
                        )
                        if batch_entry:
                            facade._bot.batch_queue[_ql_qid] = batch_entry
                        save = facade.save2db_queue_and_batches if batch_entry else facade.save2db
                        saved = await before.persist(save)
                    if not saved:
                        return await event2.reply(QUEUE_SAVE_ERROR)

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{ql_pos}`\n`Please Wait , Encode will start soon`",
                    )
                    await facade.asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    facade.track_background_task(
                        facade.listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await facade.release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await _fail_reply(no_uri_msg)
        if not (facade.is_url(uri) or facade.is_magnet(uri)):
            return await _fail_reply(invalid_msg)
        file = await facade.get_torrent(uri)
        if file.error:
            return await _fail_reply(f"`{file.error}`")
        if flag and flag.b and file.count > 1:
            file.name = flag.d or file.name
            mode = "Batch."
            force_name = None
        elif flag and flag.s and file.count > 1:
            if (ind := int(flag.s)) > (file.count - 1):
                return await _fail_reply(
                    f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                    f"Total files in folder :- {file.count}`"
                )
            if not facade.is_video_file(file.file_list[ind]):
                return await _fail_reply("'-s': " + no_fl_spt_msg)
            mode = f"Select. {flag.s}"
            file.name = flag.d or (file.file_list[ind].split("/"))[-1]
        elif file.count > 1:
            return await _fail_reply(no_bt_spt_msg)
        elif not facade.is_video_file(file.name):
            return await _fail_reply(no_fl_spt_msg)
        already_in_queue = False
        async with facade.queue_lock:
            for item in queue.values():
                if file.name in item:
                    already_in_queue = True
                    break
        if already_in_queue:
            return await event.reply("**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**")
        batch_entry = None
        if file.count > 1 and (flag and flag.b):
            batch_entry = await facade.batch_preview(
                event,
                file,
                chat_id,
                event.id,
                cust_v or facade.get_v(),
                cust_fil or await file_io(facade.get_f),
                user=user_id,
                select_all=flag.y,
                defer_save=True,
            )
            if not batch_entry:
                res = await or_event.delete()
                return False if direct else res
        async with (
            report_cancelled_queue_save(lambda: event.reply(QUEUE_SAVE_ERROR)),
            facade.queue_lock,
            (batch_lock if batch_entry else nullcontext()),
        ):
            _ql_qid = _available_link_qid(queue, chat_id, event.id, or_event.id)
            _ql_entry = [
                file.name,
                (user_id, None),
                (
                    cust_v or facade.get_v(),
                    cust_fil or await file_io(facade.get_f),
                    ("qbit", mode),
                    force_name,
                    (anilist, uri),
                ),
            ]
            (
                _eff_pre,
                _eff_tb,
                _eff_tl,
                _eff_sp,
                _eff_pri,
                _eff_tm,
                _eff_ac,
                _ar_actions,
            ) = facade._apply_enqueue_autorules(
                chat_id=chat_id,
                filename=file.name,
                size_bytes=int(getattr(file, "size", 0) or 0),
                explicit_fields=explicit_ar_fields,
                preset_name=preset_name,
                target_size_bytes=target_size_bytes,
                target_size_label=target_size_label,
                spoiler_flag=spoiler_flag,
                priority_val=priority_val,
                tonemap_flag=tonemap_flag,
                autocrop_flag=autocrop_flag,
            )
            before = QueueSnapshot(batches=bool(batch_entry))
            facade._attach_queue_meta(
                _ql_qid,
                preset=_eff_pre,
                target_size_bytes=_eff_tb,
                target_size_label=_eff_tl,
                spoiler=_eff_sp,
                watermark=wm_flag,
                priority=_eff_pri,
                tonemap=_eff_tm,
                autocrop=_eff_ac,
                norm=norm_flag,
                hardsub=hardsub_flag,
                auto_sub_mode=autosub_flag,
                smart_audio=sa_flag,
                adaptive_crf=acrf_flag,
                autorule_actions=_ar_actions,
                source_chat_id=chat_id,
                explicit_fields=explicit_ar_fields,
            )
            ql_pos = facade._insert_queue_item_with_priority(
                queue, _ql_qid, _ql_entry, _eff_pri, facade._bot.queue_meta
            )
            if batch_entry:
                facade._bot.batch_queue[_ql_qid] = batch_entry
            save = facade.save2db_queue_and_batches if batch_entry else facade.save2db
            saved = await before.persist(save)
        if not saved:
            return await _fail_reply(QUEUE_SAVE_ERROR)
        if len(queue) > 1 or facade.bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{ql_pos}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                facade.track_background_task(
                    facade.listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await facade.logger(e)
        facade.release_pause_lease_now(pause_token)
        return await _fail_reply(f"An error Occurred.\n - {e}")
    finally:
        facade.release_pause_lease_now(pause_token)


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
    from . import queue as facade

    user = event.sender_id
    if not (facade.user_is_owner(user) or user == facade.get_previewer()):
        return await facade.try_delete(event)
    preview_list = facade.get_preview(list=True)
    preview_queue = facade.get_preview()
    if not preview_list:
        return await event.reply("`Nothing to Select.`")
    try:
        flag, args = facade.get_args(
            "-e", "-d", "--all", to_parse=args, get_unknown=True
        )
        if not (flag.d or flag.e or flag.all):
            return await event.reply(f"`{facade.enselect.__doc__}`")
        err = ""
        msg = ""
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
            await facade.asyncio.sleep(10)
            await reply.delete()
            return await facade.try_delete(event)
        if flag.e:
            if facade.valid_range(flag.e):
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
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{facade.sdict.get(v)}'"
                    msg += "\n\n"
            msg += "\n"
        if flag.d:
            if facade.valid_range(flag.d):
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
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{facade.sdict.get(v)}'"
                    msg += "\n\n"
        if err:
            msg += "\n**Errors:**\n"
            msg += err

        replies = []
        for msg_ in await facade.split_text(msg):
            reply = await event.reply(msg_)
            replies.append(reply)
        await facade.asyncio.sleep(10)
        for reply in replies:
            await facade.try_delete(reply)
        await facade.try_delete(event)
    except Exception as exc:
        await facade.logger(exc)


async def pencode(
    message, args=None, sender_id=None, flag=None, *, force_dup: bool = False,
    track_map: list[str] | None = None,
):
    from . import queue as facade

    try:
        if not (message.from_user or sender_id):
            await facade.msg_sleep_delete(message, f"`{facade.enquip4()}`", time=20)
            return False
        chat_id = facade.extract_chat_id(message)
        if not chat_id:
            return False
        sender_id = sender_id or message.from_user.id
        if sender_id != chat_id and not facade.get_var("groupenc"):
            await facade.msg_sleep_delete(
                message,
                "**Pm me with files to encode instead\nOR\nSend** `/groupenc on` **to turn on group encoding!**\n__This message will self destruct in 10 seconds__",
            )
            return False
        if not (facade.user_is_allowed(chat_id) or facade.user_is_allowed(sender_id)):
            await message.delete()
            return False
        if message.document:
            if message.document.mime_type not in facade.video_mimetype:
                return False
        xxx = None
        if facade.get_queue() or facade.bot_is_paused():
            xxx = await facade.tg_gate.send_status_message(
                chat_id, message, "`Adding To Queue`", max_wait=2.0
            )
        raw_name = facade.get_filename(message)
        name = raw_name
        file_uid = facade._extract_media_unique_id(message)
        is_duplicate = False
        dup_card_html = None
        dup_card_html = None
        dup_buttons = None
        queue_pos = -1
        priority_val = 1
        qid = (chat_id, message.id)
        anilist = True
        cust_fil = cust_v = ""
        force_name = None
        preset_name = None
        target_size_bytes = None
        target_size_label = None
        spoiler_flag = None
        wm_flag = None
        tonemap_flag = None
        autocrop_flag = None
        norm_flag = None
        hardsub_flag = None
        autosub_flag = None
        sa_flag = None
        acrf_flag = None
        uri = None
        if args:
            if not flag:
                args, norm_flag, hardsub_flag, studio_err = (
                    facade._extract_studio_job_flags(args)
                )
                if studio_err:
                    if xxx:
                        await facade.edit_message(
                            xxx, studio_err, force=True, min_interval=0.0
                        )
                    else:
                        await facade.reply_message(message, studio_err, quote=True)
                    return False
                args, autosub_flag, autosub_err = _extract_autosub_flag(args)
                if autosub_err:
                    if xxx:
                        await facade.edit_message(
                            xxx, autosub_err, force=True, min_interval=0.0
                        )
                    else:
                        await facade.reply_message(message, autosub_err, quote=True)
                    return False
                args, sa_flag, acrf_flag, intel_err = (
                    facade._extract_preencode_intel_flags(args)
                )
                if intel_err:
                    if xxx:
                        await facade.edit_message(
                            xxx, intel_err, force=True, min_interval=0.0
                        )
                    else:
                        await facade.reply_message(message, intel_err, quote=True)
                    return False
                flag, args = facade.get_args(
                    ["-da", "store_false"],
                    "-f",
                    "-rm",
                    "-n",
                    "-tc",
                    "-tf",
                    "-v",
                    "-pre",
                    "-target",
                    "-pri",
                    "-tonemap",
                    ["-autocrop", "store_true"],
                    ["-spoiler", "store_true"],
                    ["-wm", "store_true"],
                    to_parse=args,
                    get_unknown=True,
                )
                try:
                    flag._norm_flag = norm_flag
                    flag._hardsub_flag = hardsub_flag
                    flag._autosub_flag = autosub_flag
                    flag._sa_flag = sa_flag
                    flag._acrf_flag = acrf_flag
                except Exception:
                    pass
            else:
                norm_flag = getattr(flag, "_norm_flag", None)
                hardsub_flag = getattr(flag, "_hardsub_flag", None)
                autosub_flag = getattr(flag, "_autosub_flag", None)
                sa_flag = getattr(flag, "_sa_flag", None)
                acrf_flag = getattr(flag, "_acrf_flag", None)
            if flag.rm or flag.tc or flag.tf:
                cust_fil = flag.rm or "disabled__"
                cust_fil += "".join(
                    f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
                )
            else:
                cust_fil = facade.str_esc(flag.f)
            anilist = flag.da
            cust_v = flag.v
            force_name = flag.n
            preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
            if pre_err:
                if xxx:
                    await facade.edit_message(
                        xxx, pre_err, force=True, min_interval=0.0
                    )
                else:
                    await facade.reply_message(message, pre_err, quote=True)
                return False
            target_size_bytes, target_size_label, t_err = (
                facade._resolve_target_size_flag(flag)
            )
            if t_err:
                if xxx:
                    await facade.edit_message(xxx, t_err, force=True, min_interval=0.0)
                else:
                    await facade.reply_message(message, t_err, quote=True)
                return False
            priority_val, pri_err = facade._resolve_priority_flag(flag)
            if pri_err:
                if xxx:
                    await facade.edit_message(
                        xxx, pri_err, force=True, min_interval=0.0
                    )
                else:
                    await facade.reply_message(message, pri_err, quote=True)
                return False
            tonemap_flag, tm_err = facade._resolve_tonemap_flag(flag)
            if tm_err:
                if xxx:
                    await facade.edit_message(xxx, tm_err, force=True, min_interval=0.0)
                else:
                    await facade.reply_message(message, tm_err, quote=True)
                return False
            if getattr(flag, "autocrop", False):
                autocrop_flag = True
            if getattr(flag, "spoiler", False):
                spoiler_flag = True
            if getattr(flag, "wm", False):
                wm_flag = True

        async with (
            report_cancelled_queue_save(lambda: facade.reply_message(message, QUEUE_SAVE_ERROR, quote=True)),
            facade.queue_lock,
        ):
            queue = facade.get_queue()
            meta_map = getattr(facade._bot, "queue_meta", None)
            if not isinstance(meta_map, dict):
                meta_map = {}
                facade._bot.queue_meta = meta_map

            if facade._bot.quarantine and not force_dup:
                from bot.utils.quarantine_utils import key as quarantine_key

                token = quarantine_key(qid)
                if facade._bot.quarantine.get(token, {}).get("held"):
                    is_duplicate = True
                    dup_card_html = f"Job quarantined. Owner can use <code>/failed replay {token}</code>."

            # Keep O(1) active file_unique_id index in sync if queue was restored externally
            if file_uid and not facade._active_queue_uids and queue:
                facade.sync_active_queue_uids()

            existing_names = {
                str(item[0])
                for item in queue.values()
                if isinstance(item, (list, tuple)) and item
            }

            scope = (
                facade._bot.queue_dedup_scope
                if getattr(facade._bot, "queue_dedup_enabled", False)
                else "both"
            )
            if (
                (scope == "history_only" or track_map)
                and qid in queue
                and not force_dup
                and not is_duplicate
            ):
                is_duplicate = True
                tok = facade._register_dup_force_token(
                    chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                )
                dup_card_html = "This message is already queued."
                dup_buttons = [
                    [
                        facade.ui_button(
                            "Force Enqueue", data=f"dupf_{tok}", style="primary"
                        )
                    ]
                ]
            if not force_dup and not is_duplicate:
                if file_uid:
                    existing_qid = (
                        facade._active_queue_uids.get(file_uid)
                        if scope != "history_only"
                        else None
                    )
                    if existing_qid is not None and existing_qid not in queue:
                        facade._active_queue_uids.pop(file_uid, None)
                        existing_qid = None
                    if existing_qid is not None:
                        q_keys = list(queue.keys())
                        dup_pos = q_keys.index(existing_qid)
                        is_duplicate = True
                        tok = facade._register_dup_force_token(
                            chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                        )
                        dup_card_html = (
                            f"<b>♻️ Already Queued</b>\n"
                            f"<code>{facade.html_escape(raw_name)}</code>\n"
                            f"• Already in queue at position <b>#{dup_pos}</b>."
                        )
                        dup_buttons = [
                            [
                                facade.ui_button(
                                    "➕ Force Enqueue",
                                    data=f"dupf_{tok}",
                                    style="primary",
                                )
                            ]
                        ]
                    else:
                        from bot.utils.history_utils import lookup_seen_unique_id

                        hist_hit = (
                            lookup_seen_unique_id(file_uid)
                            if scope != "queue_only"
                            else None
                        )
                        if hist_hit:
                            is_duplicate = True
                            age_str = facade._format_age_short(hist_hit.get("ts", 0.0))
                            prev_nm = str(hist_hit.get("name") or raw_name)
                            tok = facade._register_dup_force_token(
                                chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                            )
                            dup_card_html = (
                                f"<b>♻️ Already Encoded</b>\n"
                                f"<code>{facade.html_escape(raw_name)}</code>\n"
                                f"• Previously encoded <b>{facade.html_escape(age_str)}</b> as "
                                f"<code>{facade.html_escape(prev_nm[:80])}</code>."
                            )
                            dup_buttons = [
                                [
                                    facade.ui_button(
                                        "➕ Force Enqueue",
                                        data=f"dupf_{tok}",
                                        style="primary",
                                    )
                                ]
                            ]
                else:
                    # Legacy fallback when message has no file_unique_id
                    if scope != "history_only" and name in existing_names:
                        is_duplicate = True

            if (
                not force_dup
                and not is_duplicate
                and getattr(facade._bot, "queue_dedup_enabled", False)
            ):
                from bot.utils.history_utils import history_records_for_dedup
                from bot.utils.queue_intel import duplicate

                media = getattr(message, "video", None) or getattr(
                    message, "document", None
                )
                if duplicate(
                    name,
                    getattr(media, "duration", 0),
                    getattr(media, "file_size", 0),
                    queue,
                    meta_map,
                    () if scope == "queue_only" else history_records_for_dedup(),
                    facade._bot,
                ):
                    is_duplicate = True
                    tok = facade._register_dup_force_token(
                        chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                    )
                    dup_card_html = f"Possible duplicate by title, duration and size: {facade.html_escape(name)}"
                    dup_buttons = [
                        [
                            facade.ui_button(
                                "Force Enqueue", data=f"dupf_{tok}", style="primary"
                            )
                        ]
                    ]

            if not is_duplicate:
                # Auto-disambiguate colliding generic filenames (e.g. `video.mp4`) for distinct files or forced duplicates
                if (
                    file_uid or force_dup or scope == "history_only"
                ) and name in existing_names:
                    name = facade._disambiguate_filename(name, file_uid, existing_names)
                # Handle re-enqueueing the same (chat_id, msg_id) cleanly under force_dup
                is_forced_dup = bool(force_dup)
                if force_dup and qid in queue:
                    qid = (chat_id, f"{message.id}_{facade.secrets.token_hex(2)}")
                    is_forced_dup = True

                entry_val = [
                    name,
                    (sender_id, None),
                    (
                        cust_v or facade.get_v(),
                        cust_fil or await file_io(facade.get_f),
                        ("tg", "None"),
                        force_name,
                        (anilist, uri),
                    ),
                ]
                m_obj = getattr(message, "video", None) or getattr(
                    message, "document", None
                )
                dur_val = getattr(m_obj, "duration", 0) if m_obj is not None else 0
                sz_val = getattr(m_obj, "file_size", 0) if m_obj is not None else 0
                raw_h = getattr(m_obj, "height", 0) if m_obj is not None else 0
                h_val = (
                    int(raw_h)
                    if isinstance(raw_h, int)
                    and not isinstance(raw_h, bool)
                    and raw_h > 0
                    else 0
                )
                explicit_ar_fields = facade._extract_explicit_autorule_fields(
                    flag, norm=norm_flag, hardsub=hardsub_flag
                )
                from bot.utils.autorule_utils import extract_forward_chat_id

                fwd_chat_id = extract_forward_chat_id(message)
                (
                    preset_name,
                    target_size_bytes,
                    target_size_label,
                    spoiler_flag,
                    priority_val,
                    tonemap_flag,
                    autocrop_flag,
                    _ar_actions,
                ) = facade._apply_enqueue_autorules(
                    chat_id=chat_id,
                    filename=raw_name,
                    size_bytes=int(sz_val or 0),
                    forward_from_chat_id=fwd_chat_id,
                    explicit_fields=explicit_ar_fields,
                    preset_name=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler_flag=spoiler_flag,
                    priority_val=priority_val,
                    tonemap_flag=tonemap_flag,
                    autocrop_flag=autocrop_flag,
                )
                before = QueueSnapshot()
                facade._attach_queue_meta(
                    qid,
                    size_bytes=int(sz_val or 0),
                    media_seconds=float(dur_val or 0),
                    preset=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler=spoiler_flag,
                    watermark=wm_flag,
                    priority=priority_val,
                    file_unique_id=file_uid,
                    height=h_val,
                    tonemap=tonemap_flag,
                    autocrop=autocrop_flag,
                    norm=norm_flag,
                    hardsub=hardsub_flag,
                    auto_sub_mode=autosub_flag,
                    smart_audio=sa_flag,
                    adaptive_crf=acrf_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    forward_from_chat_id=fwd_chat_id,
                    explicit_fields=explicit_ar_fields,
                    force_dup=is_forced_dup,
                )
                if track_map:
                    facade._bot.queue_meta.setdefault(qid, {})["map_args"] = list(track_map)

                from bot.workers.auto.transcode import telegram_media_dc

                dc_id = telegram_media_dc(message)
                if dc_id is not None:
                    facade._bot.queue_meta.setdefault(qid, {})["dc_id"] = dc_id
                queue_pos = facade._insert_queue_item_with_priority(
                    queue, qid, entry_val, priority_val, facade._bot.queue_meta
                )
                saved = await before.persist(facade.save2db)
                if saved and file_uid and file_uid not in facade._active_queue_uids:
                    facade._active_queue_uids[file_uid] = qid

        if not is_duplicate and not saved:
            await facade.reply_message(message, QUEUE_SAVE_ERROR, quote=True)
            return False

        if is_duplicate:
            if dup_card_html:
                if xxx:
                    await facade.edit_message(
                        xxx,
                        dup_card_html,
                        buttons=dup_buttons,
                        force=True,
                        min_interval=0.0,
                        parse_mode="html",
                    )
                else:
                    await facade.reply_message(
                        message,
                        dup_card_html,
                        buttons=dup_buttons,
                        quote=True,
                        parse_mode="html",
                    )
            elif xxx:
                try:
                    await facade.tg_gate.execute(
                        xxx.edit,
                        "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**",
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            else:
                try:
                    await facade.tg_gate.execute(
                        message.reply,
                        "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**",
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            await facade.add_multi(message, args, sender_id, flag)
            return False

        if queue_pos > 0 or facade.bot_is_paused():
            pri_suffix = (
                " (🔺 HIGH)"
                if priority_val == 2
                else (" (🔻 LOW)" if priority_val == 0 else "")
            )
            text = f"**Added To Queue ⏰, POS:** `{queue_pos}`{pri_suffix} \n`Please Wait , Encode will start soon`"
            if xxx:
                try:
                    await facade.tg_gate.execute(
                        xxx.edit,
                        text,
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            elif facade.tg_gate.get_flood_wait_remaining() == 0:
                try:
                    await facade.tg_gate.execute(
                        message.reply,
                        text,
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
        await facade.add_multi(message, args, sender_id, flag)
        return True
    except Exception as exc:
        await facade.logger(exc)
        return False


async def dup_force_callback(client, query):
    """Handle `dupf_<tok>` Force Enqueue button from duplicate-detection cards."""
    from . import queue as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(
            query, "You're not allowed to do this!", show_alert=True
        )
    tok = str(data or "")[len("dupf_") :].strip()
    existing = facade._DUP_FORCE_TOKENS.get(tok)
    if existing:
        tok_sender = existing.get("sender_id")
        if not facade.user_is_owner(user_id) and (tok_sender is None or int(tok_sender) != int(user_id)):
            return await facade.safe_callback_answer(
                query, "Only the owner or submitter can force-enqueue this file!", show_alert=True
            )
    entry = facade._DUP_FORCE_TOKENS.pop(tok, None)
    if (
        not entry
        or (facade.time.time() - float(entry.get("ts", 0.0))) > facade._DUP_FORCE_TTL
    ):
        await facade.safe_callback_answer(
            query, "Force-enqueue token expired.", show_alert=True
        )
        await facade.edit_message(
            query,
            "<b>⏱ Force-enqueue button expired.</b> Re-send the file or use <code>/add</code>.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    await facade.safe_callback_answer(query, "Enqueuing duplicate…")
    try:
        cli = client or facade.pyro
        media = await cli.get_messages(entry["chat_id"], entry["msg_id"])
        if media is None or getattr(media, "empty", False) is True:
            await facade.edit_message(
                query,
                "<b>⚠️ Original media message could not be fetched.</b>",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
            return
        ok = await facade.pencode(
            media,
            entry.get("args"),
            entry.get("sender_id") or user_id,
            flag=entry.get("flag"),
            force_dup=True,
            **({"track_map": entry["track_map"]} if entry.get("track_map") else {}),
        )
        status_txt = (
            "<b>✅ Force-enqueued into queue.</b>"
            if ok
            else "<b>⚠️ Could not enqueue file.</b>"
        )
        await facade.edit_message(
            query,
            status_txt,
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            query,
            f"<b>🚨 Force enqueue failed:</b> <code>{facade.html_escape(str(exc))}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )


async def add_multi(message, args, sender_id, flag):
    from . import queue as facade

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
            await facade.asyncio.sleep(3)
            await facade.pencode(media, args, sender_id, flag)

        facade.track_background_task(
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
    from . import queue as facade

    user_id = event.sender_id
    if not facade.user_is_allowed(user_id):
        return
    if not event.is_reply:
        return await event.reply("Command needs to be a replied message.")
    try:
        event_2 = await event.get_reply_message()
        if event_2.file:
            media = await client.get_messages(event.chat_id, event_2.id)
            if media.empty:
                return await event.reply("Try again!")
            await facade.pencode(media, args, user_id)
            return
        if event_2.text and args and "-yt" in str(args).split() and facade.is_url(event_2.text.strip()):
            yt_args = f"{args.strip()} {event_2.text.strip()}"
            facade.track_background_task(
                facade.enleech(event_2, yt_args, client, True), name="addqueue_enleech_yt"
            )
            return
        if not facade.user_is_owner(user_id):
            return
        command, args = (
            event_2.text.split(maxsplit=1)
            if (event_2.text and len(event_2.text.split()) > 1)
            else (event_2.text, None)
        )
        if not (
            command and facade.check_cmds(command, "/l", "/ql", "/qbleech", "/leech")
        ):
            return await event.reply(facade.addqueue.__doc__)
        if facade.check_cmds(command, "/l", "/leech"):
            facade.track_background_task(
                facade.enleech(event_2, args, client, True), name="addqueue_enleech"
            )
        elif facade.check_cmds(command, "/ql", "/qbleech"):
            facade.track_background_task(
                facade.enleech2(event_2, args, client, True), name="addqueue_enleech2"
            )
    except Exception as exc:
        await facade.logger(exc)
    finally:
        await facade.try_delete(event)


async def ladder_cmd(event, args, client):
    """Queue a single-download multi-resolution ladder job (`/ladder 1080p,720p,480p [-pre <preset>] [url]`)."""
    import posixpath
    from urllib.parse import unquote, urlsplit

    from bot.utils.os_utils import sanitize_filename
    from bot.workers.auto.transcode_ladder import parse_ladder_heights

    from . import queue as facade

    user_id = event.sender_id
    chat_id = event.chat_id
    if not facade.user_is_allowed(user_id):
        return await facade.try_delete(event)

    raw_args = str(args or "").strip()
    if not raw_args:
        return await facade.reply_message(
            event,
            "<b>🪜 Multi-Resolution Ladder</b>\n"
            "Reply to a video or pass a direct URL:\n"
            "<code>/ladder 1080p,720p,480p</code>\n"
            "<code>/ladder 720,480 -pre hevc720_railway https://example.com/ep01.mkv</code>",
            quote=True,
            parse_mode="html",
        )

    flag, rest = facade.get_args("-pre", to_parse=raw_args, get_unknown=True)
    preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
    if pre_err:
        return await facade.reply_message(event, pre_err, quote=True)

    rest_tokens = [t for t in str(rest or "").split() if t.strip()]
    url_token = None
    height_tokens: list[str] = []
    for tok in rest_tokens:
        if url_token is None and facade.is_url(tok):
            url_token = tok
        else:
            height_tokens.append(tok)

    try:
        rungs = parse_ladder_heights(" ".join(height_tokens))
    except ValueError as exc:
        return await facade.reply_message(event, f"`{exc}`", quote=True)

    queue = facade.get_queue()
    if url_token:
        from bot.web.intake import resolve_and_validate_public_http_url

        try:
            clean_url = await resolve_and_validate_public_http_url(url_token, fail_closed_on_dns_error=True)
        except Exception as exc:
            return await facade.reply_message(event, f"`{exc}`", quote=True)
        leaf = posixpath.basename(unquote(urlsplit(clean_url).path or "")).strip()
        file_name = sanitize_filename(leaf, default="") or f"ladder_{facade.secrets.token_hex(3)}.mkv"
        if "." not in file_name:
            file_name = f"{file_name}.mkv"
        qid = (chat_id, event.id)
        entry = [
            file_name,
            (user_id, None),
            (
                facade.get_v(),
                await file_io(facade.get_f),
                ("aria2", "None"),
                None,
                (True, clean_url),
            ),
        ]
        size_bytes = 0
    else:
        if not event.is_reply:
            return await facade.reply_message(
                event,
                "`Reply to a video message or include a direct HTTP/HTTPS URL.`",
                quote=True,
            )
        rep = await event.get_reply_message()
        if not rep or not getattr(rep, "file", None):
            return await facade.reply_message(
                event,
                "`Replied message must contain a video or document file.`",
                quote=True,
            )
        media = await client.get_messages(chat_id, rep.id)
        if not media or getattr(media, "empty", False):
            return await facade.reply_message(event, "`Could not load replied media.`", quote=True)
        file_name = facade.get_filename(media) or f"ladder_{rep.id}.mkv"
        qid = (chat_id, media.id)
        entry = [
            file_name,
            (user_id, None),
            (
                facade.get_v(),
                await file_io(facade.get_f),
                ("tg", "None"),
                None,
                (True, None),
            ),
        ]
        m_obj = getattr(media, "video", None) or getattr(media, "document", None)
        size_bytes = int(getattr(m_obj, "file_size", 0) or 0)

    async with facade.queue_lock:
        if qid in queue:
            qid = (chat_id, f"{qid[1]}_lad_{facade.secrets.token_hex(2)}")
        prev_meta = facade.copy.deepcopy(facade._bot.queue_meta.get(qid)) if qid in facade._bot.queue_meta else None
        facade._insert_queue_item_with_priority(queue, qid, entry, 1, facade._bot.queue_meta)
        meta = dict(facade._bot.queue_meta.get(qid) or {})
        meta["ladder"] = list(rungs)
        meta["source_chat_id"] = chat_id
        if size_bytes > 0:
            meta["size_bytes"] = size_bytes
        if preset_name:
            meta["preset"] = preset_name
            meta["explicit_fields"] = sorted(set(meta.get("explicit_fields") or ()) | {"preset"})
        facade._bot.queue_meta[qid] = meta
        facade.bump_queue_version()

        def _rollback_ladder() -> None:
            queue.pop(qid, None)
            if prev_meta is None:
                facade._bot.queue_meta.pop(qid, None)
            else:
                facade._bot.queue_meta[qid] = prev_meta
            facade.bump_queue_version()

        try:
            saved = await facade.save2db()
        except asyncio.CancelledError:
            _rollback_ladder()
            raise
        except Exception as exc:
            _rollback_ladder()
            return await facade.reply_message(
                event, f"`Failed to persist ladder job: {exc}`", quote=True
            )
        if saved is False:
            _rollback_ladder()
            return await facade.reply_message(
                event, "`Failed to persist ladder job. Queue unchanged.`", quote=True
            )

    rungs_lbl = ", ".join(f"{h}p" for h in rungs)
    pre_lbl = f" · preset <code>{facade.html_escape(preset_name)}</code>" if preset_name else ""
    return await facade.reply_message(
        event,
        f"<b>🪜 Ladder job queued</b>\n"
        f"• <b>File:</b> <code>{facade.html_escape(file_name)}</code>\n"
        f"• <b>Rungs:</b> <code>{rungs_lbl}</code>{pre_lbl}",
        quote=True,
        parse_mode="html",
    )
