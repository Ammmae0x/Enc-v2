"""Implementation for api queue actions."""

from __future__ import annotations

from . import api as facade


def _restore_queue_locked(prev_queue, prev_meta):
    facade._bot.queue.clear()
    facade._bot.queue.update(prev_queue)
    if prev_meta is not None:
        facade._bot.queue_meta.clear()
        facade._bot.queue_meta.update(prev_meta)
    facade.bump_queue_version()


def _restore_queue_and_batches_locked(prev_queue, prev_meta, prev_bqueue):
    facade._restore_queue_locked(prev_queue, prev_meta)
    facade._bot.batch_queue.clear()
    facade._bot.batch_queue.update(prev_bqueue)


async def _finalize_removed_queue_jobs(keys, previous_meta):
    """Finish committed queue bookkeeping before any cancellable file cleanup."""
    from bot.utils.queue_query import record_completed_qid
    from bot.utils.web_subs import discard

    for key in keys:
        record_completed_qid(key)
    facade.queue._cleanup_cleared_job_state(keys)
    facade.queue.sync_active_queue_uids()

    # Most queue entries have no owned subtitle. Avoid a separate executor
    # round-trip per job while holding the queue and batch locks.
    subtitle_meta = []
    for key in keys:
        meta = previous_meta.get(key)
        if isinstance(meta, dict) and meta.get("web_subtitle"):
            subtitle_meta.append(meta)
    if subtitle_meta:
        def discard_subtitles():
            for meta in subtitle_meta:
                discard(meta)

        # Finish owned unlinks before releasing the queue/batch locks, even
        # when the request is cancelled after the durable commit.
        await facade.file_io(discard_subtitles)


async def _save_dashboard_queue_change(save, rollback, finalize=None):
    """Honor persistence settlement before rolling back or finalizing a mutation."""
    try:
        saved = bool(await save())
    except facade.asyncio.CancelledError as exc:
        outcome = getattr(exc, "outcome", "failed")
        if outcome == "failed":
            rollback()
        elif outcome == "committed" and finalize is not None:
            await finalize()
        raise
    except Exception as exc:
        if getattr(exc, "outcome", "failed") != "unknown":
            rollback()
        raise facade.web.HTTPServiceUnavailable() from exc
    if not saved:
        rollback()
        raise facade.web.HTTPServiceUnavailable()
    if finalize is not None:
        await finalize()


async def _set_queue_preset_locked(key, resolved_preset):
    """Persist a one-row preset change with a one-row rollback snapshot."""
    meta_map = facade._bot.queue_meta
    had_meta = key in meta_map
    previous = facade.copy.deepcopy(meta_map[key]) if had_meta else None

    if resolved_preset:
        meta = dict(meta_map.get(key) or {})
        meta["preset"] = resolved_preset
        meta["explicit_fields"] = sorted(set(meta.get("explicit_fields") or ()) | {"preset"})
        meta_map[key] = meta
    else:
        meta = meta_map.get(key)
        if isinstance(meta, dict):
            meta = dict(meta)
            meta.pop("preset", None)
            if "explicit_fields" in meta:
                meta["explicit_fields"] = sorted(set(meta["explicit_fields"] or ()) - {"preset"})
            meta_map[key] = meta
    facade.bump_queue_version()

    def rollback():
        if had_meta:
            meta_map[key] = previous
        else:
            meta_map.pop(key, None)
        facade.bump_queue_version()

    await facade._save_dashboard_queue_change(facade.save2db, rollback)


async def queue_action(action, data):
    from bot.startup.before import entime

    if action == "configure":
        return await facade.configure(data)
    if action == "sort":
        from bot.workers.handlers.queue_bulk import QueueRevisionConflict, sort_pending

        if type(data.get("revision")) is not int:
            raise facade.web.HTTPConflict()
        sort_by = data.get("by") if "by" in data else data.get("mode")
        if sort_by is None:
            sort_by = "natural"
        raw_order = data.get("order", "asc")
        if not isinstance(raw_order, str) or raw_order.strip().lower() not in ("asc", "desc"):
            raise facade.APIError("order must be 'asc' or 'desc'", 400)
        descending = raw_order.strip().lower() == "desc"
        try:
            return await sort_pending(sort_by, data["revision"], descending=descending)
        except QueueRevisionConflict as exc:
            raise facade.web.HTTPConflict() from exc
    if action == "dedup":
        return await facade.ops.dedup_queue_now()
    if action == "bulk_remove":
        return await facade.ops.bulk_remove_queue(data)
    if action == "pause_after_current":
        return await facade.ops.pause_after_current_action(data)
    if action == "probe_url":
        return await facade.intake.probe_url(data)
    if action == "enqueue":
        return await facade.intake.enqueue_direct_url(
            data, identity_fn=facade.identity, save_fn=facade.save2db
        )
    if action == "enqueue_bulk":
        return await facade.intake.enqueue_bulk_urls(
            data, identity_fn=facade.identity, save_fn=facade.save2db
        )

    if action == "clear_idle":
        if data.get("confirm") is not True:
            raise facade.web.HTTPBadRequest()
        async with facade.queue_lock, facade.batch_lock:
            jobs = facade._bot.queue
            rev = data.get("revision")
            if type(rev) is not int or rev != facade._bot.queue_version:
                raise facade.web.HTTPConflict()
            protected = facade.get_protected_qids(jobs, include_slot_zero=not facade._bot.paused)
            idle_keys = [k for k in list(jobs) if k not in protected]
            if not idle_keys:
                return {"ok": True, "removed": 0}
            prev_queue = dict(jobs)
            # Removal only pops rows under both state locks. As with
            # QueueSnapshot, the original rows are not edited in-place;
            # the durable save still takes its own independent snapshots.
            prev_meta = dict(facade._bot.queue_meta)
            prev_bqueue = dict(facade._bot.batch_queue or {})
            for k in idle_keys:
                jobs.pop(k, None)
                facade._bot.queue_meta.pop(k, None)
            for k in idle_keys:
                await facade.clean_batch(key=k)
            facade.bump_queue_version()

            await facade._save_dashboard_queue_change(
                facade.save2db_queue_and_batches,
                lambda: facade._restore_queue_and_batches_locked(prev_queue, prev_meta, prev_bqueue),
                lambda: facade._finalize_removed_queue_jobs(idle_keys, prev_meta),
            )
        return {"ok": True, "removed": len(idle_keys)}

    if action == "move":
        direction = data.get("direction")
        if direction not in ("up", "down"):
            raise facade.APIError("Direction must be 'up' or 'down'", 400)
    elif action == "preset":
        raw_preset = data.get("preset")
        if raw_preset is not None and not isinstance(raw_preset, str):
            raise facade.APIError("Preset must be a string", 400)
        wanted = (raw_preset or "").strip()
        resolved_preset = ""
        if wanted:
            available = await facade.asyncio.to_thread(facade.load_presets)
            low = wanted.lower()
            if low not in available:
                raise facade.APIError(f"Unknown preset {wanted!r}", 400)
            resolved_preset = low

    async with facade.queue_lock, facade.batch_lock:
        if action == "pause":
            entime.pause_indefinitely()
            if 0 not in facade._bot.paused:
                facade._bot.paused.insert(0, 0)
            from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

            reconcile_prefetch_with_queue(facade._bot.queue)
            return None
        if action == "drain":
            from bot.utils.drain_state import set_drain

            owners = str(facade.conf.OWNER or "").split()
            set_drain(True, owner=int(owners[0]) if owners else 0)
            return None
        if action == "resume":
            from bot.utils.drain_state import set_drain

            entime.stop_timer()
            set_drain(False)
            facade._bot.pause_after_current = False
            facade._bot.paused[:] = [p for p in facade._bot.paused if p != 0]
            return None
        jobs = facade._bot.queue
        key = next((k for k in jobs if facade.identity(k) == data.get("id")), None)
        protected = facade.get_protected_qids(jobs, include_slot_zero=not facade._bot.paused)
        rev = data.get("revision")
        if (
            type(rev) is not int
            or rev != facade._bot.queue_version
            or key is None
            or key in protected
        ):
            raise facade.web.HTTPConflict()

        # The preset action cannot change queue order or other metadata.
        # Keep the same state locks; save2db still captures the full durable
        # snapshot, but the rollback needs only this row.
        if action == "preset":
            from bot.workers.uploaders.receipts import has_receipt_state

            if has_receipt_state(facade._bot.queue_meta.get(key)):
                raise facade.APIError(
                    "Cannot change preset while delivery receipts exist", 409
                )
            await facade._set_queue_preset_locked(key, resolved_preset)
            return None

        prev_queue = dict(jobs)
        # Reordering changes only dictionary order, not any job metadata.
        # Persistence still takes its own complete durable snapshot; the
        # rollback needs no second metadata graph for these two actions.
        # Removal also only pops rows, so its rollback needs mapping order
        # and the original row references, not a second nested metadata graph.
        prev_meta = None if action in ("promote", "move") else dict(facade._bot.queue_meta)
        prev_bqueue = None
        if action == "remove":
            prev_bqueue = dict(facade._bot.batch_queue or {})

        if action == "promote":
            items = list(jobs.items())
            target = next(i for i, (k, _) in enumerate(items) if k == key)
            moved = items.pop(target)
            pos = max(
                (i + 1 for i, (k, _) in enumerate(items) if k in protected), default=0
            )
            items.insert(pos, moved)
            jobs.clear()
            jobs.update(items)
        elif action == "move":
            items = list(jobs.items())
            target = next(i for i, (k, _) in enumerate(items) if k == key)
            dest = target - 1 if direction == "up" else target + 1
            min_pos = max(
                (i + 1 for i, (k, _) in enumerate(items) if k in protected), default=0
            )
            if (
                dest < min_pos
                or dest < 0
                or dest >= len(items)
                or items[dest][0] in protected
            ):
                raise facade.web.HTTPConflict()
            items[target], items[dest] = items[dest], items[target]
            jobs.clear()
            jobs.update(items)
        elif action == "remove":
            jobs.pop(key)
            facade._bot.queue_meta.pop(key, None)
            await facade.clean_batch(key=key)
        else:
            raise facade.web.HTTPBadRequest()
        facade.bump_queue_version()

        if action == "remove":
            await facade._save_dashboard_queue_change(
                facade.save2db_queue_and_batches,
                lambda: facade._restore_queue_and_batches_locked(prev_queue, prev_meta, prev_bqueue),
                lambda: facade._finalize_removed_queue_jobs([key], prev_meta),
            )
        else:
            async def finalize_reorder():
                from bot.workers.downloaders.dl_helpers import (
                    reconcile_prefetch_with_queue,
                )

                reconcile_prefetch_with_queue(facade._bot.queue)

            await facade._save_dashboard_queue_change(
                facade.save2db,
                lambda: facade._restore_queue_locked(prev_queue, prev_meta),
                finalize_reorder,
            )
    return None


def pending_key(job_id, revision, *, allow_subtitle_recovery=False):
    protected = facade.get_protected_qids(facade._bot.queue, include_slot_zero=not facade._bot.paused)
    key = next((k for k in facade._bot.queue if facade.identity(k) == job_id), None)
    meta = facade._bot.queue_meta.get(key) if allow_subtitle_recovery else None
    if isinstance(meta, dict) and meta.get("subtitle_missing") and key not in facade.get_protected_qids({}):
        protected.discard(key)
    if (
        key is None
        or key in protected
        or type(revision) is not int
        or revision != facade._bot.queue_version
    ):
        raise facade.web.HTTPConflict()
    return key


def configure_maps(meta, data):
    for field in ("audio_map", "sub_map"):
        if field not in data:
            continue
        indices = data[field]
        if indices is None:
            meta.pop(field, None)
        elif (
            isinstance(indices, list)
            and len(indices) <= 64
            and all(type(i) is int and 0 <= i <= 4095 for i in indices)
        ):
            meta[field] = indices
        else:
            raise facade.web.HTTPBadRequest()
    selected = meta.get("audio_map", []) + meta.get("sub_map", [])
    if len(set(selected)) != len(selected):
        raise facade.web.HTTPBadRequest()
    args = ["-map", "0:v:0"]
    for field, default in (("audio_map", "0:a?"), ("sub_map", "0:s?")):
        if field not in meta:
            args.extend(["-map", default])
        else:
            for index in meta[field]:
                args.extend(["-map", f"0:{index}"])
    if "audio_map" in meta or "sub_map" in meta:
        meta["map_args"] = args
    else:
        meta.pop("map_args", None)


async def configure(data):
    from bot.utils.intel_settings import (
        JOB_PRESENTATION_KEYS,
        validate,
        validate_delivery_chat,
    )
    from bot.utils.queue_utils import QueueSnapshot
    from bot.utils.target_size import parse_target_size_spec
    from bot.workers.auto.transcode_ladder import parse_ladder_heights
    from bot.workers.uploaders.receipts import has_receipt_state

    async with facade.queue_lock:
        key = facade.pending_key(data.get("id", data.get("job_id")), data.get("revision"))
        meta = dict(facade._bot.queue_meta.get(key) or {})
        if has_receipt_state(meta):
            raise facade.web.HTTPConflict(reason="Delivery already started")
        entry = list(facade._bot.queue[key])
        explicit = set(meta.get("explicit_fields") or [])
        for field in ("preset", "rename", "target_size", "ladder"):
            if field not in data:
                continue
            if not isinstance(data[field], str):
                raise facade.web.HTTPBadRequest()
            value = data[field].strip()
            flag = "target" if field == "target_size" else field
            if value:
                explicit.add(flag)
            else:
                explicit.discard(flag)
            meta.pop(field, None)
            if field == "rename":
                name = facade.intake._sanitize_optional_rename(value)
                options = list(entry[2])
                if len(options) < 4:
                    raise facade.web.HTTPConflict()
                options[3] = name
                entry[2] = tuple(options)
                if name:
                    meta[field] = name
            elif field == "target_size":
                meta.pop("target_size_bytes", None)
                meta.pop("target_size_label", None)
                if value:
                    meta["target_size_bytes"], meta["target_size_label"] = (
                        parse_target_size_spec(value)
                    )
                    meta[field] = value
            elif field == "ladder" and value:
                meta[field] = parse_ladder_heights(value)
            elif field == "preset" and value:
                if value.lower() not in await facade.asyncio.to_thread(facade.load_presets):
                    raise facade.APIError("Unknown preset", 400)
                meta[field] = value.lower()
        if "has_spoiler" in data:
            if "spoiler" in data:
                raise facade.web.HTTPBadRequest()
            data = {**data, "spoiler": data["has_spoiler"]}
        for field in (*JOB_PRESENTATION_KEYS, "priority", "delivery_chat_id"):
            if field not in data:
                continue
            value = data[field]
            flag = "pri" if field == "priority" else field
            if value is None or (field == "delivery_chat_id" and value == ""):
                meta.pop(field, None)
                explicit.discard(flag)
                continue
            if field == "priority":
                if type(value) is not int or value not in (0, 1, 2):
                    raise facade.web.HTTPBadRequest()
            elif field == "delivery_chat_id":
                value = validate_delivery_chat(value)
            else:
                value = validate(field, value)
            meta[field] = value
            explicit.add(flag)
        if "spoiler" in data:
            if data["spoiler"] is None:
                meta.pop("spoiler", None)
                explicit.discard("spoiler")
            elif isinstance(data["spoiler"], bool):
                meta["spoiler"] = data["spoiler"]
                explicit.add("spoiler")
            else:
                raise facade.web.HTTPBadRequest()
        if "auto_sub_mode" in data:
            mode = data["auto_sub_mode"]
            if mode is None:
                meta.pop("auto_sub_mode", None)
                explicit.discard("autosub")
            elif isinstance(mode, str) and mode in ("off", "soft", "hard"):
                meta["auto_sub_mode"] = mode
                explicit.add("autosub")
            else:
                raise facade.web.HTTPBadRequest()
        if "auto_sub_profile" in data:
            profile = data["auto_sub_profile"]
            if profile is None:
                meta.pop("auto_sub_profile", None)
            elif isinstance(profile, str) and profile in ("low_ram", "ultra_low_ram"):
                meta["auto_sub_profile"] = profile
            else:
                raise facade.web.HTTPBadRequest()
        maps = bool({"audio_map", "sub_map"} & data.keys())
        if maps:
            facade.configure_maps(meta, data)
        meta["explicit_fields"] = sorted(explicit)
        before = QueueSnapshot()
        facade._bot.queue[key] = entry
        facade._bot.queue_meta[key] = meta
        if "priority" in data:
            from bot.utils.queue_scheduler import priority

            protected = facade.get_protected_qids(facade._bot.queue, include_slot_zero=not facade._bot.paused)
            pending = iter(sorted(
                ((qid, row) for qid, row in facade._bot.queue.items() if qid not in protected),
                key=lambda item: -priority(facade._bot.queue_meta.get(item[0])),
            ))
            ordered = [item if item[0] in protected else next(pending) for item in facade._bot.queue.items()]
            facade._bot.queue.clear()
            facade._bot.queue.update(ordered)
        if maps:
            before.snapshots.append((facade._bot.job_map_overrides, facade._bot.job_map_overrides.copy()))
            facade._bot.job_map_overrides.pop(key, None)
            if meta.get("map_args"):
                facade._bot.job_map_overrides[key] = meta["map_args"]
        facade.bump_queue_version()
        if not await before.persist(facade.save2db):
            raise facade.web.HTTPServiceUnavailable()
        return {"ok": True, "revision": facade._bot.queue_version}
