"""Implementation for api queue view."""

from __future__ import annotations

from . import api as facade


def _queue_source_host(uri):
    """Display a DNS-style site label, not an address, path or credential."""
    if not isinstance(uri, str) or len(uri) > 16384:
        return None
    try:
        parsed = facade.urlsplit(uri.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return None
    host = host.removeprefix("www.")
    labels = host.split(".")
    if (
        len(host) > 253 or len(labels) < 2
        or not any(ch.isalpha() for ch in labels[-1])
        or not all(facade.re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
    ):
        return None
    return host


def _queue_source_view(value, meta):
    """Identify the persisted queue source without opening or resolving it."""
    options = value[2] if len(value) > 2 and isinstance(value[2], (list, tuple)) else ()
    mode = options[2] if len(options) > 2 and isinstance(options[2], (list, tuple)) else ()
    backend = mode[0].strip().lower() if mode and isinstance(mode[0], str) else ""
    source = options[4] if len(options) > 4 and isinstance(options[4], (list, tuple)) else ()
    uri = source[1] if len(source) > 1 and isinstance(source[1], str) else ""
    if backend in ("tg", "telegram"):
        return {"source_kind": "telegram", "source_host": None}
    link = uri.strip().lower()
    if link.startswith(("https://", "http://")):
        # A previously recorded canonical website URL can identify the site
        # rather than an opaque delivery CDN. Never expose that URL itself.
        canonical = facade._queue_source_host(meta.get("yt_url")) if backend == "yt-dlp" else None
        return {"source_kind": "website", "source_host": canonical or facade._queue_source_host(uri)}
    if link.startswith("magnet:"):
        return {"source_kind": "torrent", "source_host": None}
    return {"source_kind": "unknown", "source_host": None}


def _queue_item_view(position, qid, value, protected, stages, cached_bytes=None):
    meta = facade._bot.queue_meta.get(qid)
    if not isinstance(meta, dict):
        meta = {}
    from bot.workers.uploaders.receipts import needs_reconciliation

    from .queue_bulk import is_hdr_queue_item

    return {
        "hdr": is_hdr_queue_item(value, meta),
        "position": position,
        "delivery_unconfirmed": needs_reconciliation(meta),
        **facade._queue_source_view(value, meta),
        "target_size": meta.get("target_size"),
        "spoiler": meta.get("spoiler"),
        "video_cover_mode": meta.get("video_cover_mode"),
        "telegram_caption_above_media": meta.get("telegram_caption_above_media"),
        "caption_template": meta.get("caption_template"),
        "delivery_chat_id": meta.get("delivery_chat_id"),
        "audio_map": meta.get("audio_map"),
        "sub_map": meta.get("sub_map"),
        "subtitle_mode": meta.get("subtitle_mode"),
        "auto_sub_mode": meta.get("auto_sub_mode"),
        "auto_sub_profile": meta.get("auto_sub_profile"),
        "rename": value[2][3]
        if len(value) > 2 and isinstance(value[2], (list, tuple)) and len(value[2]) > 3
        else meta.get("rename"),
        "id": facade.identity(qid),
        "name": value[0],
        "active": qid in protected,
        "stage": stages.get(qid, "reserved" if qid in protected else "queued"),
        "preset": meta.get("preset"),
        "priority": meta.get("priority", 1),
        "size_bytes": facade.queue_item_size_bytes(meta) or None,
        "cached_bytes": cached_bytes,
        "media_seconds": facade._coerce_nonneg_float(meta.get("media_seconds")) or None,
        "category": meta.get("category"),
        "target_size_label": meta.get("target_size_label"),
        "codec": meta.get("vcodec") or meta.get("codec"),
        "height": facade._coerce_nonneg_int(meta.get("height")) or None,
        "ladder": list(meta["ladder"])
        if isinstance(meta.get("ladder"), list)
        else None,
    }


async def inspect_queue_job(query):
    from bot.utils.analytics_utils import queue_job_preflight
    from bot.utils.media_profile import (
        build_media_inspection,
        build_queue_meta_inspection,
    )

    job_id = str(query.get("id") or "").strip()
    if not job_id:
        raise facade.APIError("Job id is required", 400)

    async with facade.queue_lock:
        found = next(
            ((k, v) for k, v in facade._bot.queue.items() if facade.identity(k) == job_id),
            None,
        )
        if found is None:
            raise facade.APIError("Queue job not found", 404)
        qid, entry = found
        name = str(entry[0]) if isinstance(entry, (list, tuple)) and entry else "media"
        meta = dict(facade._bot.queue_meta.get(qid) or {})
        basename = facade.os.path.basename(name)

        def name_is_ambiguous():
            return any(
                other_id != qid and isinstance(other, (list, tuple)) and other
                and facade.os.path.basename(str(other[0])) == basename
                for other_id, other in facade._bot.queue.items()
            )

        ambiguous_name = name_is_ambiguous()

    active_pre = await facade.asyncio.to_thread(facade.ops.active_preset_info)
    preset_name = meta.get("preset") or active_pre["name"]
    preset_summary = active_pre["summary"]
    if preset_name:
        p_entry = await facade.asyncio.to_thread(facade.preset_utils.get_preset, preset_name)
        if p_entry:
            preset_summary = p_entry["summary"]

    local_path = None
    running = facade.job_control.active
    running_job = getattr(running, "job", None)
    owned_id = (
        str(getattr(running_job, "_id", "") or "")
        if getattr(running_job, "queue_id", None) == qid else ""
    )
    # Prefer an exact queue/encoder owner over a display filename: a batch
    # may rename the staged file, and two queued videos may share a basename.
    for enc in facade.get_all_active_encoders():
        in_f = getattr(enc, "_input_file", None)
        if not in_f:
            continue
        if owned_id and getattr(enc, "enc_id", None) == owned_id:
            if await facade.asyncio.to_thread(facade.os.path.isfile, str(in_f)):
                if facade.job_control.active is running and getattr(enc, "_input_file", None) == in_f:
                    local_path = str(in_f)
                    break
                ambiguous_name = True
        elif facade.os.path.basename(str(in_f)) == basename:
            # The staged name can refer to a different or unknown owner.
            ambiguous_name = True

    cached_source = None
    if local_path is None:
        # A verified queue receipt is stronger evidence than a basename, even
        # when several queued videos share a filename.
        cached_source = await facade.asyncio.to_thread(facade.dashboard_ready_file, qid)
        if cached_source is not None:
            async with facade.queue_lock:
                if facade._bot.queue.get(qid) is entry:
                    local_path = cached_source[0]
                else:
                    cached_source = None

    if local_path is None and not ambiguous_name:
        try:
            cand = await facade.asyncio.to_thread(facade.os_utils.safe_join_under, "downloads", name)
            if cand and await facade.asyncio.to_thread(facade.os.path.isfile, cand):
                # Preset lookup and the file check yielded to the queue worker;
                # the original name-based candidate could now be ambiguous.
                async with facade.queue_lock:
                    current_entry = facade._bot.queue.get(qid)
                    if (
                        current_entry is entry and current_entry
                        and str(current_entry[0]) == name and not name_is_ambiguous()
                    ):
                        local_path = cand
        except (OSError, ValueError):
            local_path = None

    async def source_unchanged(before):
        if cached_source is None:
            return await facade.asyncio.to_thread(facade.media._file_fingerprint, local_path) == before
        current = await facade.asyncio.to_thread(facade.dashboard_ready_file, qid)
        if (
            current is None or current[:2] != cached_source[:2]
            or current[2] is not cached_source[2]
        ):
            return False
        async with facade.queue_lock:
            return facade._bot.queue.get(qid) is entry

    probed = False
    if local_path:
        before = cached_source[1] if cached_source is not None else await facade.asyncio.to_thread(facade.media._file_fingerprint, local_path)
        if before is not None:
            try:
                inspection = await build_media_inspection(local_path, filename=name)
            except (OSError, ValueError, RuntimeError, TimeoutError):
                # A queue worker may consume or replace the source while
                # FFprobe is running. Keep real errors on a stable file visible.
                if await source_unchanged(before):
                    raise
            else:
                probed = await source_unchanged(before)
    if not probed:
        inspection = await facade.asyncio.to_thread(
            build_queue_meta_inspection,
            name,
            meta,
            preset_name=preset_name,
            preset_summary=preset_summary,
        )

    preflight_meta = dict(meta)
    if probed:
        preflight_meta.update(
            media_seconds=inspection.get("duration"),
            size_bytes=inspection.get("size_bytes"),
            height=(inspection.get("video") or {}).get("height"),
        )
    preflight = await facade.asyncio.to_thread(queue_job_preflight, preflight_meta, preset_name)
    return {
        "ok": True,
        "preflight": preflight,
        "id": job_id,
        "name": name,
        "probed": probed,
        "preset": preset_name,
        "preset_summary": preset_summary,
        "ladder": list(meta["ladder"]) if isinstance(meta.get("ladder"), list) else None,
        "inspection": inspection,
    }


def recovery_stage(key, meta, default, now):
    if meta.get("subtitle_missing"):
        return "needs_subtitle"
    if meta.get("host_paused"):
        return "paused"
    quarantine = getattr(facade._bot, "quarantine", None)
    if quarantine and quarantine.get(facade.quarantine_utils.key(key), {}).get("held"):
        return "held"
    retry = meta.get("retry")
    if isinstance(retry, dict):
        eligible = retry.get("eligible_at")
        if type(eligible) in (int, float) and eligible > now:
            return "retrying"
    return default


def _queue_window(query, protected, stages, cached):
    """Project only requested rows, retaining absolute worker positions for actions."""
    from bot.utils.queue_scheduler import job_host, mode

    from .queue_bulk import QueueFilter

    try:
        page = max(1, int(query.get("page", 1)))
        size = min(250, max(1, int(query.get("page_size", 50))))
    except (ValueError, TypeError):
        raise facade.web.HTTPBadRequest(reason="Invalid queue page") from None
    queue_filter = QueueFilter(query)
    target = query.get("id")
    anchor = query.get("anchor")
    rows, hosts = [], set()
    block, block_page, block_end = [], 1, size
    total = 0
    movable = idle = 0
    recovery_counts = {"needs_subtitle": 0, "held": 0, "retrying": 0}
    now = facade.time.time()
    retry_deadline = None
    for pos, (key, entry) in enumerate(facade._bot.queue.items(), 1):
        meta = facade._bot.queue_meta.get(key)
        if not isinstance(meta, dict):
            meta = {}
        stage = stages.get(key)
        if stage is None:
            stage = recovery_stage(key, meta, "reserved" if key in protected else "queued", now)
        if stage in recovery_counts:
            recovery_counts[stage] += 1
        if stage == "retrying" and isinstance(retry := meta.get("retry"), dict):
            eligible = facade._coerce_nonneg_float(retry.get("eligible_at"))
            if eligible > now and (retry_deadline is None or eligible < retry_deadline):
                retry_deadline = eligible
        if key in protected:
            movable = pos
        else:
            idle += 1
        host = job_host(entry, meta) if len(hosts) < 256 or queue_filter.host else ""
        if host and len(hosts) < 256:
            hosts.add(host)
        if target and facade.identity(key) != target:
            continue
        if not queue_filter.matches(entry, meta, stage, host=host):
            continue
        total += 1
        if total > block_end:
            block = []
            block_page += 1
            block_end += size
        if anchor and facade.identity(key) == anchor:
            page = block_page
        # Keep the current block for an anchor or a clamped final page.
        if anchor or block_page <= page:
            block.append((pos, key, entry, stage))
        if block_page == page:
            rows = block
    last_page = max(1, (total + size - 1) // size)
    if page > last_page:
        page = last_page
        rows = block
    result = {
        "page": page, "page_size": size, "total": total, "hosts": sorted(hosts),
        "idle_count": idle, "movable_start": movable, "queue_total": len(facade._bot.queue),
        "scheduler": mode(facade._bot), "recovery_counts": recovery_counts,
    }
    if retry_deadline is not None:
        result["_retry_deadline"] = retry_deadline
    result["items"] = [
        _queue_item_view(pos, key, entry, protected, {key: stage}, cached.get(key))
        for pos, key, entry, stage in rows
    ]
    return result
