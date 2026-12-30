from __future__ import annotations

from typing import Any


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


def lookup_active_queue_uid(uid: str, queue: dict, meta_map: dict, active_uids: dict) -> Any:
    """Find an exact UID in the live queue; repair incomplete/stale index entries.

    The index has one representative per UID. Removing that representative,
    restoring rows, or forcing a duplicate can leave another live row without
    an index entry. Never admit a duplicate solely because the cache missed.
    Call under queue_lock; a valid hit remains O(1).
    """
    if not isinstance(uid, str) or not uid.strip():
        return None
    uid = uid.strip()

    def matches(qid):
        meta = meta_map.get(qid)
        return isinstance(meta, dict) and str(meta.get("file_unique_id") or "").strip() == uid

    cached = active_uids.get(uid)
    if cached is not None:
        try:
            if cached in queue and matches(cached):
                return cached
        except TypeError:
            # A malformed cached queue ID is never authoritative.
            pass
        active_uids.pop(uid, None)

    for qid in queue:
        if matches(qid):
            active_uids[uid] = qid
            return qid
    return None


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
        import time
        meta = dict(facade._bot.queue_meta.get(qid) or {})
        meta.setdefault("enqueued_at", time.time())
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
