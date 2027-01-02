"""Implementation for intake urls."""

from __future__ import annotations

from . import intake as facade


async def enqueue_direct_url(
    data: dict[str, facade.Any],
    *,
    identity_fn,
    save_fn,
) -> dict[str, facade.Any]:
    """Validate and enqueue a direct HTTP(S) media URL or lazy yt-dlp collection into `_bot.queue`."""
    from bot.utils import media_registry
    from bot.utils.ytdlp_utils import configured_url_dedup_scope

    allow_duplicate, expand_collections = facade._intake_flags(data)
    scope = configured_url_dedup_scope()
    clean_url = await facade.resolve_and_validate_public_http_url(data.get("url"), fail_closed_on_dns_error=True)

    explicit_yt = "yt" in data
    if explicit_yt and type(data.get("yt")) is not bool:
        raise facade.APIError("Invalid extractor option")
    yt_quality: str | int | None = None
    detected_cd: str | None = None
    if explicit_yt:
        yt_enabled = bool(data.get("yt"))
        detected_mode = "ytdlp" if yt_enabled else "direct"
    else:
        detected = await facade.detect_url_intake_mode(clean_url)
        yt_enabled = bool(detected["yt"])
        detected_mode = str(detected["mode"])
        detected_cd = detected.get("content_disposition") or None
    if yt_enabled:
        from bot.utils.ytdlp_utils import validate

        raw_quality = data.get("quality")
        if raw_quality is None and not explicit_yt:
            raw_quality = "best"
        try:
            clean_url, yt_quality = await validate(clean_url, raw_quality)
        except ValueError as exc:
            raise facade.APIError(str(exc)) from exc
    raw_preset = data.get("preset")
    if raw_preset is not None and not isinstance(raw_preset, str):
        raise facade.APIError("Preset must be a string", 400)
    resolved_preset = ""
    wanted_preset = (raw_preset or "").strip()
    if wanted_preset:
        available = await facade.asyncio.to_thread(facade.preset_utils.load_presets)
        low = wanted_preset.lower()
        if low not in available:
            raise facade.APIError(f"Unknown preset {wanted_preset!r}", 400)
        resolved_preset = low

    ladder_heights = None
    if data.get("ladder"):
        from bot.workers.auto.transcode_ladder import parse_ladder_heights
        spec = data["ladder"]
        if isinstance(spec, list):
            spec = ",".join(map(str, spec))
        if not isinstance(spec, str):
            raise facade.APIError("Invalid ladder")
        ladder_heights = list(parse_ladder_heights(spec))
    target_bytes = target_label = None
    if data.get("target_size"):
        from bot.utils.target_size import parse_target_size_spec
        target_bytes, target_label = parse_target_size_spec(str(data["target_size"]))

    explicit_fields = [key for key in ("preset", "target") if data.get(key if key == "preset" else "target_size")]
    owner_id = facade._primary_owner_id()

    if yt_enabled:
        from bot.utils.ytdlp_utils import (
            extract_collection,
            looks_like_collection_url,
            partition_duplicates,
        )
        max_items, start, end, order = facade._parse_optional_collection_args(data)
        want_collection = bool(
            expand_collections
            or data.get("collection")
            or max_items is not None
            or start is not None
            or end is not None
            or looks_like_collection_url(clean_url)
        )
        if want_collection:
            try:
                extracted = await extract_collection(
                    clean_url,
                    max_items=max_items,
                    start=start,
                    end=end,
                    order=order,
                )
            except (ValueError, RuntimeError, TimeoutError) as exc:
                raw_status = getattr(exc, "http_status", None)
                if type(raw_status) is not int:
                    raw_status = getattr(exc, "status", None)
                http_status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
                evidence_hint = str(getattr(exc, "evidence_code", "") or getattr(exc, "evidence_hint", "") or "")
                classified = media_registry.classify_media_error(
                    str(exc), http_status=http_status, evidence_hint=evidence_hint
                )
                status = 504 if isinstance(exc, TimeoutError) else 400
                raise facade.APIError(classified["summary"], status) from exc
            force_name = facade._sanitize_optional_rename(data.get("rename")) if len(extracted["items"]) == 1 else None
            seen_ids, hist_records = (
                ({}, ()) if (allow_duplicate or scope == "queue_only") else facade._history_dedup_inputs()
            )
            v_val = facade.bot_utils.get_v()
            f_val = await facade.asyncio.to_thread(facade.bot_utils.get_f)
            added_ids: list[str] = []
            added_names: list[str] = []
            async with facade.queue_lock:
                fresh, skipped = (extracted["items"], []) if allow_duplicate else partition_duplicates(
                    extracted["items"], facade._bot.queue, facade._bot.queue_meta, seen_ids, hist_records, scope=scope,
                )
                if not fresh:
                    return {
                        "ok": True,
                        "collection": True,
                        "detected_mode": extracted["kind"],
                        "extractor": extracted.get("extractor") or "",
                        "kind": extracted["kind"],
                        "title": extracted["title"],
                        "enqueued": 0,
                        "duplicates_skipped": len(skipped),
                        "total_discovered": extracted["total_discovered"],
                        "selected": extracted.get("selected", len(extracted["items"])),
                        "truncated": extracted["truncated"],
                        "revision": facade._bot.queue_version,
                        "ids": [],
                        "name": None,
                        "preset": resolved_preset or None,
                    }
                existing_names = {
                    str(item[0]) for item in facade._bot.queue.values() if isinstance(item, (list, tuple)) and item
                }
                suffix_counters: dict[tuple[str, str, int], int] = {}
                before = facade.QueueSnapshot()
                stamp = int(facade.time.time() * 1000)
                staged_normal: list[tuple[facade.Any, list[facade.Any]]] = []
                for idx, item in enumerate(fresh):
                    if force_name and len(fresh) == 1:
                        item_name = force_name
                        item_provisional = False
                    else:
                        item_name, item_provisional = facade._derive_url_filename_with_flag(
                            item["url"],
                            known_title=item.get("title"),
                            ext=".mkv",
                            existing_names=existing_names,
                            prefer_direct_leaf=False,
                            suffix_counters=suffix_counters,
                        )
                    existing_names.add(item_name)
                    qid = (owner_id, f"web_{stamp}_{idx}_{facade.secrets.token_hex(4)}")
                    while qid in facade._bot.queue or qid in facade._bot.queue_meta:
                        qid = (owner_id, f"web_{stamp}_{idx}_{facade.secrets.token_hex(5)}")
                    entry = [
                        item_name,
                        (owner_id, None),
                        (
                            v_val,
                            f_val,
                            ("yt-dlp", "None"),
                            force_name if (force_name and len(fresh) == 1) else None,
                            (True, item["url"]),
                        ),
                    ]
                    meta: dict[str, facade.Any] = {
                        "source": "web",
                        "priority": 1,
                        "source_chat_id": owner_id,
                        "yt_height": yt_quality,
                        "yt_url": item["canonical_url"],
                        "file_unique_id": item["canonical_id"],
                        "explicit_fields": list(explicit_fields),
                    }
                    if allow_duplicate:
                        meta["force_dup"] = True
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
                    if item.get("duration"):
                        meta["media_seconds"] = float(item["duration"])
                    if extracted.get("title") and extracted["kind"] != "single":
                        meta["yt_collection"] = extracted["title"]
                    if resolved_preset:
                        meta["preset"] = resolved_preset
                    if ladder_heights:
                        meta["ladder"] = list(ladder_heights)
                    if target_bytes is not None:
                        meta["target_size_bytes"] = target_bytes
                        meta["target_size_label"] = target_label
                    facade._bot.queue_meta[qid] = meta
                    staged_normal.append((qid, entry))
                    added_ids.append(identity_fn(qid))
                    added_names.append(item_name)
                from bot.workers.handlers import queue as queue_facade
                from bot.workers.handlers.queue_enqueue import _batch_insert_queue_items

                _batch_insert_queue_items(facade._bot.queue, {1: staged_normal}, facade._bot.queue_meta, queue_facade)
                facade.bump_queue_version()
                if not await before.persist(save_fn):
                    raise facade.web.HTTPServiceUnavailable()
                rev = facade._bot.queue_version
            return {
                "ok": True,
                "collection": extracted["kind"] != "single" or len(added_ids) > 1,
                "detected_mode": extracted["kind"],
                "extractor": extracted.get("extractor") or "",
                "kind": extracted["kind"],
                "title": extracted["title"],
                "enqueued": len(added_ids),
                "duplicates_skipped": len(skipped),
                "total_discovered": extracted["total_discovered"],
                "selected": extracted.get("selected", len(extracted["items"])),
                "truncated": extracted["truncated"],
                "ids": added_ids,
                "id": added_ids[0],
                "revision": rev,
                "name": added_names[0] if len(added_names) == 1 else f"{len(added_names)} videos",
                "preset": resolved_preset or None,
            }

    force_name = facade._sanitize_optional_rename(data.get("rename"))
    if force_name:
        name = force_name
        name_is_provisional = False
    else:
        name, name_is_provisional = facade._derive_url_filename_with_flag(
            clean_url,
            content_disposition=detected_cd,
            ext=".mkv",
            prefer_direct_leaf=(yt_quality is None),
        )
    qid = (owner_id, f"web_{int(facade.time.time() * 1000)}_{facade.secrets.token_hex(3)}")

    entry = [
        name,
        (owner_id, None),
        (
            facade.bot_utils.get_v(),
            await facade.asyncio.to_thread(facade.bot_utils.get_f),
            ("yt-dlp" if yt_quality is not None else "aria2", "None"),
            force_name,
            (True, clean_url),
        ),
    ]

    from bot.utils.ytdlp_utils import (
        collect_existing_dedup_keys,
        dedup_url_key,
        entry_dedup_keys,
        normalize_media_url,
    )

    is_http_url = str(clean_url).lower().startswith(("http://", "https://"))
    url_uid = dedup_url_key(clean_url) if is_http_url else ""

    meta = {
        "source": "web",
        "priority": 1,
        "source_chat_id": owner_id,
    }
    if url_uid:
        meta["file_unique_id"] = url_uid
    if allow_duplicate:
        meta["force_dup"] = True
    if name_is_provisional and not force_name:
        meta["name_provisional"] = True
    if yt_quality is not None:
        meta["yt_height"] = yt_quality
        meta["yt_url"] = normalize_media_url(clean_url)
    if resolved_preset:
        meta["preset"] = resolved_preset
    if ladder_heights:
        meta["ladder"] = list(ladder_heights)
    if target_bytes is not None:
        meta["target_size_bytes"], meta["target_size_label"] = target_bytes, target_label
    meta["explicit_fields"] = explicit_fields

    seen_ids: dict[str, facade.Any] = {}
    hist_records: tuple[dict[str, facade.Any], ...] = ()
    if not allow_duplicate and url_uid:
        seen_ids, hist_records = facade._history_dedup_inputs()

    async with facade.queue_lock:
        if not allow_duplicate and url_uid:
            existing_keys = collect_existing_dedup_keys(
                queue=facade._bot.queue,
                queue_meta=facade._bot.queue_meta,
                history_seen=seen_ids,
                history_records=hist_records,
                scope=scope,
            )
            cand_keys = entry_dedup_keys(
                {"url": clean_url, "webpage_url": clean_url, "file_unique_id": url_uid}
            )
            if cand_keys & existing_keys:
                return {
                    "ok": True,
                    "duplicate": True,
                    "enqueued": 0,
                    "duplicates_skipped": 1,
                    "detected_mode": detected_mode,
                    "revision": facade._bot.queue_version,
                    "name": None,
                    "message": "Duplicate URL skipped (already in queue or history).",
                }
        if force_name is None:
            existing_names = {
                item[0] for item in facade._bot.queue.values() if isinstance(item, (list, tuple)) and item
            }
            if name in existing_names:
                from bot.utils import media_naming

                stem, ext = facade.posixpath.splitext(name)
                name = media_naming.disambiguate_filename(stem, ext or ".mkv", existing_names)
                entry[0] = name
        before = facade.QueueSnapshot()
        facade._insert_normal_job(qid, entry, meta)
        if not await before.persist(save_fn):
            raise facade.web.HTTPServiceUnavailable()

        rev = facade._bot.queue_version

    return {
        "ok": True,
        "detected_mode": detected_mode,
        "id": identity_fn(qid),
        "revision": rev,
        "name": name,
        "preset": resolved_preset or None,
    }


async def enqueue_bulk_urls(
    data: dict[str, facade.Any],
    *,
    identity_fn,
    save_fn,
) -> dict[str, facade.Any]:
    """Queue independently classified single URLs atomically; optionally expand collections."""
    import math

    from bot.utils import media_registry
    from bot.utils.ytdlp_utils import (
        DEFAULT_MAX_PLAYLIST_ITEMS,
        MAX_PLAYLIST_ITEMS_LIMIT,
        canonical_item_id,
        collect_existing_dedup_keys,
        configured_url_dedup_scope,
        dedup_url_key,
        entry_dedup_keys,
        extract_collection,
        normalize_media_url,
    )

    allow_duplicate, expand_collections = facade._intake_flags(data)
    scope = configured_url_dedup_scope()
    raw_urls = data.get("urls")
    if isinstance(raw_urls, str):
        raw_lines = raw_urls.splitlines()
    elif isinstance(raw_urls, list):
        if not all(isinstance(item, str) for item in raw_urls):
            raise facade.APIError("urls must be a list of strings or newline-separated text", 400)
        raw_lines = []
        for item in raw_urls:
            raw_lines.extend(item.splitlines())
    else:
        raise facade.APIError("urls must be a list of strings or newline-separated text", 400)

    cleaned_lines: list[tuple[int, str]] = []
    for line_index, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cleaned_lines.append((line_index, stripped))

    if len(cleaned_lines) > facade.MAX_BULK_URLS:
        raise facade.APIError(f"Maximum {facade.MAX_BULK_URLS} URLs per bulk request", 400)

    if not cleaned_lines:
        return {
            "ok": True,
            "total_submitted": 0,
            "enqueued": 0,
            "duplicates_skipped": 0,
            "collections_expanded": 0,
            "invalid_count": 0,
            "errors": [],
            "review_count": 0,
            "review": [],
            "revision": facade._bot.queue_version,
        }

    max_items_arg, _start_arg, _end_arg, _order_arg = facade._parse_optional_collection_args(
        {"limit": data.get("limit")} if data.get("limit") is not None else {}
    )
    if (
        expand_collections
        and max_items_arg is not None
        and not 1 <= max_items_arg <= MAX_PLAYLIST_ITEMS_LIMIT
    ):
        raise facade.APIError(f"Item limit must be between 1 and {MAX_PLAYLIST_ITEMS_LIMIT}", 400)
    base_per_collection_cap = (
        max_items_arg if max_items_arg is not None else DEFAULT_MAX_PLAYLIST_ITEMS
    )

    raw_preset = data.get("preset")
    if raw_preset is not None and not isinstance(raw_preset, str):
        raise facade.APIError("Preset must be a string", 400)
    resolved_preset = ""
    wanted_preset = (raw_preset or "").strip()
    if wanted_preset:
        available = await facade.asyncio.to_thread(facade.preset_utils.load_presets)
        low = wanted_preset.lower()
        if low not in available:
            raise facade.APIError(f"Unknown preset {wanted_preset!r}", 400)
        resolved_preset = low

    explicit_fields = ["preset"] if resolved_preset else []
    owner_id = facade._primary_owner_id()
    errors: list[dict[str, facade.Any]] = []
    review: list[dict[str, facade.Any]] = []
    candidates: list[dict[str, facade.Any]] = []
    collections_seen = 0
    collections_expanded = 0
    expanded_items_used = 0

    for index, (line_index, raw_url) in enumerate(cleaned_lines):
        try:
            validated = await facade.resolve_and_validate_public_http_url(
                raw_url, fail_closed_on_dns_error=True
            )
            clean_url = media_registry.normalize_url_scheme(validated)
            detected = await facade.detect_url_intake_mode(clean_url, probe_network=False)
            mode = detected.get("mode")
            if detected.get("reason") == "default_direct":
                # Unknown URLs cannot be identified from their path alone without
                # a network probe. Keep them out of the queue even when expanding.
                review.append({
                    "index": index,
                    "mode": "unknown",
                    "reason": "URL type unverified; inspect individually",
                })
                continue
            if mode == "collection":
                if not expand_collections:
                    review.append({
                        "index": index,
                        "mode": "collection",
                        "reason": "Collection requires individual review",
                    })
                    continue
                remaining_budget = facade.MAX_BULK_EXPANDED_ITEMS - expanded_items_used
                if collections_seen >= facade.MAX_BULK_COLLECTIONS or remaining_budget <= 0:
                    review.append({
                        "index": index,
                        "mode": "collection",
                        "reason": (
                            "Bulk collection expansion cap reached; "
                            "enqueue remaining collections separately"
                        ),
                    })
                    continue
                collections_seen += 1
                fetch_cap = min(base_per_collection_cap, remaining_budget)
                try:
                    extracted = await extract_collection(clean_url, max_items=fetch_cap)
                except (ValueError, RuntimeError, TimeoutError, OSError) as exc:
                    err_msg = str(exc) or (
                        "Collection expansion timed out"
                        if isinstance(exc, TimeoutError)
                        else "Collection expansion failed"
                    )
                    raw_status = getattr(exc, "http_status", None)
                    if type(raw_status) is not int:
                        raw_status = getattr(exc, "status", None)
                    http_status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
                    evidence_hint = str(getattr(exc, "evidence_code", "") or getattr(exc, "evidence_hint", "") or "")
                    classified = media_registry.classify_media_error(
                        err_msg, http_status=http_status, evidence_hint=evidence_hint
                    )
                    errors.append({
                        "index": index,
                        "url": raw_url[:200],
                        "reason": classified["summary"][:200] or "Collection expansion failed",
                    })
                    continue
                raw_items = list(extracted.get("items") or [])[:remaining_budget]
                collection_title = str(extracted.get("title") or "").strip()[:200]
                collection_kind = str(extracted.get("kind") or "playlist")
                collection_quality = detected.get("quality") or "best"
                collection_entries: list[dict[str, facade.Any]] = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    raw_item_url = media_registry.normalize_url_scheme(
                        str(item.get("url") or "").strip()
                    )
                    if not raw_item_url:
                        continue
                    try:
                        validated_item_url = facade.validate_public_http_url(raw_item_url)
                    except (ValueError, facade.APIError):
                        continue
                    norm_item_url = normalize_media_url(validated_item_url)
                    cid = str(item.get("canonical_id") or "").strip() or canonical_item_id(
                        {
                            **item,
                            "url": validated_item_url,
                            "canonical_url": norm_item_url,
                        }
                    )
                    collection_entries.append({
                        "is_collection_item": True,
                        "url": validated_item_url,
                        "canonical_url": norm_item_url,
                        "canonical_id": cid,
                        "item": item,
                        "yt_quality": collection_quality,
                        "collection_title": collection_title,
                        "collection_kind": collection_kind,
                    })
                if not collection_entries:
                    errors.append({
                        "index": index,
                        "url": raw_url[:200],
                        "reason": "No playable public video URLs found at this link.",
                    })
                    continue
                if extracted.get("truncated") or len(extracted.get("items") or ()) > remaining_budget:
                    selected = len(collection_entries)
                    explicit = max_items_arg is not None and fetch_cap == max_items_arg
                    review.append({
                        "index": index,
                        "line_index": line_index,
                        "mode": "collection",
                        "partial": True,
                        "selected": selected,
                        "partial_reason": "explicit_limit" if explicit else "budget",
                        "remaining": extracted.get("remaining") or {"start": selected + 1, "end": None},
                        "reason": f"Selected {selected} collection items. Review the remaining range.",
                    })
                expanded_items_used += len(collection_entries)
                collections_expanded += 1
                candidates.extend(collection_entries)
                continue
            url_uid = dedup_url_key(clean_url)
            candidates.append({
                "is_collection_item": False,
                "url": clean_url,
                "detected": detected,
                "url_uid": url_uid,
            })
        except facade.APIError as exc:
            errors.append({"index": index, "url": raw_url[:200], "reason": exc.message[:200]})
        except Exception as exc:  # noqa: BLE001
            errors.append({"index": index, "url": raw_url[:200], "reason": str(exc)[:200] or "Invalid URL"})

    seen_ids: dict[str, facade.Any] = {}
    hist_records: tuple[dict[str, facade.Any], ...] = ()
    if not allow_duplicate and candidates:
        seen_ids, hist_records = facade._history_dedup_inputs()

    enqueued = 0
    duplicates_skipped = 0
    added_ids: list[str] = []
    rev = facade._bot.queue_version

    if candidates:
        v_val = facade.bot_utils.get_v()
        f_val = await facade.asyncio.to_thread(facade.bot_utils.get_f)
        async with facade.queue_lock:
            existing_keys = (
                set()
                if allow_duplicate
                else collect_existing_dedup_keys(
                    queue=facade._bot.queue,
                    queue_meta=facade._bot.queue_meta,
                    history_seen=seen_ids,
                    history_records=hist_records,
                    scope=scope,
                )
            )
            batch_seen: set[str] = set()
            existing_names = {
                str(item[0])
                for item in facade._bot.queue.values()
                if isinstance(item, (list, tuple)) and item
            }
            suffix_counters: dict[tuple[str, str, int], int] = {}
            staged_normal: list[tuple[facade.Any, list[facade.Any]]] = []
            staged_meta: dict[facade.Any, dict[str, facade.Any]] = {}
            stamp = int(facade.time.time() * 1000)

            for idx, cand in enumerate(candidates):
                if cand["is_collection_item"]:
                    item = cand["item"]
                    item_url = cand["url"]
                    norm_item_url = cand["canonical_url"]
                    cid = cand["canonical_id"]
                    cand_keys = entry_dedup_keys(
                        {
                            "url": item_url,
                            "canonical_url": norm_item_url,
                            "id": item.get("id") or "",
                            "extractor": item.get("extractor") or "",
                            "file_unique_id": cid,
                        }
                    )
                    if not allow_duplicate and cand_keys and (
                        (cand_keys & existing_keys) or (cand_keys & batch_seen)
                    ):
                        duplicates_skipped += 1
                        continue
                    if cand_keys:
                        batch_seen.update(cand_keys)

                    name, item_provisional = facade._derive_url_filename_with_flag(
                        item_url,
                        known_title=item.get("title"),
                        ext=".mkv",
                        existing_names=existing_names,
                        suffix_counters=suffix_counters,
                        prefer_direct_leaf=False,
                    )
                    existing_names.add(name)

                    qid = (owner_id, f"web_{stamp}_{idx}_{facade.secrets.token_hex(4)}")
                    while qid in facade._bot.queue or qid in facade._bot.queue_meta or qid in staged_meta:
                        qid = (owner_id, f"web_{stamp}_{idx}_{facade.secrets.token_hex(5)}")

                    entry = [
                        name,
                        (owner_id, None),
                        (
                            v_val,
                            f_val,
                            ("yt-dlp", "None"),
                            None,
                            (True, item_url),
                        ),
                    ]
                    meta: dict[str, facade.Any] = {
                        "source": "web",
                        "priority": 1,
                        "source_chat_id": owner_id,
                        "yt_height": cand["yt_quality"],
                        "yt_url": norm_item_url,
                        "file_unique_id": cid,
                        "explicit_fields": list(explicit_fields),
                    }
                    if item_provisional:
                        meta["name_provisional"] = True
                    if allow_duplicate:
                        meta["force_dup"] = True
                    if item.get("id"):
                        meta["yt_id"] = item["id"]
                    if item.get("extractor"):
                        meta["yt_extractor"] = item["extractor"]
                    if item.get("title"):
                        meta["yt_title"] = item["title"]
                    if item.get("uploader"):
                        meta["yt_uploader"] = item["uploader"]
                    dur = item.get("duration")
                    if (
                        isinstance(dur, (int, float))
                        and not isinstance(dur, bool)
                        and math.isfinite(dur)
                        and dur > 0
                    ):
                        meta["media_seconds"] = float(dur)
                    if cand["collection_title"] and cand["collection_kind"] != "single":
                        meta["yt_collection"] = cand["collection_title"]
                    if resolved_preset:
                        meta["preset"] = resolved_preset
                else:
                    clean_url = cand["url"]
                    detected = cand["detected"]
                    url_uid = cand["url_uid"]
                    cand_keys = entry_dedup_keys(
                        {"url": clean_url, "webpage_url": clean_url, "file_unique_id": url_uid}
                    )
                    if not allow_duplicate and url_uid and (
                        (cand_keys & existing_keys) or (cand_keys & batch_seen)
                    ):
                        duplicates_skipped += 1
                        continue
                    if url_uid:
                        batch_seen.update(cand_keys)

                    yt_enabled = bool(detected.get("yt"))
                    name, name_is_provisional = facade._derive_url_filename_with_flag(
                        clean_url,
                        ext=".mkv",
                        existing_names=existing_names,
                        suffix_counters=suffix_counters,
                        prefer_direct_leaf=not yt_enabled,
                    )
                    existing_names.add(name)

                    qid = (owner_id, f"web_{stamp}_{idx}_{facade.secrets.token_hex(4)}")
                    while qid in facade._bot.queue or qid in facade._bot.queue_meta or qid in staged_meta:
                        qid = (owner_id, f"web_{stamp}_{idx}_{facade.secrets.token_hex(5)}")

                    entry = [
                        name,
                        (owner_id, None),
                        (
                            v_val,
                            f_val,
                            ("yt-dlp" if yt_enabled else "aria2", "None"),
                            None,
                            (True, clean_url),
                        ),
                    ]
                    meta = {
                        "source": "web",
                        "priority": 1,
                        "source_chat_id": owner_id,
                        "explicit_fields": list(explicit_fields),
                    }
                    if name_is_provisional:
                        meta["name_provisional"] = True
                    if url_uid:
                        meta["file_unique_id"] = url_uid
                    if allow_duplicate:
                        meta["force_dup"] = True
                    if yt_enabled:
                        meta["yt_height"] = detected.get("quality") or "best"
                        meta["yt_url"] = normalize_media_url(clean_url)
                    if resolved_preset:
                        meta["preset"] = resolved_preset

                staged_normal.append((qid, entry))
                staged_meta[qid] = meta
                added_ids.append(identity_fn(qid))

            if staged_normal:
                before = facade.QueueSnapshot()
                facade._bot.queue_meta.update(staged_meta)
                from bot.workers.handlers import queue as queue_facade
                from bot.workers.handlers.queue_enqueue import _batch_insert_queue_items

                _batch_insert_queue_items(
                    facade._bot.queue, {1: staged_normal}, facade._bot.queue_meta, queue_facade
                )
                facade.bump_queue_version()
                if not await before.persist(save_fn):
                    raise facade.web.HTTPServiceUnavailable()
                enqueued = len(staged_normal)
                try:
                    queue_facade.sync_active_queue_uids()
                except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
                    facade.LOGS.debug("[intake] Failed to sync active queue UIDs after bulk enqueue: %s", exc)
            rev = facade._bot.queue_version

    return {
        "ok": True,
        "total_submitted": len(cleaned_lines),
        "enqueued": enqueued,
        "duplicates_skipped": duplicates_skipped,
        "collections_expanded": collections_expanded,
        "invalid_count": len(errors),
        "errors": errors,
        "review_count": len(review),
        "review": review,
        "ids": added_ids,
        "revision": rev,
    }
