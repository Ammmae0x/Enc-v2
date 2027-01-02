"""Implementation for ops queue."""

from __future__ import annotations

from . import ops as facade


def _extract_entry_host(entry: facade.Any, meta: facade.Any) -> str:
    """Extract normalized lowercase hostname from a queue entry URL or metadata."""
    from urllib.parse import urlsplit

    urls: list[str] = []
    if isinstance(entry, (list, tuple)) and len(entry) >= 3:
        try:
            au = entry[2][4]
            if isinstance(au, (list, tuple)) and len(au) >= 2 and isinstance(au[1], str):
                urls.append(au[1])
        except (IndexError, TypeError):
            pass
    if isinstance(meta, dict):
        for field in ("yt_url", "source_url"):
            val = meta.get(field)
            if isinstance(val, str) and val.strip():
                urls.append(val)
    for raw in urls:
        if raw.lower().startswith(("http://", "https://")):
            try:
                host = (urlsplit(raw).hostname or "").strip().lower().rstrip(".")
                if host:
                    return host
            except ValueError:
                continue
    return ""


async def dedup_queue_now(*, save_fn=None) -> dict[str, facade.Any]:
    """Prune duplicate pending queue entries on demand respecting protected_qids, force_dup, and queue_dedup_scope."""
    from bot import batch_lock, queue_lock
    from bot.utils.batch_utils import clean_batch
    from bot.utils.history_utils import history_records_for_dedup
    from bot.utils.queue_utils import (
        QueueSnapshot,
        bump_queue_version,
        get_protected_qids,
    )
    from bot.utils.ytdlp_utils import find_duplicate_queue_qids
    from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue
    from bot.workers.handlers import queue as queue_facade

    raw_scope = getattr(facade._bot, "queue_dedup_scope", "both")
    dedup_scope = str(raw_scope or "both").strip().lower()
    if dedup_scope not in ("both", "queue", "queue_only", "history", "history_only"):
        dedup_scope = "both"
    need_history = dedup_scope not in ("queue", "queue_only")
    hist = getattr(facade._bot, "encode_history", None)
    seen_ids = (
        hist.get("seen_unique_ids")
        if (need_history and isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict))
        else {}
    )
    hist_records = history_records_for_dedup() if need_history else ()
    saver = save_fn if save_fn is not None else facade.db_utils.save2db_queue_and_batches

    async with queue_lock, batch_lock:
        if not facade._bot.queue:
            return {"ok": True, "removed": 0, "revision": facade._bot.queue_version}
        protected = get_protected_qids(facade._bot.queue, include_slot_zero=not facade._bot.paused)
        dups = find_duplicate_queue_qids(
            facade._bot.queue,
            facade._bot.queue_meta,
            seen_ids,
            hist_records,
            protected_qids=protected,
            scope=dedup_scope,
        )
        if not dups:
            return {"ok": True, "removed": 0, "revision": facade._bot.queue_version}
        before = QueueSnapshot(deleting=True)
        for qid in dups:
            facade._bot.queue.pop(qid, None)
            facade._bot.queue_meta.pop(qid, None)
            await clean_batch(key=qid)
        bump_queue_version()
        if not await before.persist(saver, finalize_removals=False):
            raise facade.web.HTTPServiceUnavailable()
        removed = before.record_removals()
        queue_facade._cleanup_cleared_job_state(dups)
        queue_facade.sync_active_queue_uids()
        await before.discard_removed_subtitles(removed)
        rev = facade._bot.queue_version
        q_snap = dict(facade._bot.queue)
    reconcile_prefetch_with_queue(q_snap)
    return {"ok": True, "removed": len(dups), "revision": rev}


def _parse_optional_mb_bound(data: dict[str, facade.Any], key: str) -> int | None:
    if key not in data or data.get(key) is None or data.get(key) == "":
        return None
    raw = data.get(key)
    if isinstance(raw, bool):
        raise facade.APIError(f"{key} must be a non-negative number", 400)
    num = facade._finite_float(raw)
    if num is None or num < 0:
        raise facade.APIError(f"{key} must be a finite non-negative number", 400)
    scaled = num * 1048576
    if not facade.math.isfinite(scaled):
        raise facade.APIError(f"{key} is too large to represent in bytes", 400)
    return int(scaled)


async def bulk_remove_queue(data: dict[str, facade.Any], *, save_fn=None) -> dict[str, facade.Any]:
    """Preview or atomically delete pending jobs matching host/contains/size filters."""
    from bot import batch_lock, queue_lock
    from bot.utils.batch_utils import clean_batch
    from bot.utils.queue_query import queue_item_size_bytes
    from bot.utils.queue_utils import (
        QueueSnapshot,
        bump_queue_version,
        get_protected_qids,
    )
    from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue
    from bot.workers.handlers import queue as queue_facade

    dry_run = data.get("dry_run")
    if not isinstance(dry_run, bool):
        raise facade.APIError("dry_run must be a boolean", 400)

    raw_host = data.get("host")
    if raw_host is not None and not isinstance(raw_host, str):
        raise facade.APIError("host must be a string", 400)
    target_host = (raw_host or "").strip().lower().rstrip(".")

    raw_contains = data.get("contains")
    if raw_contains is not None and not isinstance(raw_contains, str):
        raise facade.APIError("contains must be a string", 400)
    target_contains = (raw_contains or "").strip().casefold()

    min_bytes = facade._parse_optional_mb_bound(data, "min_size_mb")
    max_bytes = facade._parse_optional_mb_bound(data, "max_size_mb")
    if min_bytes is not None and max_bytes is not None and min_bytes > max_bytes:
        raise facade.APIError("min_size_mb cannot exceed max_size_mb", 400)

    if not target_host and not target_contains and min_bytes is None and max_bytes is None:
        raise facade.APIError("Specify at least one filter criterion", 400)

    def _matches(entry: facade.Any, meta: facade.Any) -> bool:
        if target_host:
            h = facade._extract_entry_host(entry, meta)
            if not h or (h != target_host and not h.endswith("." + target_host)):
                return False
        if target_contains:
            name = str(entry[0]) if isinstance(entry, (list, tuple)) and entry else ""
            title = str(meta.get("yt_title") or "") if isinstance(meta, dict) else ""
            preset = str(meta.get("preset") or "") if isinstance(meta, dict) else ""
            haystack = f"{name} {title} {preset}".casefold()
            if target_contains not in haystack:
                return False
        if min_bytes is not None or max_bytes is not None:
            size_b = queue_item_size_bytes(meta if isinstance(meta, dict) else {})
            if size_b <= 0:
                return False
            if min_bytes is not None and size_b < min_bytes:
                return False
            if max_bytes is not None and size_b > max_bytes:
                return False
        return True

    from bot.utils.operations_audit import _ACTOR as _audit_actor

    principal = _audit_actor.get()
    filters = target_host, target_contains, min_bytes, max_bytes
    saver = save_fn if save_fn is not None else facade.db_utils.save2db_queue_and_batches
    async with queue_lock, batch_lock:
        protected = get_protected_qids(facade._bot.queue, include_slot_zero=not facade._bot.paused)
        matched_keys = tuple(
            qid for qid, entry in facade._bot.queue.items()
            if qid not in protected and _matches(entry, facade._bot.queue_meta.get(qid))
        )
        rev = facade._bot.queue_version
        review = (principal, filters, rev, matched_keys)
        now = facade._preview_clock()
        while facade._delete_reviews:
            oldest = next(iter(facade._delete_reviews))
            if facade._delete_reviews[oldest][0] > now:
                break
            del facade._delete_reviews[oldest]
        if dry_run:
            token = facade.secrets.token_urlsafe(24)
            if len(facade._delete_reviews) >= 64:
                del facade._delete_reviews[next(iter(facade._delete_reviews))]
            facade._delete_reviews[token] = (now + 300, review)
            return {
                "ok": True,
                "dry_run": True,
                "matched_count": len(matched_keys),
                "sample_names": [
                    str(entry[0]) if isinstance(entry := facade._bot.queue[qid], (list, tuple)) and entry else str(qid)
                    for qid in matched_keys[:10]
                ],
                "revision": rev,
                "preview_token": token,
            }
        token = data.get("preview_token")
        record = facade._delete_reviews.get(token) if isinstance(token, str) else None
        if not record or record[1][0] != principal:
            raise facade.web.HTTPConflict()
        del facade._delete_reviews[token]
        if (record[1] != review or type(data.get("revision")) is not int
                or data["revision"] != rev):
            raise facade.web.HTTPConflict()
        if not matched_keys:
            return {
                "ok": True,
                "dry_run": False,
                "removed": 0,
                "matched_count": 0,
                "revision": facade._bot.queue_version,
            }
        before = QueueSnapshot(deleting=True)
        for qid in matched_keys:
            facade._bot.queue.pop(qid, None)
            facade._bot.queue_meta.pop(qid, None)
            await clean_batch(key=qid)
        bump_queue_version()
        if not await before.persist(saver, finalize_removals=False):
            raise facade.web.HTTPServiceUnavailable()
        removed = before.record_removals()
        queue_facade._cleanup_cleared_job_state(matched_keys)
        queue_facade.sync_active_queue_uids()
        await before.discard_removed_subtitles(removed)
        rev = facade._bot.queue_version
        q_snap = dict(facade._bot.queue)
    reconcile_prefetch_with_queue(q_snap)
    return {
        "ok": True,
        "dry_run": False,
        "removed": len(matched_keys),
        "matched_count": len(matched_keys),
        "revision": rev,
    }


async def pause_after_current_action(data: dict[str, facade.Any]) -> dict[str, facade.Any]:
    """Validate and toggle Pause After Current Job via shared startup.after helper."""
    from bot.startup.after import set_pause_after_current

    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        raise facade.APIError("enabled must be a boolean", 400)
    return await set_pause_after_current(enabled)
