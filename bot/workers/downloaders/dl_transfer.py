"""Implementation for dl transfer."""

from bot.utils import transfer_watchdog
from . import dl_helpers as facade


def record_download_heartbeat(target_qid=None, stage_path: str | None = None) -> int:
    """Update monotonic download progress heartbeat for stall detection when .temp is pre-truncated."""
    facade._last_dl_heartbeat_seq += 1
    seq = facade._last_dl_heartbeat_seq
    if target_qid is not None:
        facade._prefetch_heartbeats[target_qid] = seq
    if stage_path:
        facade._prefetch_heartbeats[stage_path] = seq
    return seq


def get_download_heartbeat(target_qid=None, stage_path: str | None = None) -> int:
    """Return latest monotonic download heartbeat sequence for the given prefetch or global download."""
    specific = 0
    found_specific = False
    if target_qid is not None and target_qid in facade._prefetch_heartbeats:
        specific = max(specific, facade._prefetch_heartbeats[target_qid])
        found_specific = True
    if stage_path and stage_path in facade._prefetch_heartbeats:
        specific = max(specific, facade._prefetch_heartbeats[stage_path])
        found_specific = True
    if found_specific:
        return specific
    return facade._last_dl_heartbeat_seq


async def _prefetch_progress_cb(current, total, target_qid=None, stage_path=None, slot=None, display_name=None):
    if slot is not None and slot.closed:
        return
    transfer_watchdog.advance(current, total)
    facade.prefetch_manager.record_progress(target_qid, current, total)
    facade.transfer("prefetch", stage_path or facade._cache_dl_path, current, total,
             **({"slot": slot} if slot is not None else {}),
             **({"display_name": display_name} if display_name is not None else {}))
    facade.record_download_heartbeat(target_qid=target_qid, stage_path=stage_path)


async def download2(
    dl,
    file,
    message=None,
    e=None,
    target_qid=None,
    *,
    stage_as_ready: bool = False,
    cascade_active_qid=None,
    cascade_est_out: int = 0,
    expected_bytes: int = 0,
):
    if (
        facade._prefetch_memory_holds
        or getattr(facade._bot, "draining", False)
        or getattr(facade._bot, "pause_after_current", False)
        or "maintenance" in facade._bot.paused
    ):
        return
    run_token = facade.uuid.uuid4().hex
    dashboard_slot = facade.TransferSlot()
    dashboard_name = str(dl)
    dashboard_slot.display_name = facade.display_basename(dashboard_name)
    known_bytes = expected_bytes if type(expected_bytes) is int and expected_bytes > 0 else None
    dashboard_slot.expected_bytes = known_bytes
    stage_path = facade._prefetch_stage_path(dl, target_qid, run_token)
    isolated_ready = stage_as_ready and target_qid is not None
    ready_target = facade.PrefetchManager.ready_path(dl, target_qid, run_token) if isolated_ready else dl
    try:
        await facade.file_io(facade.os.makedirs, facade.os.path.dirname(stage_path), exist_ok=True)
    except OSError:
        # Never fall back to a foreground download path.
        return None
    if facade._prefetch_memory_holds:
        return None
    try:
        async def _run_download(my_token: str, my_stage: str, my_ready: str):
            max_attempts = 2
            curr_attempt = 1
            should_cascade = False
            completed = False
            stage_cleaned = False
            from bot.utils.queue_utils import protect_temp_path

            release_paths = protect_temp_path(my_stage, f"{my_stage}.temp", my_ready)
            try:
                res = None
                dl_t0 = facade.time.monotonic()
                dl_snap = facade.tg_gate.media_gate.snapshot_aimd_counters()
                while curr_attempt <= max_attempts:
                    try:
                        if not await facade._wait_prefetch_memory(lambda: facade._cache_run_token == my_token and facade._cache_target_qid == target_qid):
                            return
                        async with facade.tg_gate.media_download_slot(
                            is_prefetch=True,
                            cancel_prefetch_cb=lambda qid=target_qid: facade.cancel_prefetch(target_qid=qid, preserve_ready=True),
                        ), transfer_watchdog.watch():
                            try:
                                dl_t0 = facade.time.monotonic()
                                dl_snap = facade.tg_gate.media_gate.snapshot_aimd_counters()
                                facade.record_download_heartbeat(target_qid=target_qid, stage_path=my_stage)
                                if not message:
                                    res = await facade.pyro.download_media(
                                        message=file,
                                        file_name=my_stage,
                                        progress=facade._prefetch_progress_cb,
                                        progress_args=(target_qid, my_stage, dashboard_slot, dashboard_name),
                                    )
                                else:
                                    ttt = facade.time.time()
                                    media_type = str(message.media)
                                    if media_type == "MessageMediaType.DOCUMENT":
                                        media_mssg = "Downloading a file…"
                                    else:
                                        media_mssg = "Downloading a video…"
                                    res = await facade.pyro.download_media(
                                        message=message,
                                        file_name=my_stage,
                                        progress=facade.progress_for_pyrogram,
                                        progress_args=(facade.pyro, media_mssg, e, ttt, target_qid, my_stage, dashboard_slot, dashboard_name),
                                    )
                            except facade.asyncio.CancelledError:
                                # Clean our isolated staging file BEFORE releasing _dl_semaphore
                                await facade.file_io(facade.s_remove, my_stage, f"{my_stage}.temp")
                                if not facade.tg_gate.media_gate.has_foreground_download():
                                    dl_temp = f"{dl}.temp"

                                    def _remove_unleased_temp(path=dl_temp):
                                        from bot.utils.queue_utils import claim_unleased_path

                                        try:
                                            observed = facade.os.lstat(path)
                                        except FileNotFoundError:
                                            return
                                        with claim_unleased_path(path, observed) as acquired:
                                            if acquired:
                                                facade.s_remove(path)

                                    await facade.file_io(_remove_unleased_temp)
                                stage_cleaned = True
                                if facade._cache_run_token == my_token and not facade.prefetch_manager.ready:
                                    facade._bot.cached = False
                                raise
                        break
                    except transfer_watchdog.TransferStalled:
                        if curr_attempt >= max_attempts:
                            raise
                        curr_attempt += 1
                        await facade.file_io(facade.s_remove, my_stage, f"{my_stage}.temp")
                        continue
                    except facade.pyro_errors.FloodWait as fw_err:
                        wait_sec = float(getattr(fw_err, "value", 1) or 1)
                        await facade.tg_gate.record_flood_wait(wait_sec, method="download_media")
                        if wait_sec > 30.0 or curr_attempt >= max_attempts:
                            raise
                        await facade.asyncio.sleep(wait_sec + 1.0)
                        curr_attempt += 1
                        continue
                dl_elapsed = facade.time.monotonic() - dl_t0
                actual_path = res or my_stage
                if (
                    facade._cache_run_token == my_token
                    and actual_path
                    and await facade.file_io(facade.os.path.isfile, actual_path)
                ):
                    fsize = await facade.file_io(facade.os.path.getsize, actual_path)
                    # A path returned by the downloader alone is not proof
                    # of completion. When Telegram provided a current exact
                    # size, never advertise mismatched bytes as a ready hit.
                    if expected_bytes > 0 and fsize != expected_bytes:
                        facade.LOGS.warning(
                            f"[PrefetchManager] Incomplete prefetch for qid={target_qid}: "
                            f"expected {expected_bytes} bytes, got {fsize}."
                        )
                        fsize = 0
                    needs_move = facade.os.path.abspath(actual_path) != facade.os.path.abspath(my_ready)
                    if fsize > 0 and needs_move:
                        await facade.file_io(facade.os.makedirs, facade.os.path.dirname(facade.os.path.abspath(my_ready)) or ".", exist_ok=True)
                    if fsize > 0 and facade._cache_run_token == my_token:
                        final_path = my_ready if needs_move else actual_path
                        if needs_move:
                            await facade.file_io(facade.os.replace, actual_path, final_path)
                        if facade._cache_run_token != my_token:
                            # A replacement may have started during the move.
                            # Only the old run's isolated path belongs to us.
                            if isolated_ready:
                                await facade.file_io(facade.s_remove, my_ready)
                            return None
                        try:
                            from bot.utils.file_io import advise_clean_file_cache

                            await facade.file_io(advise_clean_file_cache, final_path)
                        except Exception:
                            pass
                        if isolated_ready:
                            facade.prefetch_manager.register_ready(target_qid, final_path, dl, fsize)
                            should_cascade = (
                                bool(getattr(facade.conf, "CACHE_DL", False))
                                and len(facade.prefetch_manager.ready) < facade.prefetch_manager.max_items()
                            )
                        facade._bot.cached = True
                        completed = True
                        facade.tg_gate.media_gate.log_download_complete(
                            facade.os.path.basename(dl),
                            fsize,
                            dl_elapsed,
                            dl_snap,
                        )
                        return final_path
                if facade._cache_run_token == my_token and not facade.prefetch_manager.ready:
                    facade._bot.cached = False
                await facade.file_io(facade.s_remove, my_stage, f"{my_stage}.temp")
                return None
            except facade.asyncio.CancelledError:
                if facade._cache_run_token == my_token and not facade.prefetch_manager.ready:
                    facade._bot.cached = False
                cleanup = [] if stage_cleaned else [my_stage, f"{my_stage}.temp"]
                if isolated_ready and not completed:
                    # file_io waits for the rename's thread before propagating
                    # cancellation, so this cannot race that same writer.
                    cleanup.append(my_ready)
                if cleanup:
                    await facade.file_io(facade.s_remove, *cleanup)
                raise
            except Exception as exc:
                if facade._cache_run_token == my_token and not facade.prefetch_manager.ready:
                    facade._bot.cached = False
                cleanup = [my_stage, f"{my_stage}.temp"]
                if isolated_ready and not completed:
                    cleanup.append(my_ready)
                await facade.file_io(facade.s_remove, *cleanup)
                await facade.logger(exc)
                return None
            finally:
                release_paths()
                facade.finish_transfer("prefetch", dashboard_slot, keep_complete=completed)
                if target_qid is not None:
                    tracked_task = facade.prefetch_manager.in_flight.get(target_qid)
                    tracked_stage = facade.prefetch_manager.stage_paths.get(target_qid)
                    # Cancellation cleanup may finish after the same queue
                    # item has already started a new prefetch.
                    if (
                        (tracked_task is None or tracked_task is facade.asyncio.current_task())
                        and tracked_stage in (None, my_stage)
                    ):
                        facade.prefetch_manager.in_flight.pop(target_qid, None)
                        facade.prefetch_manager.stage_paths.pop(target_qid, None)
                        facade.prefetch_manager.progress_by_qid.pop(target_qid, None)
                        facade._prefetch_heartbeats.pop(target_qid, None)
                if my_stage:
                    facade._prefetch_heartbeats.pop(my_stage, None)
                if facade._cache_run_token == my_token:
                    facade._cache_task = None
                    facade._cache_target_qid = None
                    facade._cache_dl_path = None
                    facade._cache_stage_path = None
                    facade._cache_run_token = None
                    facade._cache_progress_slot = None
                    facade._cache_dashboard_binding = None
                if (
                    should_cascade
                    and not getattr(facade._bot, "shutting_down", False)
                    and bool(getattr(facade.conf, "CACHE_DL", False))
                    and len(facade.prefetch_manager.ready) < facade.prefetch_manager.max_items()
                ):
                    async def _cascade_next_prefetch():
                        await facade.asyncio.sleep(0)
                        await facade.cache_dl(
                            active_queue_id=cascade_active_qid,
                            active_est_output_bytes=cascade_est_out,
                        )

                    facade.track_background_task(_cascade_next_prefetch(), name="prefetch:cascade")

        facade._cache_target_qid = target_qid
        facade._cache_dl_path = dl
        facade._cache_stage_path = stage_path
        facade._cache_run_token = run_token
        facade._cache_progress_slot = dashboard_slot
        facade._cache_task = facade.track_background_task(
            _run_download(run_token, stage_path, ready_target),
            name=f"prefetch:{target_qid}",
        )
        facade._cache_dashboard_binding = (facade._cache_task, dashboard_slot, known_bytes)
        if target_qid is not None:
            facade.prefetch_manager.in_flight[target_qid] = facade._cache_task
            facade.prefetch_manager.stage_paths[target_qid] = stage_path
        return facade._cache_task
    except Exception as exc:
        if facade._cache_run_token == run_token:
            if not facade.prefetch_manager.ready:
                facade._bot.cached = False
            facade._cache_target_qid = None
            facade._cache_dl_path = None
            facade._cache_stage_path = None
            facade._cache_run_token = None
            facade._cache_progress_slot = None
            facade._cache_dashboard_binding = None
        facade.finish_transfer("prefetch", dashboard_slot)
        await facade.file_io(facade.s_remove, stage_path, f"{stage_path}.temp")
        await facade.logger(exc)
        return None


async def progress_for_pyrogram(current, total, bot, ud_type, message, start,
                                target_qid=None, stage_path=None, slot=None, display_name=None):
    if slot is not None and slot.closed:
        return
    if slot is None:
        target_qid, stage_path = facade._cache_target_qid, facade._cache_stage_path
    transfer_watchdog.advance(current, total)
    facade.prefetch_manager.record_progress(target_qid, current, total)
    facade.transfer("prefetch", stage_path or facade._cache_dl_path, current, total, start=start,
             **({"slot": slot} if slot is not None else {}),
             **({"display_name": display_name} if display_name is not None else {}))
    facade.record_download_heartbeat(target_qid, stage_path)
    if not message or facade.tg_gate.is_flooded():
        return
    now = facade.time.time()
    diff = now - start
    msg_key = id(message)
    last_edit = facade._last_message_edits.get(msg_key, 0.0)
    is_editing = msg_key in facade._editing_messages or facade._progress_editing

    interval = float(getattr(facade.conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
    if len(facade._last_message_edits) > facade._MAX_LAST_EDIT_ENTRIES:
        stale_cutoff = now - max(interval * 10.0, 600.0)
        for k in [k for k, ts in facade._last_message_edits.items() if ts < stale_cutoff]:
            facade._last_message_edits.pop(k, None)
        while len(facade._last_message_edits) >= facade._MAX_LAST_EDIT_ENTRIES:
            oldest_k = min(facade._last_message_edits, key=facade._last_message_edits.get)
            facade._last_message_edits.pop(oldest_k, None)
    if (now - last_edit >= interval or current == total) and not is_editing:
        facade._editing_messages.add(msg_key)
        facade._progress_editing = True
        facade._last_message_edits[msg_key] = now
        facade._last_progress_edit = now
        try:
            percentage = (current * 100 / total) if total > 0 else 0
            status = "downloads" + "/status.json"
            if await facade.file_io(facade.os.path.exists, status):
                try:
                    async with facade.aiofiles.open(status, mode="r") as f:
                        statusMsg = facade.json.loads(await f.read())
                    if not statusMsg.get("running", True):
                        bot.stop_transmission()
                except Exception:
                    pass
            speed = current / diff if diff > 0 else 0
            remaining_bytes = max(0, total - current)
            eta_sec = (
                int(remaining_bytes / speed)
                if (speed > 0 and total > current)
                else (0 if total > 0 and current >= total else None)
            )
            base_eta, eta_clock = facade.format_eta_value(eta_sec)
            card_text = facade.render_transfer_card(
                title=f"⬇️ {str(ud_type or 'Downloading…').strip().strip('`*')}",
                pct=percentage if total > 0 else None,
                current_str=facade.hbs(current),
                total_str=facade.hbs(total),
                speed_str=facade.hbs(speed),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=facade.time_formatter(diff),
            )
            try:
                if not message.photo:
                    await facade.tg_gate.execute(
                        message.edit_text,
                        text=card_text,
                        parse_mode=facade.normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_wait=0.0 if current != total else 3.0,
                        raise_on_flood=False,
                        max_retries=1,
                        priority=facade.tg_gate.PRIORITY_P3_PROGRESS if current != total else facade.tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                else:
                    await facade.tg_gate.execute(
                        message.edit_caption,
                        caption=card_text,
                        parse_mode=facade.normalize_parse_mode("html", is_pyrogram=True),
                        max_wait=0.0 if current != total else 3.0,
                        raise_on_flood=False,
                        max_retries=1,
                        priority=facade.tg_gate.PRIORITY_P3_PROGRESS if current != total else facade.tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except (facade.pyro_errors.FloodWait, getattr(facade.pyro_errors, "FloodPremiumWait", facade.pyro_errors.FloodWait)) as e:
                wait_val = float(getattr(e, "value", 1) or 1)
                msg_chat = getattr(getattr(message, "chat", None), "id", None)
                if not isinstance(msg_chat, int):
                    raw_cid = getattr(message, "chat_id", None)
                    msg_chat = raw_cid if isinstance(raw_cid, int) else None
                raw_mid = getattr(message, "id", None)
                msg_mid = raw_mid if isinstance(raw_mid, int) else None
                await facade.tg_gate.record_flood_wait(
                    wait_val,
                    method="edit",
                    chat_id=msg_chat,
                    msg_id=msg_mid,
                )
            except Exception:
                pass
        finally:
            facade._editing_messages.discard(msg_key)
            facade._progress_editing = False
            if current == total:
                facade._last_message_edits.pop(msg_key, None)
