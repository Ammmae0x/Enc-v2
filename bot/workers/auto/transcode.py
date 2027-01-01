from contextvars import ContextVar
from dataclasses import dataclass, field
import asyncio
import copy
import gc
import hashlib
import json
import os
import random
import shlex
import subprocess
import time
import uuid
from os.path import split as path_split
from os.path import splitext as split_ext
from shutil import copy2 as copy_file
from typing import Any, Dict, Optional

from bot import LOGS, ffmpeg_file, mux_file, pyro, queue_lock, tele
from bot.config import _bot, conf
from bot.others.exceptions import AlreadyDl
from bot.startup.before import entime
from bot.utils.ani_utils import custcap, dynamicthumb, f_post, parse, qparse_t
from bot.utils.batch_utils import (
    get_batch_list,
    get_downloadable_batch,
    mark_file_as_done,
)
from bot.utils.bot_utils import (
    atomic_write_text,
    get_bqueue,
    get_pause_status,
    get_queue,
    get_var,
    hbs,
    sync_to_async,
    track_background_task,
    u_cancelled,
)
from bot.utils.bot_utils import enc_canceller as e_cancel
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.bot_utils import time_formatter as tf
from bot.utils.db_utils import save2db, save2db_queue_and_batches, schedule_mongo_mirror
from bot.utils.history_utils import record_encode_history
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    bc_msg,
    edit_message,
    enpause,
    extract_chat_id,
    extract_message_id,
    get_cached,
    reply_message,
    report_encode_status,
    report_failed_download,
)
from bot.utils.os_utils import (
    check_disk_guard_fast,
    file_exists,
    get_disk_guard_status,
    get_file_duration,
    info,
    pos_in_stm,
    s_remove,
    safe_join_under,
    size_of,
    validate_input_file,
    validate_output_file,
)
from bot.utils.preset_utils import (
    resolve_job_preset_command,
    resolve_night_preset_override,
)
from bot.utils.queue_utils import resolve_source_msg_id
from bot.utils.sample_utils import probe_media_details
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.track_utils import (
    apply_map_override,
    clear_job_map_override,
    peek_effective_job_map,
)
from bot.utils.ui_utils import clamp_telegram_caption, html_escape, ui_button
from bot.workers.downloaders.dl_helpers import (
    cache_dl,
    cancel_prefetch,
    clear_self_cache,
)
from bot.workers.downloaders.download import Downloader as downloader
from bot.workers.encoders.encode import Encoder as encoder
from bot.workers.encoders.encode import (
    _classify_stderr,
    apply_cgroup_tune,
    build_low_memory_command,
    detect_already_encoded_duplicate,
    detect_hw_encoder_failure,
    detect_oom_failure,
    evaluate_output_bloat,
    maybe_prepare_smart_remux,
    rewrite_hw_to_sw_command,
)
from bot.workers.uploaders.coordinator import (
    cleanup_split_upload_state,
    upload_to_all,
)
from bot.workers.uploaders.dump import dumpdl

from .transcode_delivery import (
    QUIET_MILESTONE_INTERVAL,
    _build_effective_job_caption,
    _build_mission_recap_card,
    _ensure_quiet_stats,
    _ensure_run_session,
    _is_quiet_mode,
    _maybe_send_quiet_digest,
    _maybe_send_quiet_milestone_digest,
    _maybe_send_run_recap,
    _record_quiet_job_outcome,
    _reset_run_session,
    _update_quiet_dashboard,
    evaluate_larger_output_policy,
    forward_,
    job_lineage,
)
from .transcode_prep import (
    _build_ffmpeg_cmd,
    _build_ffmpeg_exec,
    _compute_another_subs,
    _compute_pass_index,
    _disambiguate_protected_out_path,
    _ensure_nonblocking_ffmpeg_args,
    _ensure_nonblocking_ffmpeg_shell,
    _evaluate_post_probe_autorules,
    _extract_map_kept_stream_indices,
    _extract_target_codec,
    _find_ffmpeg_binary_index,
    _format_shell_placeholder_value,
    _has_unquoted_shell_syntax,
    _quote_unquoted_shell_arg,
    _reconcile_track_dispositions_for_map,
    _resolve_effective_parse_name,
    _resolve_encode_template,
    _shell_safe_meta,
    _substitute_shell_template,
    another,
    exact_variant_recipe,
    execute_encode_with_fallback,
    telegram_media_dc,
)
from .transcode_retry import (
    reset_terminal_receipt,
    terminal_retirement_guard,
    FailedRecordPersistenceError,
    _deserialize_failed_job_record,
    _job_failure_scopes,
    _prepare_retry_state,
    _record_failed_job,
    record_failure,
    _retry_number,
    _retry_record,
    _serialize_failed_job_record,
    _stagger_retry_scope,
    classify_failure_category,
    defer_retry,
    get_next_processable_job,
    get_next_retry_wake_seconds,
    load_failed_jobs_from_disk,
    persist_failed_jobs,
    retry_attempts,
    retry_deadlines,
    retry_eligible_at,
    upload_retry_scope,
)
from .transcode_state import ResumeState

thumb2 = "thumb2.jpg"


_SRC_TOK = "__ENC_SRC_TOKEN__"
_DST_TOK = "__ENC_DST_TOKEN__"
_EP_TOK = "__ENC_EP_TOKEN__"
_META_TOK = "__ENC_META_TOKEN__"
_SHELL_OPS = {";", "|", "||", "&", "&&", ">", ">>", "<", "<<", "(", ")"}


import re as _re

_FFMPEG_WRAPPERS = frozenset({"env", "nice", "ionice", "chrt", "taskset", "nohup"})


_job_attempts: dict[Any, int] = {}
MAX_JOB_RETRIES: int = 2


_retiring = ContextVar("retiring", default=False)


async def retire_job(ctx, *, force=True):
    """Advance the pass or retire the job. Publish completion only after the durable write."""
    from bot import batch_lock
    from bot.utils.db_utils import after_queue_write_reconciles
    from bot.utils.queue_utils import QueueSnapshot
    from bot.workers.uploaders.receipts import remove_finished_selection

    qid = ctx.queue_id
    async with queue_lock, batch_lock, terminal_retirement_guard(qid):
        before = QueueSnapshot(deleting=True)
        previous_pass = copy.copy(ejob.ins), ejob.busy, einfo.batch
        was_queued = qid in before.queue
        retired = before.meta.get(qid) or {}

        async def finalize():
            if was_queued and qid not in _bot.queue:
                _finish_skip(qid, retired.get("file_unique_id"))
                if retired.get("web_subtitle"):
                    from bot.utils.file_io import file_io
                    from bot.utils.web_subs import discard

                    await file_io(discard, retired)

        token = _retiring.set(True)
        try:
            if qid in _bot.queue_meta:
                _bot.queue_meta[qid] = dict(_bot.queue_meta[qid])
                _bot.queue_meta[qid].pop("retry", None)
            if qid in _bot.batch_queue:
                info, flags = _bot.batch_queue[qid]
                _bot.batch_queue[qid] = [info, dict(flags)]
            _job_attempts.pop(qid, None)
            skip(qid, force=force)
            if force or einfo.select is not None:
                mark_file_as_done(einfo.select, qid)
            batch = _bot.batch_queue.get(qid)
            if (qid in _bot.queue_meta and batch and einfo.select is not None
                    and batch[1].get(einfo.select) == 2):
                remove_finished_selection(_bot.queue_meta[qid], einfo.select)
            if await save2db_queue_and_batches() is False:
                raise RuntimeError("Database refused retirement")
        except BaseException as exc:
            outcome = getattr(exc, "outcome", "failed")
            if outcome == "committed":
                await finalize()
            else:
                ctx.keep_job_map = ctx.keep_journal_ckpt = True
                if outcome == "unknown":
                    ctx.retirement_pending = True
                    after_queue_write_reconciles(finalize)
                else:
                    before.restore()
                    ejob.ins, ejob.busy, einfo.batch = previous_pass
            raise
        finally:
            _retiring.reset(token)
        await finalize()


async def update_metadata(qid, **values):
    from bot.utils.queue_utils import persist_queue_metadata_locked

    if not values:
        return
    async with queue_lock:
        if qid not in _bot.queue:
            return
        updated = {**(_bot.queue_meta.get(qid) or {}), **values}
        if not await persist_queue_metadata_locked(qid, updated, save2db):
            LOGS.warning("Rolled back metadata for %s", qid)


async def schedule_retry(qid, reason, *, scope="job", include_batches=False, cooldown_only=False):
    from bot import batch_lock
    from bot.utils.queue_utils import QueueSnapshot

    async with queue_lock, batch_lock:
        before = QueueSnapshot(deleting=True)
        for mapping in (_scope_cooldowns, _scope_reentry):
            before.snapshots.append((mapping, mapping.copy()))
        if qid in _bot.queue_meta:
            _bot.queue_meta[qid] = dict(_bot.queue_meta[qid])
        if not defer_retry(qid, reason, scope=scope, **({"cooldown_only": True} if cooldown_only is True else {})):
            before.restore()
            return False
        if not await before.persist(save2db_queue_and_batches if include_batches else save2db):
            raise RuntimeError("Database refused retry")
        from bot.utils.operations_audit import record

        record("auto_recovery")
        return True


def skip(queue_id, force=False, *, touch_ejob: bool = True, defer_completion: bool = False):
    if touch_ejob:
        ejob.busy = True
        if force:
            ejob.complete()
            einfo.batch = None
        else:
            ejob.done()
            if ejob.pending():
                return
            if einfo.batch:
                return
    _job_attempts.pop(queue_id, None)
    if isinstance(queue_id, tuple) and len(queue_id) == 2:
        _job_attempts.pop(f"{queue_id[0]}:{queue_id[1]}", None)
        _job_attempts.pop(str(queue_id), None)
    bqueue = get_bqueue()
    queue = get_queue()
    try:
        bqueue.pop(queue_id, None)
        if isinstance(queue_id, tuple) and len(queue_id) == 2:
            bqueue.pop(f"{queue_id[0]}:{queue_id[1]}", None)
            bqueue.pop(str(queue_id), None)
    except Exception:
        pass
    try:
        queue.pop(queue_id, None)
        if isinstance(queue_id, tuple) and len(queue_id) == 2:
            queue.pop(f"{queue_id[0]}:{queue_id[1]}", None)
            queue.pop(str(queue_id), None)
    except Exception:
        pass
    popped_uid = None
    try:
        meta_map = getattr(_bot, "queue_meta", None)
        if isinstance(meta_map, dict):
            popped_meta = meta_map.pop(queue_id, None)
            if isinstance(popped_meta, dict):
                popped_uid = popped_meta.get("file_unique_id")
    except Exception:
        pass
    if defer_completion or _retiring.get():
        return
    _finish_skip(queue_id, popped_uid)


def _finish_skip(queue_id, popped_uid=None):
    try:
        from bot.workers.handlers.queue import remove_active_queue_uid

        remove_active_queue_uid(queue_id, popped_uid)
    except Exception:
        pass
    try:
        from bot.utils.queue_query import record_completed_qid

        record_completed_qid(queue_id)
    except Exception:
        pass
    _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1


_MAX_FAILED_JOBS = 200
FAILED_JOBS_FILE = ".failed_jobs.json"


async def _wait_if_paused_for_encode(status_msg: Any = None) -> None:
    """Pause safely before FFmpeg spawn or post-encode using status/log msg, never user media."""
    if not _bot.paused:
        return
    if get_pause_status() == "rss" and len(_bot.paused) == 1:
        return
    if status_msg is not None:
        await enpause(status_msg)
        return
    while _bot.paused:
        if get_pause_status() == "rss" and len(_bot.paused) == 1:
            break
        await asyncio.sleep(10)


_scope_cooldowns: dict[str, float] = {}
_scope_reentry: dict[str, float] = {}


_prev_pass_dl_paths: dict[Any, str] = {}


def _stream_copy(cmd):
    from bot.utils.video_filters import _detect_cmd_video_target
    return _detect_cmd_video_target(cmd)[0] == "copy"


def _allow_smart_remux(target_size_note, watermark_note, autocrop_note, hdr_note, hardsub_note):
    return (
        not target_size_note
        and not watermark_note
        and not autocrop_note
        and not hdr_note
        and not hardsub_note
        and getattr(_bot, "smart_remux", getattr(conf, "SMART_REMUX_IF_MATCH", False))
    )


@dataclass(slots=True)
class TranscodeJob:
    """Per-run state shared by acquisition, encoding and delivery, including cleanup on early exit."""
    post_encode_stages: Any = ("ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
    lookup_error: bool = False
    download: Any = None
    download_ready: bool = False
    download_unregistered: bool = False
    handed_off_to_pipeline: bool = False
    _pipe_anilist_cover: Any = None
    original_video_cover: str | None = None
    release_original_video_cover: Any = None
    isolated_thumb: Any = None
    self_cached: bool = False
    using_cached_self: bool = False
    used_prefetch: bool = False
    resume: Any = field(default_factory=ResumeState)
    _pass_idx: Any = 0
    target_size_note: Any = None
    keep_ejob_state: bool = False
    keep_cached_download: bool = False
    keep_job_map: bool = False
    keep_journal_ckpt: bool = False
    retirement_pending: bool = False
    queue_id: Any = None
    _id: Any = None
    _log_enc_id: Any = None
    msg_t: Any = None
    op: Any = None
    out: Any = None
    o_out: Any = None
    _out: Any = None
    dl: Any = None
    kept_original_path: bool = False
    dump_task: Any = None
    forward_task: Any = None
    encode: Any = None
    _hardsub_tmp_dir: Any = None
    _ckpt: Any = None
    _dup_info: Any = None
    _job_fchannel: Any = None
    _job_preset_name: Any = None
    _job_spoiler: Any = None
    _parse_extra: Any = None
    _pre_cmd: Any = None
    _qmeta_job: Any = None
    _set: Any = None
    _src_meta: Any = None
    _tpl_hash: Any = None
    _variant_fp: Any = None
    acrf_note: Any = None
    ani: Any = None
    autocrop_note: Any = None
    autorule_note: Any = None
    chat_id: Any = None
    container_guard_note: Any = None
    decisions: Any = None
    dtime: Any = None
    edt: Any = None
    eet: Any = None
    epi: Any = None
    etime: Any = None
    f: Any = None
    file_name: Any = None
    hardsub_note: Any = None
    hdr_note: Any = None
    hw_fallback_used: Any = None
    input_duration: Any = None
    is_batch: Any = None
    job_val: Any = None
    log_channel: Any = None
    loudnorm_note: Any = None
    m: Any = None
    message: Any = None
    msg_p: Any = None
    mtime: Any = None
    mux_args: Any = None
    n: Any = None
    name: Any = None
    nani: Any = None
    param_file: Any = None
    policies: Any = None
    queue: Any = None
    quiet_mode: Any = None
    resume_without_message: Any = None
    rlsgrp: Any = None
    sdt: Any = None
    sender: Any = None
    sender_id: Any = None
    sender_id_num: Any = None
    size_guard_note: Any = None
    smart_audio_note: Any = None
    smart_remux_note: Any = None
    smart_remuxed: Any = None
    sn: Any = None
    source_msg_id: Any = None
    sut: Any = None
    target_c_id: Any = None
    target_chat_id: Any = None
    title: Any = None
    track_policy_note: Any = None
    v: Any = None
    vfr_guard_note: Any = None
    visual_restore_note: Any = None
    watermark_note: Any = None
    _autosub_tmp_dir: Any = None
    _autosub_early_attempted: bool = False
    _autosub_early_profile: str | None = None
    _autosub_srt_path: str | None = None
    autosub_note: Any = None


async def thing():
    """Run one job. A stage returns True only when its successor should run."""
    from . import job_control, transcode_download, transcode_encode, transcode_post

    reset_terminal_receipt()
    ctx = TranscodeJob()
    try:
        if not await job_control.run(ctx, "download", transcode_download.acquire):
            return
        await transcode_download.record_downloaded_timeline(ctx)
        if not await job_control.run(ctx, "encode", transcode_encode.encode_media):
            return
        await job_control.run_delivery(ctx, transcode_post.deliver)
    except asyncio.CancelledError:
        if ctx.retirement_pending:
            raise
        LOGS.info(f"[thing] Transcode task cancelled for queue_id={ctx.queue_id}")
        ctx.keep_ejob_state = False
        _still_queued = ctx.queue_id is not None and (ctx.queue_id in get_queue() or ctx.queue_id in get_bqueue())
        _ckpt_c = None
        if ctx.queue_id is not None and _still_queued:
            try:
                from bot.utils.journal_utils import load_valid_checkpoint as _lvc

                _ckpt_c = await asyncio.to_thread(_lvc,
                    ctx.queue_id,
                    pass_index=ctx._pass_idx,
                    batch_select=einfo.select,
                    source_name=ctx.name,
                )
            except Exception:
                _ckpt_c = None
        _has_ckpt = _still_queued and _ckpt_c is not None
        _valid_ckpt_out = (
            os.path.abspath(_ckpt_c["out_path"])
            if (
                _has_ckpt
                and _ckpt_c.get("stage") in ("ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
                and _ckpt_c.get("out_path")
            )
            else None
        )
        ctx.keep_journal_ckpt = _has_ckpt
        ctx.keep_cached_download = _has_ckpt
        if getattr(_bot, "shutting_down", False) and _still_queued:
            ctx.keep_job_map = True
            if not ctx.keep_cached_download and ctx.download_ready and ctx.dl and await asyncio.to_thread(file_exists, ctx.dl):
                ctx.keep_cached_download = True
        if ctx.dump_task and not ctx.dump_task.done():
            ctx.dump_task.cancel()
        if ctx.forward_task and not ctx.forward_task.done():
            ctx.forward_task.cancel()
        try:
            for tmp_p in (ctx.out, ctx.o_out, ctx._out):
                if not tmp_p:
                    continue
                if _valid_ckpt_out is not None and os.path.abspath(tmp_p) == _valid_ckpt_out:
                    continue
                if tmp_p is ctx.out and (
                    ctx.kept_original_path
                    or (ctx.dl and os.path.abspath(tmp_p) == os.path.abspath(ctx.dl))
                ):
                    continue
                await asyncio.to_thread(s_remove, tmp_p)
            if thumb2:
                await asyncio.to_thread(s_remove, thumb2)
            if ctx.isolated_thumb:
                await asyncio.to_thread(s_remove, ctx.isolated_thumb)
                ctx.isolated_thumb = None
            if ctx._id:
                e_cancel().pop(ctx._id, None)
            if ctx.queue_id is not None:
                clear_self_cache(target_qid=ctx.queue_id)
        except Exception:
            pass
        raise

    except Exception as _exc:
        from bot.utils.db_utils import QueueWriteUnknown
        from bot.workers.uploaders.receipts import DeliverySettlementError

        from .transcode_prep import EncodeMemoryDeferred

        if isinstance(_exc, EncodeMemoryDeferred):
            LOGS.info("[thing] %s", _exc)
            ctx.keep_journal_ckpt = ctx.keep_cached_download = ctx.keep_job_map = True
            await asyncio.sleep(5)
            return

        if isinstance(_exc, (DeliverySettlementError, FailedRecordPersistenceError, QueueWriteUnknown)):
            LOGS.warning("[thing] %s", _exc)
            ctx.keep_journal_ckpt = ctx.keep_cached_download = ctx.keep_job_map = True
            return
        if ctx.retirement_pending:
            LOGS.warning("[thing] Queue retirement awaiting MongoDB reconciliation.")
            ctx.keep_journal_ckpt = ctx.keep_cached_download = ctx.keep_job_map = True
            return
        import traceback as _tb
        _tb_str = _tb.format_exc()
        await logger(_exc)
        # Classify error: only pause on truly critical/fatal errors.
        _exc_lower = str(_exc).lower()
        _is_flood = any(x in _exc_lower for x in ['floodwait', 'flood_wait', 'flood'])
        _critical = isinstance(_exc, MemoryError) or any(x in _exc_lower for x in [
            'pickle', 'database', 'mongodb',
            'permission denied', 'memoryerror',
            'out of memory', 'cannot allocate',
        ])

        async def _load_ckpt_out() -> str | None:
            if ctx.queue_id is None:
                return None
            try:
                from bot.utils.journal_utils import load_valid_checkpoint as _lvc_err

                ckpt = await asyncio.to_thread(
                    _lvc_err,
                    ctx.queue_id,
                    pass_index=ctx._pass_idx,
                    batch_select=einfo.select,
                    source_name=ctx.name,
                )
                if ckpt and ckpt.get("stage") in ctx.post_encode_stages and ckpt.get("out_path"):
                    return os.path.abspath(ckpt["out_path"])
            except Exception:
                return None
            return None

        async def _cleanup_error_outputs(*, preserve_ckpt_out: bool) -> None:
            valid_ckpt_out = await _load_ckpt_out() if preserve_ckpt_out else None
            if valid_ckpt_out is not None:
                ctx.keep_journal_ckpt = ctx.keep_cached_download = True
            try:
                # Clean up any partially-encoded or mux output files (never delete source `dl` when kept_original_path=True)
                for tmp_p in (ctx.out, ctx.o_out, ctx._out):
                    if not tmp_p:
                        continue
                    if valid_ckpt_out is not None and os.path.abspath(tmp_p) == valid_ckpt_out:
                        continue
                    if tmp_p is ctx.out and (
                        ctx.kept_original_path or (ctx.dl and os.path.abspath(tmp_p) == os.path.abspath(ctx.dl))
                    ):
                        continue
                    await asyncio.to_thread(s_remove, tmp_p)
                if thumb2:
                    await asyncio.to_thread(s_remove, thumb2)
                if ctx.isolated_thumb:
                    await asyncio.to_thread(s_remove, ctx.isolated_thumb)
                    ctx.isolated_thumb = None
            except Exception:
                pass

        _q_id = ctx.queue_id
        _e_id = ctx._id

        if _is_flood:
            # Tier 1: Telegram FloodWait / Rate-control — preserve job in queue
            await _cleanup_error_outputs(preserve_ckpt_out=True)
            ctx.keep_job_map = True
            LOGS.warning(f"[thing] Preserving queue job {_q_id} due to Telegram rate limiting: {_exc}")
        elif _critical:
            # Tier 3 (Critical): System/DB failure — preserve job and pause bot, do NOT discard job
            await _cleanup_error_outputs(preserve_ckpt_out=True)
            ctx.keep_job_map = True
            if ctx.keep_journal_ckpt:
                ctx.keep_cached_download = True
            LOGS.error(
                f"[thing] CRITICAL error: {type(_exc).__name__}: {_exc}\n"
                f"Traceback: {_tb_str}"
            )
            try:
                if _e_id:
                    e_cancel().pop(_e_id, None)
                await save2db_queue_and_batches()
            except Exception:
                pass
            error = (
                f"Critical error in encoding pipeline:\n"
                f"`{type(_exc).__name__}: {_exc}`\n"
                "Bot has been paused. Use /pause to unpause."
            )
            l_msg = await bc_msg(error)
            entime.pause_indefinitely(l_msg)
        else:
            # Tier 2: Transient / Unexpected runtime errors vs Corrupt/Rejected Poison failures
            attempts = retry_attempts(_q_id) + 1
            _err_cat, _ = classify_failure_category(str(_exc), type(_exc).__name__)
            from bot.workers.auto.transcode_retry import recovery_category as _rec_cat

            _is_poison_exc = (
                _err_cat in ("CORRUPT_MEDIA", "UPLOAD_REJECTED", "PERMANENT_DOWNLOAD")
                or _rec_cat(str(_exc), "DOWNLOAD") in ("auth_or_policy", "permanent_source_gone")
            )
            if _q_id is not None and not _is_poison_exc and attempts < MAX_JOB_RETRIES:
                if _err_cat == "TRANSIENT_NET":
                    try:
                        await schedule_retry(_q_id, type(_exc).__name__)
                    except Exception as _retry_exc:
                        LOGS.warning("[thing] Preserving queue job %s after retry persistence error: %s", _q_id, _retry_exc)
                        ctx.keep_journal_ckpt = ctx.keep_cached_download = ctx.keep_job_map = True
                        return
                else:
                    _job_attempts[_q_id] = attempts
                await _cleanup_error_outputs(preserve_ckpt_out=True)
                LOGS.warning(
                    f"[thing] Preserving queue job {_q_id} for retry "
                    f"(attempt {attempts}/{MAX_JOB_RETRIES}) after error ({type(_exc).__name__}): {_exc}"
                )
                if ctx.msg_t:
                    try:
                        await edit_message(
                            ctx.msg_t,
                            f"`⚠️ Transcode attempt {attempts}/{MAX_JOB_RETRIES} failed ({type(_exc).__name__}). Retrying…`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    except Exception:
                        pass
                ctx.keep_job_map = True
                ctx.keep_ejob_state, ctx.keep_cached_download = await _prepare_retry_state(
                    _q_id,
                    ctx.download,
                    ctx.download_ready,
                    ctx.dl,
                    ctx.self_cached,
                    ctx.using_cached_self,
                    used_prefetch=ctx.used_prefetch,
                )
                try:
                    if _e_id:
                        e_cancel().pop(_e_id, None)
                    await save2db_queue_and_batches()
                except Exception:
                    pass
            else:
                # Retries exhausted or permanent error: explicitly mark failed and advance queue
                _job_attempts.pop(_q_id, None)
                LOGS.error(f"[thing] Pipeline job failed ({type(_exc).__name__}): {_exc}")
                LOGS.error(f"[thing] Traceback: {_tb_str}")
                try:
                    if _q_id is not None:
                        _q_entry = get_queue().get(_q_id)
                        _j_name = _q_entry[0] if isinstance(_q_entry, (list, tuple)) and _q_entry else str(_q_id)
                        await record_failure(
                            _q_id,
                            _j_name,
                            f"{type(_exc).__name__}: {_exc}",
                            job_val=_q_entry,
                            err_type=type(_exc).__name__,
                        )
                        _record_quiet_job_outcome(ok=False, queue_id=_q_id, batch=ctx.is_batch, name=_j_name)
                        await retire_job(ctx)
                    await _cleanup_error_outputs(preserve_ckpt_out=False)
                    if _e_id:
                        e_cancel().pop(_e_id, None)
                except (FailedRecordPersistenceError, QueueWriteUnknown):
                    ctx.keep_journal_ckpt = ctx.keep_cached_download = ctx.keep_job_map = True
                    return
                except Exception as _term_exc:
                    if ctx.retirement_pending or str(_term_exc) == "Database refused retirement":
                        ctx.keep_journal_ckpt = ctx.keep_cached_download = ctx.keep_job_map = True
                        return
                    pass
                if ctx.msg_t:
                    try:
                        await edit_message(
                            ctx.msg_t,
                            f"`❌ Encoding pipeline failed ({type(_exc).__name__}):` `{_exc}`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    except Exception:
                        pass

    finally:
        await transcode_post.cleanup(ctx)


# Public API and compatibility hooks resolved by the extracted modules.
__all__ = [
    "_classify_stderr", "cleanup_split_upload_state", "_re", "TranscodeJob",
    "FAILED_JOBS_FILE",
    "LOGS",
    "MAX_JOB_RETRIES",
    "QUIET_MILESTONE_INTERVAL",
    "AlreadyDl",
    "Any",
    "Dict",
    "Optional",
    "_build_effective_job_caption",
    "_build_ffmpeg_cmd",
    "_build_ffmpeg_exec",
    "_build_mission_recap_card",
    "_compute_another_subs",
    "_compute_pass_index",
    "_deserialize_failed_job_record",
    "_disambiguate_protected_out_path",
    "_ensure_nonblocking_ffmpeg_args",
    "_ensure_nonblocking_ffmpeg_shell",
    "_ensure_quiet_stats",
    "_ensure_run_session",
    "_evaluate_post_probe_autorules",
    "_extract_map_kept_stream_indices",
    "_extract_target_codec",
    "_find_ffmpeg_binary_index",
    "_format_shell_placeholder_value",
    "_has_unquoted_shell_syntax",
    "_is_quiet_mode",
    "_job_failure_scopes",
    "_maybe_send_quiet_digest",
    "_maybe_send_quiet_milestone_digest",
    "_maybe_send_run_recap",
    "_prepare_retry_state",
    "_quote_unquoted_shell_arg",
    "_reconcile_track_dispositions_for_map",
    "_record_failed_job",
    "_record_quiet_job_outcome",
    "_reset_run_session",
    "_resolve_effective_parse_name",
    "_resolve_encode_template",
    "_retry_number",
    "_retry_record",
    "_serialize_failed_job_record",
    "_shell_safe_meta",
    "_stagger_retry_scope",
    "_substitute_shell_template",
    "_update_quiet_dashboard",
    "another",
    "apply_cgroup_tune",
    "apply_map_override",
    "asyncio",
    "atomic_write_text",
    "bc_msg",
    "build_low_memory_command",
    "cache_dl",
    "cancel_prefetch",
    "check_disk_guard_fast",
    "clamp_telegram_caption",
    "classify_failure_category",
    "clear_job_map_override",
    "clear_self_cache",
    "conf",
    "copy",
    "copy_file",
    "custcap",
    "defer_retry",
    "detect_already_encoded_duplicate",
    "detect_hw_encoder_failure",
    "detect_oom_failure",
    "downloader",
    "dumpdl",
    "dynamicthumb",
    "e_cancel",
    "edit_message",
    "einfo",
    "ejob",
    "encoder",
    "enpause",
    "entime",
    "evaluate_larger_output_policy",
    "evaluate_output_bloat",
    "exact_variant_recipe",
    "execute_encode_with_fallback",
    "extract_chat_id",
    "extract_message_id",
    "f_post",
    "ffmpeg_file",
    "file_exists",
    "forward_",
    "gc",
    "get_batch_list",
    "get_bqueue",
    "get_cached",
    "get_disk_guard_status",
    "get_downloadable_batch",
    "get_file_duration",
    "get_next_processable_job",
    "get_next_retry_wake_seconds",
    "get_pause_status",
    "get_queue",
    "get_var",
    "hashlib",
    "hbs",
    "html_escape",
    "info",
    "job_lineage",
    "json",
    "load_failed_jobs_from_disk",
    "logger",
    "mark_file_as_done",
    "maybe_prepare_smart_remux",
    "mux_file",
    "normalize_parse_mode",
    "os",
    "parse",
    "path_split",
    "peek_effective_job_map",
    "persist_failed_jobs",
    "pos_in_stm",
    "probe_media_details",
    "pyro",
    "qparse_t",
    "queue_lock",
    "random",
    "record_encode_history",
    "reply_message",
    "report_encode_status",
    "report_failed_download",
    "resolve_job_preset_command",
    "resolve_night_preset_override",
    "resolve_source_msg_id",
    "retry_attempts",
    "retry_deadlines",
    "retry_eligible_at",
    "rewrite_hw_to_sw_command",
    "s_remove",
    "safe_join_under",
    "save2db",
    "schedule_mongo_mirror",
    "shlex",
    "size_of",
    "skip",
    "split_ext",
    "subprocess",
    "sync_to_async",
    "tele",
    "telegram_media_dc",
    "tf",
    "tg_gate",
    "thing",
    "thumb2",
    "time",
    "track_background_task",
    "u_cancelled",
    "ui_button",
    "upload_retry_scope",
    "upload_to_all",
    "uuid",
    "validate_input_file",
    "validate_output_file",
]
