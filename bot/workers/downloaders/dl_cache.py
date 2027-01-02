"""Implementation for dl cache."""

from . import dl_helpers as facade


def _effective_prefetch_max_ram_pct() -> float:
    from bot.config import _bot
    from bot.utils.telemetry import is_low_ram_container

    raw = getattr(_bot, "prefetch_max_ram_pct", None)
    if raw is None:
        return 70.0 if is_low_ram_container() else 80.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 70.0 if is_low_ram_container() else 80.0


async def _wait_prefetch_memory(current):
    from bot.config import _bot
    from bot.utils.telemetry import read_container_memory
    from bot.workers.encoders.encode import get_all_active_encoders

    from bot.utils.encode_ram_state import overlap_state

    while current() and not getattr(_bot, "shutting_down", False):
        if overlap_state() == "PRESSURE":
            await facade.asyncio.sleep(2.5)
            continue
        limit = facade._effective_prefetch_max_ram_pct()
        if not limit or not get_all_active_encoders():
            return True
        try:
            memory = read_container_memory(cache_ttl_s=0.5)
            if memory.get("pressure_pct", memory["pct"]) < limit:
                return True
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            return True
        await facade.asyncio.sleep(5)
    return False


def _prefetch_stage_path(dl: str, target_qid, run_token: str) -> str:
    """Build an isolated staging path under `<dl_dir>/.prefetch/` that never collides with foreground `.temp`."""
    return facade.PrefetchManager.part_path(dl, target_qid, run_token)


def dashboard_ready_sizes():
    return facade.prefetch_manager.dashboard_ready_sizes()


def dashboard_ready_file(qid):
    return facade.prefetch_manager.dashboard_ready_file(qid)


def dashboard_prefetch_context():
    """Return only the active lookahead task's own telemetry and known size."""
    binding = facade._cache_dashboard_binding
    if binding is None:
        return None
    task, slot, expected = binding
    if task is not facade._cache_task or slot is not facade._cache_progress_slot or task.done() or slot.closed:
        return None
    return slot, expected


def cancel_prefetch(target_qid=None, *, force: bool = False, preserve_ready: bool = False) -> bool:
    """Cancel an in-flight background prefetch task and remove orphaned cached artifacts.

    When `target_qid` is provided (and `force` is False), cancellation/cleanup only
    applies if the active/ready prefetch belongs to that queue item, leaving multi-pass
    self-cache (`_self_cached_qid`) untouched unless `force=True` or `target_qid == _self_cached_qid`.
    When `preserve_ready=True`, completed `.ready` items remain cached across queue reorders (`/move`, `/sortq`).
    """
    if force or (target_qid is not None and facade._self_cached_qid == target_qid):
        facade._self_cached_qid = None

    acted = False
    if not preserve_ready:
        if facade.prefetch_manager.discard(target_qid=target_qid, force=force):
            acted = True

    matches = force or target_qid is None or facade._cache_target_qid == target_qid
    if not matches:
        return acted

    facade._cache_run_token = None
    facade.finish_transfer("prefetch", facade._cache_progress_slot)
    facade._cache_progress_slot = None
    facade._cache_dashboard_binding = None
    task_running = facade._cache_task is not None and not facade._cache_task.done()
    if task_running:
        # A supervisor may already have cancelled the worker. Let it finish
        # removing its own staging file rather than interrupting that cleanup.
        if not facade._cache_task.cancelling():
            facade._cache_task.cancel()
        acted = True
    dl_path = facade._cache_dl_path
    stage_path = facade._cache_stage_path
    # Only unlink synchronously when the background task is already finished/absent;
    # an in-flight task cleans up its own isolated staging path inside media_download_slot.
    if not task_running:
        if stage_path:
            facade.s_remove(stage_path, f"{stage_path}.temp")
            acted = True
        if dl_path and not preserve_ready and (force or target_qid is not None or facade._cache_target_qid is not None):
            facade.s_remove(dl_path, f"{dl_path}.temp")
            acted = True
    facade._cache_task = None
    facade._cache_target_qid = None
    facade._cache_dl_path = None
    facade._cache_stage_path = None
    if facade._self_cached_qid is None and not facade.prefetch_manager.ready:
        facade._bot.cached = False
    return acted


@facade.asynccontextmanager
async def hold_background_prefetch(active_qid):
    """Reserve RAM for an explicit low-memory foreground operation.

    Preserve completed cache entries and never cancel the foreground item's
    own transfer. An already-running lookahead must finish its cancellation
    cleanup before the optional operation starts.
    """
    facade._prefetch_memory_holds += 1
    try:
        tasks_to_drain = set()
        task, qid = facade._cache_task, facade._cache_target_qid
        if task is not None and not task.done():
            if qid is None or qid == active_qid:
                raise RuntimeError("Background transfer ownership is not safely separable")
            facade.cancel_prefetch(target_qid=qid, preserve_ready=True)
            tasks_to_drain.add(task)
        for flight_qid, flight_task in list(facade.prefetch_manager.in_flight.items()):
            if flight_task is None or flight_task.done():
                continue
            if flight_qid is None or flight_qid == active_qid:
                raise RuntimeError("Background transfer ownership is not safely separable")
            flight_task.cancel()
            tasks_to_drain.add(flight_task)
        if tasks_to_drain:
            done, _ = await facade.asyncio.wait(tasks_to_drain, timeout=5.0)
            if len(done) != len(tasks_to_drain):
                raise RuntimeError("Background prefetch cleanup still in progress")
            facade.LOGS.info("[autosub] Background prefetch drained before transcription.")
        yield
    finally:
        facade._prefetch_memory_holds -= 1


def clear_self_cache(target_qid=None) -> None:
    """Clear current job's multi-pass self-cache flag without clobbering another job's prefetch."""
    if target_qid is None or facade._self_cached_qid == target_qid:
        facade._self_cached_qid = None
        if (
            facade._cache_target_qid is None
            and not (facade._cache_task is not None and not facade._cache_task.done())
            and not facade.prefetch_manager.ready
        ):
            facade._bot.cached = False


def _prefetch_order_state(active_id):
    from bot.utils import quarantine_utils
    from bot.utils.queue_scheduler import mode
    from bot.workers.auto.pipeline import upload_pipeline

    manager = facade.prefetch_manager
    queue = facade.get_queue()
    return (
        active_id, id(queue), len(queue), facade._bot.queue_version, mode(facade._bot),
        id(facade._bot.quarantine), quarantine_utils.queue_revision(),
        tuple(qid for qid, _ in manager.ready_snapshot()),
        tuple(qid for qid, task in manager.in_flight.items() if task is not None and not task.done()),
        upload_pipeline.in_flight_qids,
    )


def _next_prefetch_target(active_id, *, selection=None, prune=True):
    """Select the first currently eligible Telegram job with the queue locked."""
    from bot.utils.queue_scheduler import mode
    from bot.workers.auto.transcode import get_next_processable_job, retry_deadlines, retry_eligible_at

    queue = facade.get_queue()
    manager = facade.prefetch_manager
    if prune:
        manager.prune_missing()
    if len(manager.ready) >= manager.max_items():
        return None, 0
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        in_flight_uploads = upload_pipeline.in_flight_qids
    except Exception:
        in_flight_uploads = frozenset()
    protected = active_id if active_id in queue else next(iter(queue), None)
    meta_map = getattr(facade._bot, "queue_meta", None) or {}

    def prefetchable(key, entry):
        if manager.has_ready(key, prune=False) or manager.is_in_flight(key):
            return False
        try:
            uri = entry[2][4][1]
        except (IndexError, KeyError, TypeError):
            uri = None
        row = meta_map.get(key)
        return not uri and not (isinstance(row, dict) and row.get("host_paused"))

    def note_retry(deadline):
        if selection is not None:
            selection["retry_at"] = min(selection.get("retry_at", deadline), deadline)

    schedule = mode(facade._bot) != "fifo" or any(
        bool(getattr(facade._bot, flag, False))
        for flag in ("quick_wins_first", "series_grouping_enabled", "day_night_size_split")
    )
    if schedule:
        key, entry = get_next_processable_job(
            queue, exclude_qids=(protected,), candidate_filter=prefetchable, observe_retry=note_retry,
        )
        if key is not None:
            row = meta_map.get(key)
            return (key, entry), int(row.get("size_bytes") or 0) if isinstance(row, dict) else 0
    else:
        from bot.utils import quarantine_utils
        from bot.utils.web_subs import missing as subtitle_is_missing
        from bot.workers.uploaders.receipts import needs_reconciliation

        now = facade.time.time()
        deadlines = retry_deadlines(now=now)
        quarantine = getattr(facade._bot, "quarantine", None) or {}
        for key, entry in queue.items():
            if key == protected or key in in_flight_uploads:
                continue
            row = meta_map.get(key)
            if isinstance(row, dict) and (
                row.get("host_paused")
                or needs_reconciliation(row)
                or row.get("subtitle_missing")
                or subtitle_is_missing(row)
            ):
                continue
            if quarantine and quarantine.get(quarantine_utils.key(key), {}).get("held"):
                continue
            eligible = retry_eligible_at(key, deadlines)
            if eligible > now:
                note_retry(eligible)
                continue
            if prefetchable(key, entry):
                return (key, entry), int(row.get("size_bytes") or 0) if isinstance(row, dict) else 0
    return None, 0


async def cache_dl(check=False, cached=False, active_queue_id=None, *, active_est_output_bytes: int = 0):
    if check:
        facade.prefetch_manager.prune_missing()
        has_self = bool(
            facade._bot.cached and (active_queue_id is None or facade._self_cached_qid == active_queue_id)
        )
        has_ready = bool(
            active_queue_id is not None and facade.prefetch_manager.has_ready(active_queue_id, prune=False)
        )
        running_prefetch = facade._cache_task is not None and not facade._cache_task.done()
        legacy_target_cached = bool(
            facade._bot.cached
            and not facade.prefetch_manager.ready
            and facade._self_cached_qid is None
        )
        has_prefetch = bool(
            (running_prefetch or legacy_target_cached)
            and (active_queue_id is None or facade._cache_target_qid == active_queue_id)
        )
        return bool(has_self or has_ready or has_prefetch)
    if cached:
        facade._self_cached_qid = active_queue_id
        facade._bot.cached = True
        return
    from bot.utils.encode_ram_state import overlap_state

    if facade.tg_gate.is_flooded() or overlap_state() == "PRESSURE" or facade._prefetch_memory_holds or facade._cache_spawning or (facade._cache_task is not None and not facade._cache_task.done()):
        return
    facade._cache_spawning = True
    try:
        active_id = active_queue_id or getattr(facade.einfo, "queue_id", None)
        async with facade.queue_lock:
            selection = {}
            target_pair, est_size_bytes = facade._next_prefetch_target(active_id, selection=selection)
            if not target_pair:
                return
            chat_id, msg_id = target_pair[0]
            filename, u_msg, v = target_pair[1]
            initial_order = _prefetch_order_state(active_id)

        if not facade.prefetch_manager.has_disk_budget(
            est_size_bytes, active_est_output_bytes=active_est_output_bytes
        ):
            facade.LOGS.info(
                f"[PrefetchManager] Skipping prefetch for qid={target_pair[0]}: insufficient disk budget "
                f"(usable={facade.hbs(facade.prefetch_manager.compute_usable_budget_bytes(active_est_output_bytes=active_est_output_bytes)) or '0 B'})"
            )
            return

        dl = facade.safe_join_under("downloads", filename)
        user, msg = u_msg
        if not msg:
            source_msg_id = facade.resolve_source_msg_id(msg_id)
            if source_msg_id is None:
                return
            msg = await facade.tg_gate.execute(
                facade.pyro.get_messages,
                chat_id,
                source_msg_id,
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        else:
            msg._client = facade.pyro
        if not msg or getattr(msg, "empty", False) or getattr(msg, "text", None):
            return
        media = getattr(msg, "video", None) or getattr(msg, "document", None)
        if not media:
            return
        file = media.file_id
        # Queue metadata is only an early estimate. Always prefer the current
        # resolved Telegram size when it is known and recheck the budget after
        # the lookup, even for an unknown size (which uses the default reserve).
        raw_size = getattr(media, "file_size", None)
        try:
            resolved_size = int(raw_size) if raw_size is not None and not isinstance(raw_size, bool) else 0
        except (TypeError, ValueError, OverflowError):
            resolved_size = 0
        if resolved_size > 0:
            est_size_bytes = resolved_size
        if not facade.prefetch_manager.has_disk_budget(
            est_size_bytes, active_est_output_bytes=active_est_output_bytes
        ):
            size_label = facade.hbs(est_size_bytes) if est_size_bytes > 0 else "unknown size"
            facade.LOGS.info(
                f"[PrefetchManager] Skipping prefetch for {filename}: {size_label} exceeds disk budget."
            )
            return
        # Telegram message resolution may have taken several seconds. Recheck
        # the actual next eligible job, not just its old queue ID; unrelated
        # appends are fine but removal/reprioritization must stop stale caching.
        async with facade.queue_lock:
            if (
                facade._prefetch_memory_holds
                or getattr(facade._bot, "draining", False)
                or getattr(facade._bot, "pause_after_current", False)
                or getattr(facade._bot, "shutting_down", False)
                or "maintenance" in facade._bot.paused
            ):
                return
            current_active = getattr(facade.einfo, "queue_id", None) or active_id
            manager = facade.prefetch_manager
            manager.prune_missing()
            if len(manager.ready) >= manager.max_items():
                return
            unchanged = (
                _prefetch_order_state(current_active) == initial_order
                and facade.get_queue().get(target_pair[0]) is target_pair[1]
                and selection.get("retry_at", float("inf")) > facade.time.time()
            )
            if not unchanged:
                current_pair, _ = facade._next_prefetch_target(current_active, prune=False)
                if not current_pair or current_pair[0] != target_pair[0] or current_pair[1][0] != filename:
                    return
            if not facade.prefetch_manager.ready:
                facade._bot.cached = False
            # Publish the in-flight task before queue mutations can cancel it.
            # download2 only prepares its staging directory and schedules the
            # background download; it does not wait for Telegram under this lock.
            await facade.download2(
                dl,
                file,
                target_qid=target_pair[0],
                stage_as_ready=True,
                cascade_active_qid=current_active,
                cascade_est_out=active_est_output_bytes,
                expected_bytes=max(0, resolved_size),
            )
    except Exception as exc:
        await facade.logger(exc)
        if not facade.prefetch_manager.ready:
            facade._bot.cached = False
    finally:
        facade._cache_spawning = False
