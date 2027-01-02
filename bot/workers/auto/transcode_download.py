"""Claim a queue item, validate checkpoints and acquire the source."""
from __future__ import annotations

import math
import os
from dataclasses import dataclass

from . import transcode as tc


_QUEUE_SETTLE_LIMIT = 12.0
_GIB = 1024 ** 3
_LARGE_DOWNLOAD_CACHE_ADVISE_BYTES = 64 * 1024 * 1024  # 64 MiB


async def record_downloaded_timeline(ctx: tc.TranscodeJob) -> None:
    """Record a confirmed input acquisition under the actual encoder identity."""
    try:
        from bot.utils import job_timeline

        if not job_timeline.is_enabled() or not ctx._id or not ctx.download_ready:
            return
        # A post-encode checkpoint may resume without any source download.
        if ctx.resume.stage in ctx.post_encode_stages:
            return
        resumed = ctx.resume.stage == "DOWNLOADED"
        cached = resumed or ctx.used_prefetch or ctx.using_cached_self or tc.einfo.cached_dl
        start, end = ctx.sdt, ctx.edt
        valid_end = type(end) in (int, float) and math.isfinite(end) and end > 0
        valid_start = type(start) in (int, float) and math.isfinite(start) and start > 0
        duration = (end - start) * 1000 if not cached and valid_start and valid_end and end >= start else None
        detail = "Downloaded checkpoint reused" if resumed else "Cached input reused" if cached else "Fresh input acquired"
        await tc.asyncio.to_thread(
            job_timeline.record_event, str(ctx._id), "downloaded",
            ts=end if valid_end else None, duration_ms=duration, detail=detail,
            meta={"name": str(ctx.name or "")},
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic state must not interrupt encoding
        tc.LOGS.debug("[job_timeline] download hook skipped: %s", type(exc).__name__)


async def _advise_downloaded_file_cache(path: str | None, *, file_size: int | None = None) -> bool:
    """Best-effort clean page-cache eviction for large downloaded inputs so they don't pin cgroup RAM."""
    if not path:
        return False
    try:
        from bot.utils.file_io import advise_clean_file_cache, file_io

        if file_size is None:
            if not await file_io(os.path.isfile, path):
                return False
            file_size = int(await file_io(os.path.getsize, path) or 0)
        if int(file_size or 0) < _LARGE_DOWNLOAD_CACHE_ADVISE_BYTES:
            return False
        return bool(await file_io(advise_clean_file_cache, path))
    except Exception:
        return False


@dataclass(slots=True)
class _VolumeNeed:
    path: str
    planned_bytes: int = 0
    split_bytes: int = 0
    media: bool = False


@dataclass(frozen=True, slots=True)
class _DiskReservation:
    path: str
    base_gb: float
    overlap_extra_gb: float
    required_gb: float


def _disk_guard_plan(
    min_free_gb, incoming_bytes, *, needs_download=True, needs_output=True,
    overlap_active=False, scratch_bytes=0, reusable_input_bytes=0, stat_fn=None,
):
    """Allocate future bytes to their owning filesystem, once per device.

    Missing workspace subdirectories will be created on the app volume.
    Distinct mounts retain independent minimum free-space floors. Keep the
    previous same-device overlap threshold and input-associated split reserve.
    """
    if min_free_gb <= 0:
        return []
    stat_fn = stat_fn or os.stat
    try:
        root_device = stat_fn(".").st_dev
    except OSError:
        root_device = ("unknown", ".")
    groups = {root_device: _VolumeNeed(".")}

    def add(path, planned=0, scratch=0):
        try:
            device = stat_fn(path).st_dev
        except FileNotFoundError:
            device = root_device
        except OSError:
            device = ("unknown", path)
        need = groups.setdefault(device, _VolumeNeed(path))
        need.planned_bytes += planned
        need.split_bytes += scratch
        need.media = True

    if needs_download:
        add("downloads", max(0, incoming_bytes - reusable_input_bytes))
    if needs_output:
        add("encode", min(incoming_bytes // 4, _GIB))
    if overlap_active and scratch_bytes:
        add("temp", scratch=scratch_bytes)

    reservations = []
    for need in groups.values():
        base_gb = min_free_gb + need.planned_bytes / _GIB
        # Only give the overlap cushion to a media volume (or the sole
        # workspace volume). Space on an unrelated app disk cannot help
        # the current upload reclaim space on another filesystem.
        wait_extra = (
            max(1.5, need.split_bytes / _GIB)
            if overlap_active and (need.media or len(groups) == 1) else 0.0
        )
        final_gb = base_gb + (need.split_bytes / _GIB if incoming_bytes else 0.0)
        reservations.append(_DiskReservation(need.path, base_gb, wait_extra, final_gb))
    return reservations


async def acquire(ctx: tc.TranscodeJob):
    """Claim a queue item, validate checkpoints and acquire the source."""
    from bot.workers.auto.pipeline import (
        upload_pipeline,
    )

    while tc.get_var("paused"):
        await tc.asyncio.sleep(10)
    ctx.queue = tc.get_queue()
    if not ctx.queue:
        await tc.asyncio.sleep(1.5)
        return
    clock = tc.asyncio.get_running_loop().time
    deadline = clock() + _QUEUE_SETTLE_LIMIT
    while (remaining := deadline - clock()) > 0:
        queue_no = len(ctx.queue)
        await tc.asyncio.sleep(min(2, remaining))
        if len(ctx.queue) <= queue_no:
            break
        if (remaining := deadline - clock()) > 0:
            await tc.asyncio.sleep(min(10, remaining))
    # Guard against race: queue may have been emptied between stability check and access
    if not ctx.queue:
        await tc.asyncio.sleep(1.5)
        return
    async with tc.queue_lock:
        if 0 in tc._bot.paused or getattr(tc._bot, "shutting_down", False):
            return
        if getattr(tc._bot, "queue_scheduler", "fifo") == "smart_hybrid":
            from bot.utils.queue_scheduler import stamp_missing
            stamp_missing(ctx.queue, tc._bot.queue_meta)
        job = (tc.get_next_processable_job(ctx.queue, claim=True)
               if tc._bot.quick_wins_first or tc._bot.series_grouping_enabled else tc.get_next_processable_job(ctx.queue))
        if job[0] is not None:
            tc.einfo.queue_id = job[0]
            tc._stagger_retry_scope(job[0])
    if not job or not job[0]:
        await tc.asyncio.sleep(5)
        return
    ctx.queue_id, ctx.job_val = job
    ctx.chat_id, msg_id = ctx.queue_id
    ctx.source_msg_id = tc.resolve_source_msg_id(msg_id)
    ctx.download = None
    ctx.log_channel = tc.conf.LOG_CHANNEL
    ctx.name, u_msg, v_f = ctx.job_val
    ctx.v, ctx.f, ctx.m, ctx.n, au = v_f
    ctx.ani = au[0]
    tc.einfo.uri = au[1]
    if tc.ejob.busy and getattr(tc.ejob, "owner_qid", None) not in (None, ctx.queue_id):
        await tc.asyncio.to_thread(tc.ejob.reset, force=True)
    if not tc.ejob.busy:
        await tc.asyncio.to_thread(tc.ejob.capture_snapshots)
        tc.ejob.owner_qid = ctx.queue_id
        tc.ejob.busy = True
    ctx.param_file = tc.ejob.pending()
    ctx.sender_id, ctx.message = u_msg
    ctx.is_batch = ctx.m[1].lower() == "batch."
    from bot.utils import batch_digest

    batch_digest.start(ctx.queue_id, batch=ctx.is_batch)
    direct_telegram = not tc.einfo.uri and not ctx.is_batch and not tc.einfo.qbit
    can_lookup_source = ctx.chat_id is not None and ctx.source_msg_id is not None
    if not ctx.message or (
        direct_telegram and (getattr(ctx.message, "empty", False) is True or not getattr(ctx.message, "media", None))
    ):
        if can_lookup_source:
            try:
                ctx.message = await tc.asyncio.wait_for(
                    tc.tg_gate.execute(
                        tc.pyro.get_messages, ctx.chat_id, ctx.source_msg_id, max_retries=2,
                        max_wait=5.0, raise_on_flood=False,
                    ),
                    timeout=15,
                )
            except Exception:
                ctx.lookup_error = True
    else:
        try:
            ctx.message._client = tc.pyro
        except Exception:
            pass

    # The gate can return None when it suppresses FloodWait. Telegram returns
    # a Message with empty=True for a confirmed missing message.
    if direct_telegram and can_lookup_source and (ctx.lookup_error or ctx.message is None):
        ctx.lookup_error = True
        ctx.keep_journal_ckpt = ctx.keep_job_map = True
        await tc.asyncio.to_thread(tc.ejob.reset, force=True)
        tc.LOGS.warning(
            "[thing] Transient Telegram lookup failure for queue_id=%s; preserving job in queue",
            ctx.queue_id,
        )
        reason = "Transient Telegram source lookup failure"
        if not await tc.schedule_retry(ctx.queue_id, reason, scope=f"source_chat:{ctx.chat_id}"):
            await tc.record_failure(ctx.queue_id, ctx.name, reason, job_val=ctx.job_val, err_type="TRANSIENT_NET")
            await tc.retire_job(ctx)
        return
    if direct_telegram and ctx.message is not None:
        dc_id = tc.telegram_media_dc(ctx.message)
        if dc_id is not None:
            await tc.update_metadata(ctx.queue_id, dc_id=dc_id)
    source_missing = direct_telegram and (
        getattr(ctx.message, "empty", False) is True or not getattr(ctx.message, "media", None)
    )

    # Batches shenanigans
    if ctx.is_batch:
        tc.einfo.batch = tc.einfo.qbit = True
        ctx.file_name, index, ctx.name = tc.get_downloadable_batch(ctx.queue_id)
        tc.einfo.select = index
        ctx.n = None  # To prevent hell from breaking loose
        if ctx.name is None:
            tc.einfo.batch = None
            await tc.retire_job(ctx)
            await tc.asyncio.sleep(2)
            return

    try:
        from bot.utils.journal_utils import clear_checkpoint as _clear_ckpt_early
        from bot.utils.journal_utils import (
            get_completed_passes,
            load_valid_checkpoint,
            record_checkpoint,
        )

        _completed_passes = await tc.asyncio.to_thread(get_completed_passes,
            ctx.queue_id,
            batch_select=tc.einfo.select,
            source_name=ctx.name,
        )
        if _completed_passes:
            while ctx.param_file and tc._compute_pass_index(tc.ejob) in _completed_passes:
                tc.ejob.done()
                ctx.param_file = tc.ejob.pending()
            if not ctx.param_file:
                tc.LOGS.info(f"[thing] All passes already completed in journal for queue_id={ctx.queue_id}; finalizing.")
                await tc.retire_job(ctx)
                await tc.asyncio.to_thread(_clear_ckpt_early, ctx.queue_id)
                return
        ctx._pass_idx = tc._compute_pass_index(tc.ejob)
        ctx._ckpt = await tc.asyncio.to_thread(load_valid_checkpoint,
            ctx.queue_id,
            pass_index=ctx._pass_idx,
            batch_select=tc.einfo.select,
            source_name=ctx.name,
        )
    except Exception as _ckpt_exc:
        from bot.utils.db_utils import QueueWriteUnknown

        if (
            isinstance(_ckpt_exc, QueueWriteUnknown)
            or ctx.retirement_pending
            or str(_ckpt_exc) == "Database refused retirement"
        ):
            raise
        ctx._pass_idx = tc._compute_pass_index(tc.ejob)
        ctx._ckpt = None

    if ctx._ckpt:
        from bot.utils.journal_utils import (
            CheckpointDeferred,
            verify_checkpoint_integrity,
        )

        try:
            # Legacy uploads use the same input contract as final delivery.
            async def validate_resume(media, *, checkpoint):
                if ctx._ckpt.get("decisions") and media == ctx._ckpt.get("out_path"):
                    return await tc.validate_output_file(media, checkpoint=checkpoint)
                try:
                    await tc.validate_input_file(media, checkpoint=checkpoint)
                except ValueError as error:
                    return False, str(error)
                return True, None

            ctx._ckpt = await verify_checkpoint_integrity(
                ctx._ckpt, validator=validate_resume
            )
        except (CheckpointDeferred, OSError, ValueError) as exc:
            tc.LOGS.warning("Deferring checkpoint %s: %s", ctx.queue_id, exc)
            reason = "Checkpoint verification deferred"
            if await tc.schedule_retry(ctx.queue_id, reason):
                ctx.keep_journal_ckpt = ctx.keep_job_map = True
                await tc.asyncio.sleep(2)
                return
            ctx.keep_journal_ckpt = ctx.keep_job_map = False
            await tc.record_failure(
                ctx.queue_id, ctx.name, reason, job_val=ctx.job_val, err_type="CHECKPOINT"
            )
            await tc.retire_job(ctx)
            return

    checkpoint_has_output = bool(
        ctx._ckpt
        and ctx._ckpt.get("stage") in ctx.post_encode_stages
        and await tc.asyncio.to_thread(tc.file_exists, ctx._ckpt.get("out_path"))
    )
    ctx.resume_without_message = source_missing and checkpoint_has_output
    if source_missing:
        if not ctx.resume_without_message:
            tc.LOGS.error(
                "[thing] Source Telegram media message is missing, deleted, or empty | queue_id=%s",
                ctx.queue_id,
            )
            await tc.record_failure(
                ctx.queue_id, ctx.name, "Source Telegram message was deleted or is empty",
                job_val=ctx.job_val, err_type="SOURCE_GONE",
            )
            await tc.retire_job(ctx)
            await tc.asyncio.sleep(2)
            return
        ctx.message = None

    ctx._variant_fp = None
    if getattr(tc._bot, "reuse_exact_variant", tc.conf.REUSE_EXACT_VARIANT):
        ctx.nani, ctx._job_preset_name, ctx._pre_cmd = await tc.asyncio.to_thread(tc._resolve_encode_template,
            ctx.queue_id, ctx.param_file
        )
        try:
            ctx._variant_fp = tc.exact_variant_recipe(
                ctx.queue_id, ctx.job_val, ctx.nani, ctx._job_preset_name, ctx.message
            )
        except (TypeError, ValueError, OSError):
            ctx._variant_fp = None
    if ctx._variant_fp and not ctx._ckpt:
        from bot import bot_id
        from bot.utils.history_utils import lookup_exact_variant_receipt
        from bot.workers.uploaders.coordinator import UploadResult, deliver_cached_variant
        from bot.workers.uploaders.receipts import DeliveryReceipts

        media = getattr(ctx.message, "video", None) or getattr(
            ctx.message, "document", None
        )
        receipt = lookup_exact_variant_receipt(
            media.file_unique_id, ctx._variant_fp, bot_id=int(bot_id)
        )
        delivery = DeliveryReceipts(ctx.queue_id, f"cached:{ctx._variant_fp}", ctx._pass_idx, tc.einfo.select)
        if delivery.confirmed("telegram", ctx.chat_id):
            await tc.retire_job(ctx)
            return
        if receipt:
            spoiler = (tc._bot.queue_meta.get(ctx.queue_id) or {}).get("spoiler")
            if spoiler is None:
                spoiler = getattr(tc._bot, "spoiler_mode", tc.conf.UVS)
            await delivery.begin("telegram", ctx.chat_id)
            try:
                delivered = await deliver_cached_variant(
                    ctx.message, ctx.chat_id, receipt, sender_id=ctx.sender_id,
                    spoiler=bool(spoiler), raise_on_error=True,
                )
            except Exception as exc:
                tc.LOGS.warning(
                    "[thing] Ambiguous cached delivery error for %s; retaining pending receipt for reconciliation: %s",
                    ctx.queue_id, exc,
                )
                await delivery.finish(
                    "telegram", ctx.chat_id,
                    UploadResult("telegram", False, "FAILED", receipt_unconfirmed=True, error=str(exc)),
                )
                return
            await delivery.finish(
                "telegram", ctx.chat_id,
                UploadResult("telegram", bool(delivered), "SUCCESS" if delivered else "FAILED", message=delivered),
            )
            if delivered:
                await tc.retire_job(ctx)
                tc._bot.reused_variants = getattr(tc._bot, "reused_variants", 0) + 1
                tc.LOGS.info("[thing] Reused variant for %s · avoided %s input bytes and %.1fs encoding",
                          ctx.queue_id, receipt.get("saved_bytes", 0), float(receipt.get("encode_sec") or 0))
                return

    from bot.utils.disk_governor import minimum_free_gib, reclaim_if_low

    min_free_gb = minimum_free_gib()
    needs_download = not (ctx._ckpt and (ctx._ckpt.get("dl_path") or checkpoint_has_output))
    incoming_bytes = 0
    if min_free_gb > 0 and needs_download:
        for media in (getattr(ctx.message, "video", None), getattr(ctx.message, "document", None)):
            size = getattr(media, "file_size", None)
            if type(size) is int and size > 0:
                incoming_bytes = size
                break

    async def disk_plan(allow_ready_credit):
        active = upload_pipeline.is_active
        credit = 0
        if allow_ready_credit and needs_download and incoming_bytes:
            from bot.workers.downloaders import dl_helpers

            def ready_credit():
                target = tc.safe_join_under("downloads", ctx.name)
                return dl_helpers.prefetch_manager.reusable_ready_bytes(
                    ctx.queue_id, target, incoming_bytes
                )

            try:
                credit = await tc.asyncio.to_thread(ready_credit)
            except Exception as exc:
                # Failure to prove reuse must never skip the full disk guard.
                tc.LOGS.debug(f"[thing] Could not verify ready cache for disk admission: {exc}")
        scratch_bytes = (
            await tc.asyncio.to_thread(upload_pipeline.estimated_split_scratch_bytes)
            if active else 0
        )
        reservations = await tc.asyncio.to_thread(
            _disk_guard_plan, min_free_gb, incoming_bytes,
            needs_download=needs_download, needs_output=not checkpoint_has_output,
            overlap_active=active, scratch_bytes=scratch_bytes,
            reusable_input_bytes=credit,
        )
        return credit, reservations

    # Pre-download disk-space guard (keeps job safely queued & pauses bot cleanly).
    # Account for input, output and Stage 3 split scratch on their actual mounts.
    async def check_disk_admission(*, allow_ready_credit):
        credit = 0
        if min_free_gb <= 0:
            return True, credit
        try:
            credit, reservations = await disk_plan(allow_ready_credit)
            if upload_pipeline.is_active:
                for need in reservations:
                    if need.overlap_extra_gb:
                        await upload_pipeline.ensure_disk_headroom(
                            extra_gb=need.overlap_extra_gb,
                            min_free_gb=need.base_gb,
                            path=need.path,
                            disk_status_fn=tc.get_disk_guard_status,
                        )
                # A completed upload may have reclaimed storage and removed its
                # future split reservation while we waited.
                credit, reservations = await disk_plan(allow_ready_credit)

            for need in reservations:
                required_gb = need.required_gb
                d_guard = await tc.check_disk_guard_fast(
                    tc.get_disk_guard_status, path=need.path, min_free_gb=required_gb,
                )
                if not d_guard["ok"] or d_guard["free_gb"] < required_gb:
                    d_guard = await reclaim_if_low(
                        need.path, required_gb, active_qid=ctx.queue_id,
                        status_fn=tc.get_disk_guard_status, observed=d_guard,
                    )
                if not d_guard["ok"] or d_guard["free_gb"] < required_gb:
                    from bot.utils.webhook_utils import emit
                    emit("disk_guard", free_gb=d_guard["free_gb"], required_gb=required_gb)
                    tc.LOGS.critical(
                        f"[thing] Disk-Space Guard triggered on {need.path}: free={d_guard['free_gb']:.2f} GiB < "
                        f"required={required_gb:.2f} GiB. Pausing bot and preserving job {ctx.queue_id}."
                    )
                    ctx.keep_journal_ckpt = ctx._ckpt is not None
                    ctx.keep_job_map = True
                    alert_html = (
                        f"🚨 <b>Low Disk Space Guard Triggered!</b>\n"
                        f"Storage: <code>{tc.html_escape(need.path)}</code>\n"
                        f"Free space: <code>{d_guard['free_gb']:.2f} GiB</code> "
                        f"(minimum required: <code>{required_gb:.2f} GiB</code>)\n\n"
                        f"Job <code>{tc.html_escape(ctx.name)}</code> was preserved in the queue and bot encoding is paused.\n"
                        f"Use <code>/disk</code> to clean workspace space, then run <code>/pause off</code>."
                    )
                    try:
                        l_msg = await tc.bc_msg(alert_html, parse_mode="html")
                    except Exception:
                        l_msg = []
                    try:
                        tc.entime.pause_indefinitely(l_msg)
                    except Exception:
                        pass
                    return False, credit
        except Exception as _dg_exc:
            tc.LOGS.warning(f"[thing] Disk guard check failed (continuing): {_dg_exc}")
        return True, credit

    admitted, credited_input_bytes = await check_disk_admission(allow_ready_credit=True)
    if not admitted:
        return

    ctx.quiet_mode = tc._is_quiet_mode()
    if ctx.quiet_mode:
        ctx.msg_p = None
        ctx.msg_t = None
        await tc._update_quiet_dashboard(ctx.chat_id, active_name=ctx.name, stage="Downloading", force=False)
    else:
        ctx.msg_p = await tc.tg_gate.send_status_message(ctx.chat_id, ctx.message, "`Waiting for download handler…`")
        ctx.msg_t = ctx.msg_p

    # Extract canonical chat and message identifiers across Pyrogram, wzgram, and Telethon
    if ctx.msg_p:
        ctx.target_c_id = tc.extract_chat_id(ctx.msg_p, fallback=ctx.chat_id)
        target_m_id = tc.extract_message_id(ctx.msg_p, fallback=ctx.source_msg_id)
    else:
        ctx.target_c_id = tc.extract_chat_id(ctx.message, fallback=ctx.chat_id)
        if isinstance(msg_id, str) and msg_id.strip():
            target_m_id = msg_id.strip()
        else:
            target_m_id = tc.extract_message_id(ctx.message, fallback=ctx.source_msg_id)

    # If chat ID or message ID genuinely cannot be resolved, fail the job once with clear diagnostic
    if ctx.target_c_id is None or target_m_id is None:
        tc.LOGS.error(
            f"[thing] FATAL: Could not resolve valid chat_id or message_id for job | "
            f"queue_id={ctx.queue_id} | msg_p={ctx.msg_p} | target_c_id={ctx.target_c_id} | target_m_id={target_m_id}"
        )
        await tc.retire_job(ctx)
        await tc.asyncio.sleep(2)
        return

    tc.ejob.id = ctx._id = f"{ctx.target_c_id}:{target_m_id}"
    ctx.sender_id_num = ctx.sender_id
    if not ctx.sender_id_num or str(ctx.sender_id_num).startswith("-100"):
        ctx.sender_id_num = 777000
    else:
        try:
            ctx.sender_id_num = int(ctx.sender_id_num)
        except Exception:
            ctx.sender_id_num = 777000

    try:
        ctx.sender = await tc.tg_gate.get_cached_user(tc.pyro, ctx.sender_id_num)
    except Exception:
        ctx.sender = None

    if not ctx.sender:
        class _FallbackSender:
            def __init__(self, uid):
                self.id = uid
                self.first_name = f"User {uid}"
                self.username = None

            def mention(self, style="md"):
                return f"[{self.first_name}](tg://user?id={self.id})"

        ctx.sender = _FallbackSender(ctx.sender_id_num)

    ctx.op = None
    if ctx.chat_id == ctx.log_channel:
        try:
            await tc.tg_gate.execute(
                tc.tele.send_message,
                ctx.log_channel,
                "**#WARNING: Logging disabled!**\nReason: `Encoding in log_channel`",
                max_retries=1,
                max_wait=5.0,
                raise_on_flood=False,
            )
        except Exception:
            pass
    elif ctx.log_channel:
        try:
            ctx.op = await tc.tg_gate.execute(
                tc.tele.send_message,
                ctx.log_channel,
                f"[{ctx.sender.first_name}](tg://user?id={ctx.sender_id_num}) `Currently Downloading A Video…`",
                max_retries=1,
                max_wait=5.0,
                raise_on_flood=False,
            )
        except Exception:
            ctx.op = None

    try:
        ctx.dl = await tc.asyncio.to_thread(tc.safe_join_under, "downloads", ctx.name)
        if upload_pipeline.is_active and ctx.dl:
            await upload_pipeline.wait_if_path_conflicts(ctx.dl)
        if tc.einfo.uri:
            if ctx.m[0] == "qbit":
                tc.einfo.qbit = True
                if ctx.m[1].split()[0].lower() == "select.":
                    tc.einfo.select = int(ctx.m[1].split()[1])

        _ckpt_stage = str((ctx._ckpt or {}).get("stage") or "").upper()
        _ckpt_has_dl = bool(ctx._ckpt and ctx._ckpt.get("dl_path") and await tc.asyncio.to_thread(tc.file_exists, ctx._ckpt["dl_path"]))
        _ckpt_has_out = bool(
            ctx._ckpt
            and _ckpt_stage in ctx.post_encode_stages
            and ctx._ckpt.get("out_path")
            and await tc.asyncio.to_thread(tc.file_exists, ctx._ckpt["out_path"])
        )
        if ctx._ckpt and (_ckpt_has_dl or _ckpt_has_out):
            if ctx._ckpt.get("dl_path"):
                ctx.dl = ctx._ckpt["dl_path"]
            ctx.resume.stage = ctx._ckpt.get("stage")
            ctx.resume.output = (
                ctx._ckpt.get("out_path") if _ckpt_stage in ctx.post_encode_stages else None
            )
            ctx.resume.delivered = (
                {str(t).lower() for t in (ctx._ckpt.get("uploaded_targets") or []) if t}
                if _ckpt_stage in ctx.post_encode_stages
                else set()
            )
            _prev_dl = getattr(tc.ejob, "prev_dl_client", None)
            if _prev_dl is not None and _ckpt_has_dl:
                ctx.download = _prev_dl
                try:
                    _prev_p = getattr(_prev_dl, "path", None)
                    if _prev_p and tc.os.path.abspath(str(_prev_p)) == tc.os.path.abspath(str(ctx.dl)):
                        ctx.using_cached_self = True
                except OSError:
                    pass
            tc.einfo.cached_dl = True
            ctx.download_ready = True
            ctx.sdt = tc.time.time()
            tc.LOGS.info(
                f"[journal] Resuming queue_id={ctx.queue_id} from {ctx.resume.stage} checkpoint "
                f"(dl={ctx.dl}, dl_present={_ckpt_has_dl})"
            )
            if ctx.msg_p:
                try:
                    await tc.tg_gate.safe_edit_message(
                        ctx.msg_p,
                        f"<b>♻️ Resuming from <code>{tc.html_escape(ctx.resume.stage)}</code> checkpoint…</b>",
                        force=True,
                        parse_mode="html",
                        priority=tc.tg_gate.PRIORITY_HIGH,
                    )
                except Exception:
                    pass
        else:
            if await tc.cache_dl(check=True, active_queue_id=ctx.queue_id):
                raise (tc.AlreadyDl)

            # The exact ready entry was evicted/cancelled after admission.
            # Before starting a real new download, reserve its full bytes.
            if credited_input_bytes:
                admitted, _ = await check_disk_admission(allow_ready_credit=False)
                if not admitted:
                    return

            ctx.sdt = tc.time.time()
            if ctx.msg_p and (tc.einfo.uri or tc.einfo.qbit):
                try:
                    await tc.tg_gate.safe_edit_message(
                        ctx.msg_p,
                        "`Starting download…`",
                        priority=tc.tg_gate.PRIORITY_LOW,
                    )
                except Exception:
                    pass
            ctx.download = tc.downloader(
                ctx.sender_id_num, ctx.op, ctx._id, uri=tc.einfo.uri, dl_info=True, qbit=tc.einfo.qbit
            )
            from bot.utils.source_session_manager import (
                AUTH_META_KEYS,
                is_queue_meta_auth_required,
            )

            _job_meta = tc._bot.queue_meta.get(ctx.queue_id) or {}
            _auth_req = is_queue_meta_auth_required(_job_meta)
            if ctx.m[0] == "yt-dlp":
                ctx.download.cover_mode = _job_meta.get("video_cover_mode")
                ctx.download.yt_height = (
                    _job_meta.get("yt_height")
                    or getattr(tc._bot, "ytdlp_default_quality", "best")
                    or "best"
                )
                ctx.download.uri = tc.einfo.uri
                if isinstance(_job_meta, dict) and _job_meta.get("yt_title"):
                    ctx.download.dashboard_progress.display_name = str(_job_meta["yt_title"])
            ctx.download._sender = ctx.sender
            ctx.download.queue_id = ctx.queue_id
            if _auth_req:
                ctx.download.auth_required_meta = {
                    k: _job_meta[k] for k in AUTH_META_KEYS if k in _job_meta
                }
            if _auth_req and (tc.einfo.qbit or not str(tc.einfo.uri or "").lower().startswith("https://")):
                ctx.download.download_error = "unauthorized_source"
                downloaded = None
            else:
                downloaded = await ctx.download.start(
                    ctx.name, None, ctx.message, ctx.msg_p, select=tc.einfo.select
                )
            cooldown_only = (getattr(ctx.download, "host_cooldown_deferred", False) is True
                             and not ctx.download.is_cancelled)
            if (ctx.download.is_cancelled or ctx.download.download_error) and not cooldown_only:
                f_msg = await tc.report_failed_download(ctx.download, ctx.msg_p, ctx.name, ctx.sender_id_num)
                if ctx.op and f_msg:
                    f_text = getattr(getattr(f_msg, "text", None), "markdown", None) or getattr(f_msg, "text", str(f_msg))
                    try:
                        await tc.tg_gate.execute(
                            tc.pyro.edit_message_text,
                            ctx.log_channel,
                            ctx.op.id,
                            f"[{ctx.sender.first_name}'s](tg://user?id={ctx.sender_id_num}) {f_text}",
                            max_retries=1,
                            max_wait=5.0,
                            raise_on_flood=False,
                        )
                    except Exception:
                        pass
            if not downloaded or ctx.download.is_cancelled:
                if not ctx.download.is_cancelled:
                    reason = getattr(ctx.download, "download_error", None) or "Download failed or empty file"
                    dl_meta = getattr(ctx.download, "download_error_meta", None)
                    fail_meta_kw = {}
                    if isinstance(dl_meta, dict):
                        for key in (
                            "error_category",
                            "evidence_code",
                            "http_status",
                            "extractor",
                            "ytdlp_version",
                            "stage",
                            "phase",
                            "exc_class",
                            "elapsed_ms",
                            "stage_timings",
                        ):
                            val = dl_meta.get(key)
                            if val not in (None, ""):
                                fail_meta_kw[key] = val
                    from bot.utils.host_circuit_breaker import anomaly_brake
                    from bot.utils.host_telemetry import normalize_host
                    from .transcode_retry import download_retry_scope, recovery_category

                    dc_id = (tc._bot.queue_meta.get(ctx.queue_id) or {}).get("dc_id")
                    source = str(tc.einfo.uri or "")
                    host = normalize_host(source) if source.startswith(("http://", "https://")) else None
                    rec_cat_now = recovery_category(
                        reason,
                        "DOWNLOAD",
                        error_category=fail_meta_kw.get("error_category"),
                        http_status=fail_meta_kw.get("http_status"),
                        evidence_code=fail_meta_kw.get("evidence_code"),
                    )
                    scope = download_retry_scope(
                        reason,
                        dc_id,
                        host,
                        queue_meta=(tc._bot.queue_meta.get(ctx.queue_id) or _job_meta),
                        error_category=fail_meta_kw.get("error_category"),
                        http_status=fail_meta_kw.get("http_status"),
                        evidence_code=fail_meta_kw.get("evidence_code"),
                    )
                    is_auth_job = bool(
                        _auth_req or getattr(ctx.download, "authorized_source_used", False)
                    )
                    brake_deferred = False
                    if not cooldown_only and not is_auth_job and host and host != "unknown":
                        brake_cat = str(fail_meta_kw.get("error_category") or rec_cat_now or "failed").strip().lower()
                        confirmed_perm = (
                            rec_cat_now == "permanent_source_gone"
                            and brake_cat == "expired_or_404"
                        )
                        brake_action = anomaly_brake.record_failure(
                            host,
                            brake_cat,
                            confirmed_permanent=confirmed_perm,
                        )
                        brake_deferred = bool(brake_action.get("host_deferred"))
                        if brake_deferred:
                            tc.LOGS.warning(
                                "[anomaly_brake] deferring host=%s category=%s streak=%d cooldown_s=%.0f",
                                host,
                                brake_cat,
                                brake_action.get("host_streak", 0),
                                float(brake_action.get("cooldown_s") or 0.0),
                            )
                        if brake_action.get("pause_global"):
                            if not tc.entime.ind_pause:
                                tc.entime.pause_indefinitely()
                            tc.LOGS.warning(
                                "[anomaly_brake] multi-host same-category failure burst category=%s streak=%d; "
                                "new acquisition paused (active encodes, queue, and failure records preserved).",
                                brake_cat,
                                brake_action.get("global_streak", 0),
                            )
                    if scope is not None:
                        retry_kwargs = {"cooldown_only": True} if cooldown_only else {}
                        if await tc.schedule_retry(ctx.queue_id, reason, scope=scope, **retry_kwargs):
                            ctx.keep_job_map = True
                            return
                    if cooldown_only:
                        retry_dec = "defer_cooldown"
                    elif brake_deferred:
                        retry_dec = "defer_anomaly_brake"
                    elif rec_cat_now == "permanent_source_gone":
                        retry_dec = "park_permanent_gone"
                    elif rec_cat_now == "auth_or_policy":
                        retry_dec = "park_auth_policy"
                    elif rec_cat_now == "session_expired":
                        retry_dec = "park_session_expired"
                    elif rec_cat_now == "source_review":
                        retry_dec = "park_source_review"
                    else:
                        retry_dec = "park_unretryable"
                    fail_meta_kw["retry_decision"] = retry_dec
                    await tc.record_failure(
                        ctx.queue_id,
                        ctx.name,
                        reason,
                        job_val=ctx.job_val,
                        timeline_job_id=ctx._id,
                        err_type="DOWNLOAD",
                        **fail_meta_kw,
                    )
                    tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
                await tc.retire_job(ctx)
                await tc.asyncio.sleep(2)
                return
            source_ok = str(tc.einfo.uri or "")
            if (
                source_ok.startswith(("http://", "https://"))
                and not _auth_req
                and not getattr(ctx.download, "authorized_source_used", False)
            ):
                from bot.utils.host_circuit_breaker import anomaly_brake
                from bot.utils.host_telemetry import normalize_host

                anomaly_brake.record_success(normalize_host(source_ok))
            ctx.dl = ctx.download.path
            await _hydrate_job_name_if_provisional(ctx)
            ctx.download_ready = True
            if ctx.msg_p:
                try:
                    await tc.tg_gate.safe_edit_message(
                        ctx.msg_p,
                        "`Download complete. Preparing encode…`",
                        buttons=[],
                        priority=tc.tg_gate.PRIORITY_NORMAL,
                        force=True,
                    )
                except Exception:
                    pass
    except tc.AlreadyDl:
        tc.einfo.cached_dl = True
        msg_r = None
        if ctx.msg_p or ctx.message:
            try:
                msg_r = await tc.reply_message(ctx.msg_p or ctx.message, "`Waiting for caching to complete.`")
            except Exception:
                pass
        ctx.sdt = tc.time.time()
        ctx.download = tc.ejob.prev_dl_client
        _prev_dl_p = tc._prev_pass_dl_paths.pop(ctx.queue_id, None) if ctx.queue_id is not None else None
        ctx.dl = ctx.download.path if ctx.download else (_prev_dl_p or ctx.dl)
        ctx.using_cached_self = bool(ctx.download is not None and ctx.dl and getattr(ctx.download, "path", None) == ctx.dl)
        ctx.used_prefetch = ctx.download is None
        rslt = await tc.get_cached(
            ctx.dl,
            ctx.sender,
            ctx.sender_id_num,
            ctx.msg_t,
            ctx.op,
            # A previous pass's exact queue-owned input may have no
            # downloader object (e.g. a promoted prefetch). Preserve its
            # self-cache receipt rather than treating it as a new lookahead.
            queue_id=ctx.queue_id if ctx.used_prefetch and not _prev_dl_p else None,
        )
        if msg_r:
            try:
                await msg_r.delete()
            except Exception:
                pass
        if rslt is False:
            if ctx.msg_p:
                try:
                    await ctx.msg_p.delete()
                except Exception:
                    pass
            await ctx.op.delete() if ctx.op else None
            attempts = tc._job_attempts.get(ctx.queue_id, 0) + 1
            if ctx.queue_id is not None and attempts < tc.MAX_JOB_RETRIES:
                tc._job_attempts[ctx.queue_id] = attempts
                ctx.keep_ejob_state = True
                ctx.keep_cached_download = False
                ctx.keep_job_map = True
                if getattr(tc.ejob, "prev_dl_client", None) is ctx.download:
                    tc.ejob.prev_dl_client = None
                tc.cancel_prefetch(target_qid=ctx.queue_id)
            else:
                tc._job_attempts.pop(ctx.queue_id, None)
                await tc.record_failure(
                    ctx.queue_id,
                    ctx.name,
                    "Cached download unavailable",
                    job_val=ctx.job_val,
                    timeline_job_id=ctx._id,
                    err_type="DOWNLOAD",
                )
                tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
                await tc.retire_job(ctx)
            return
        ctx.download_ready = True
    except Exception as _exc:
        from bot.utils.db_utils import QueueWriteUnknown
        from bot.workers.uploaders.receipts import DeliverySettlementError

        if (
            isinstance(_exc, (tc.FailedRecordPersistenceError, DeliverySettlementError, QueueWriteUnknown))
            or ctx.retirement_pending
            or str(_exc) in ("Database refused retry", "Database refused retirement")
        ):
            raise
        await tc.logger(_exc)
        await tc.record_failure(
            ctx.queue_id,
            ctx.name,
            f"{type(_exc).__name__}: {_exc}",
            job_val=ctx.job_val,
            timeline_job_id=ctx._id,
            err_type="DOWNLOAD",
        )
        tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
        await tc.retire_job(ctx)
        if ctx.download and tc.conf.COMP_MODE:
            ctx.download.un_register(True)
            ctx.download_unregistered = True
        return
    ctx.edt = tc.time.time()
    ctx.dtime = tc.tf(ctx.edt - ctx.sdt)
    if (not ctx.resume.stage or ctx.resume.stage == "DOWNLOADED") and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
        try:
            await tc.asyncio.to_thread(record_checkpoint,
                ctx.queue_id,
                "DOWNLOADED",
                pass_index=ctx._pass_idx,
                dl_path=ctx.dl,
                batch_select=tc.einfo.select,
                source_name=ctx.name,
            )
        except Exception:
            pass
    if ctx.dl and not ctx.resume.stage:
        await _advise_downloaded_file_cache(ctx.dl)

    return True


async def _hydrate_job_name_if_provisional(ctx: tc.TranscodeJob) -> str | None:
    """Promote provisional/synthetic job names to real extracted titles without changing qid or dedup keys."""
    from bot.utils import media_naming
    from bot.utils.queue_utils import QueueSnapshot, bump_queue_version

    if not ctx.download or not ctx.dl:
        return None
    resolved = getattr(ctx.download, "resolved_meta", None)
    resolved_meta = dict(resolved) if isinstance(resolved, dict) else {}
    cd_header = getattr(ctx.download, "content_disposition", None) or resolved_meta.get("content_disposition")
    aria_name = getattr(ctx.download, "file_name", None)
    extracted_title = resolved_meta.get("title")
    if not extracted_title and not cd_header and aria_name and aria_name != ctx.name:
        if not media_naming.is_provisional_name(aria_name):
            extracted_title = aria_name
    if not extracted_title and not cd_header and not resolved_meta:
        return None

    meta_updates: dict[str, object] = {}
    if resolved_meta.get("id"):
        meta_updates["yt_id"] = str(resolved_meta["id"]).strip()[:120]
    if resolved_meta.get("extractor"):
        meta_updates["yt_extractor"] = str(resolved_meta["extractor"]).strip()[:80]
    if resolved_meta.get("title"):
        meta_updates["yt_title"] = str(resolved_meta["title"]).strip()[:200]
    if resolved_meta.get("uploader"):
        meta_updates["yt_uploader"] = str(resolved_meta["uploader"]).strip()[:120]
    dur = resolved_meta.get("duration")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > 0:
        meta_updates["media_seconds"] = float(dur)

    existing_meta = dict((getattr(tc._bot, "queue_meta", None) or {}).get(ctx.queue_id) or {})
    dl_dir = os.path.dirname(str(ctx.dl)) or "downloads"
    disk_ext = os.path.splitext(str(ctx.dl))[1].lower()
    raw_meta_ext = str(resolved_meta.get("ext") or "").strip().lower()
    media_ext = (
        disk_ext
        if disk_ext in media_naming.VIDEO_EXTENSIONS
        else (f".{raw_meta_ext.lstrip('.')}" if raw_meta_ext else None)
    )

    def _disk_names() -> set[str]:
        try:
            cur_base = os.path.basename(str(ctx.dl))
            return {n for n in os.listdir(dl_dir) if n != cur_base}
        except OSError:
            return set()

    existing_names = await tc.asyncio.to_thread(_disk_names)
    async with tc.queue_lock:
        for qid_other, entry_other in (getattr(tc._bot, "queue", None) or {}).items():
            if qid_other != ctx.queue_id and isinstance(entry_other, (list, tuple)) and entry_other:
                existing_names.add(str(entry_other[0]))
        cur_meta = (getattr(tc._bot, "queue_meta", None) or {}).get(ctx.queue_id)
        if isinstance(cur_meta, dict):
            existing_meta = dict(cur_meta)

    hydrated = media_naming.resolve_hydrated_filename(
        ctx.name,
        force_name=ctx.n,
        meta=existing_meta,
        extracted_title=str(extracted_title) if extracted_title else None,
        content_disposition=str(cd_header) if cd_header else None,
        extractor=str(resolved_meta.get("extractor") or "") or None,
        video_id=str(resolved_meta.get("id") or existing_meta.get("yt_id") or "") or None,
        media_ext=media_ext,
        existing_names=existing_names,
    )

    renamed_dl = ctx.dl
    if hydrated:
        new_dl = await tc.asyncio.to_thread(tc.safe_join_under, dl_dir, hydrated)
        old_abs = os.path.abspath(str(ctx.dl))
        new_abs = os.path.abspath(str(new_dl))
        if old_abs != new_abs:
            def _move_file() -> bool:
                if os.path.exists(new_dl):
                    return False
                if os.path.exists(ctx.dl):
                    os.replace(ctx.dl, new_dl)
                    return True
                return False

            try:
                moved = await tc.asyncio.to_thread(_move_file)
                if moved:
                    renamed_dl = new_dl
                elif await tc.asyncio.to_thread(os.path.exists, new_dl):
                    # Collision appeared on disk; keep existing path safely rather than clobbering.
                    hydrated = None
            except OSError as exc:
                tc.LOGS.debug("[naming] Could not rename downloaded file to %r: %s", hydrated, exc)
                hydrated = None

    if hydrated:
        old_name = ctx.name
        ctx.name = hydrated
        ctx.dl = renamed_dl
        ctx.download.file_name = hydrated
        ctx.download.path = renamed_dl
        slot = getattr(ctx.download, "dashboard_progress", None)
        if slot is not None:
            slot.display_name = hydrated
        if isinstance(ctx.job_val, list) and ctx.job_val:
            ctx.job_val = [hydrated, *ctx.job_val[1:]]
        elif isinstance(ctx.job_val, tuple) and ctx.job_val:
            ctx.job_val = (hydrated, *ctx.job_val[1:])
        meta_updates["name_provisional"] = False
        tc.LOGS.info("[naming] Hydrated job title qid=%s: %r -> %r", ctx.queue_id, old_name, hydrated)

    if hydrated or meta_updates:
        async with tc.queue_lock:
            q_map = getattr(tc._bot, "queue", None)
            qm_map = getattr(tc._bot, "queue_meta", None)
            if isinstance(q_map, dict) and ctx.queue_id in q_map:
                before = QueueSnapshot()
                entry = q_map[ctx.queue_id]
                if hydrated and isinstance(entry, list) and entry:
                    q_map[ctx.queue_id] = [hydrated, *entry[1:]]
                elif hydrated and isinstance(entry, tuple) and entry:
                    q_map[ctx.queue_id] = (hydrated, *entry[1:])
                if isinstance(qm_map, dict):
                    merged = dict(qm_map.get(ctx.queue_id) or {})
                    for k, v in meta_updates.items():
                        if k == "name_provisional" or not merged.get(k):
                            merged[k] = v
                    qm_map[ctx.queue_id] = merged
                bump_queue_version()
                if not await before.persist(tc.save2db):
                    tc.LOGS.warning("[naming] Failed to persist hydrated metadata for qid=%s", ctx.queue_id)
    return hydrated
