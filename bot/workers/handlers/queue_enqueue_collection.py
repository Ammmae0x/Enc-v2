from __future__ import annotations

import asyncio
from typing import Any

from bot.utils.file_io import file_io
from bot.utils.queue_utils import QUEUE_SAVE_ERROR, QueueSnapshot

from .queue_enqueue_admission import _batch_insert_queue_items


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
    on_progress=None,
) -> tuple[int, int, bool]:
    """Commit bounded batches, preserving already committed jobs on failure."""
    added = skipped = 0
    for start in range(0, len(items), 500):
        batch_options = options
        if len(items) != 1 and options.get("force_name"):
            batch_options = dict(options, force_name=None)
        count, duplicates, saved = await _enqueue_yt_collection_batch(
            items[start:start + 500], chat_id=chat_id, user_id=user_id,
            base_msg_id=base_msg_id, options=batch_options,
        )
        added += count
        skipped += duplicates
        if on_progress is not None:
            await on_progress(added, skipped, min(start + 500, len(items)), len(items))
        if not saved:
            return added, skipped, False
        await asyncio.sleep(0)
    return added, skipped, True


async def _enqueue_yt_collection_batch(
    items: list[dict[str, Any]],
    *,
    chat_id: Any,
    user_id: Any,
    base_msg_id: Any,
    options: dict[str, Any],
) -> tuple[int, int, bool]:
    """Enqueue one batch with dedup and rollback-safe persistence."""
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

    async def report_progress(added, skipped, processed, total):
        if total <= 500:
            return
        await facade.edit_message(
            query,
            f"<b>Queuing collection</b>\nProcessed: <code>{processed}/{total}</code> · "
            f"Queued: <code>{added}</code> · Skipped: <code>{skipped}</code>",
            buttons=[], min_interval=5.0, parse_mode="html",
        )

    added_n, dup_n, saved = await _enqueue_yt_collection_items(
        items,
        chat_id=entry["chat_id"],
        user_id=entry["sender_id"] or user_id,
        base_msg_id=entry["base_msg_id"],
        options=entry["options"],
        on_progress=report_progress,
    )
    if not saved:
        return await facade.edit_message(
            query,
            f"<b>⚠️ {facade.html_escape(QUEUE_SAVE_ERROR)}</b>\n"
            f"Already queued: <code>{added_n}</code> · "
            f"Skipped duplicates: <code>{dup_n}</code>",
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
