"""3-stage overlapped producer-consumer upload pipeline (Stage 3 background worker).

Architecture:
- Stage 1 (Download / Prefetch) & Stage 2 (strictly 1 active FFmpeg encode) run in `transcode.thing()`.
- Stage 3 (`UploadPipelineManager._upload_worker`) runs concurrently in a single background worker
  consuming immutable `UploadJobContext` snapshots from a bounded `asyncio.Queue(maxsize=1)`.
- Stage 3 NEVER reads mutable global `encode_info` (`einfo`) or `encode_job` (`ejob`) singletons.
- On retryable upload failure or Railway `SIGTERM`, Stage 3 preserves `out`, `dl_to_clean`,
  `_bot.queue[queue_id]`, and the `.job_journal.json` `ENCODED`/`MUXED`/`UPLOADED_*` checkpoint
  so the job resumes directly at Stage 3 without re-downloading or re-encoding.
"""

from __future__ import annotations

from bot.utils.file_io import file_io
import asyncio
import copy
import os
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from os.path import split as path_split
from pathlib import Path
from types import MappingProxyType
from typing import Any

from bot import LOGS, batch_lock, queue_lock
from bot.config import _bot, conf
from bot.utils.bot_utils import enc_canceller as e_cancel
from bot.utils.bot_utils import (
    hbs,
    track_background_task,
    u_cancelled,
)
from bot.utils.bot_utils import time_formatter as tf
from bot.utils.os_utils import (
    check_disk_guard_fast,
    file_exists,
    get_disk_guard_status,
    s_remove,
    safe_join_under,
)
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.ui_utils import expandable_quote, html_escape

_POST_ENCODE_STAGES = frozenset({"ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO"})


class PipelineShuttingDownError(RuntimeError):
    """Raised when `UploadPipelineManager.enqueue()` is aborted because shutdown started."""


def is_pipeline_overlap_enabled() -> bool:
    """Return True when opt-in 3-stage pipeline overlap is enabled via live settings or config."""
    if hasattr(_bot, "pipeline_overlap"):
        return bool(_bot.pipeline_overlap)
    return bool(getattr(conf, "PIPELINE_OVERLAP", False))


def _utf16_len(text: str) -> int:
    return len((text or "").encode("utf-16-le")) // 2


def build_encode_stats_html(
    display_name: str,
    org_s: int,
    out_s: int,
    per: str,
    phase_lines: list[str],
    *,
    max_utf16: int = 4096,
) -> str:
    """Build `✅ Encode Complete` HTML report, trimming `phase_lines` so UTF-16 length <= 4096."""
    safe_name = str(display_name or "output")
    header = (
        f"<b>✅ Encode Complete</b>\n"
        f"<code>{html_escape(safe_name)}</code>\n\n"
        f"<b>📦 Original:</b> <code>{html_escape(hbs(org_s))}</code> → "
        f"<b>Encoded:</b> <code>{html_escape(hbs(out_s))}</code> (<code>{html_escape(per)}</code> saved)\n"
    )
    if _utf16_len(header) > max_utf16 - 64 and len(safe_name) > 80:
        lo, hi = 1, len(safe_name)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand_hdr = (
                f"<b>✅ Encode Complete</b>\n"
                f"<code>{html_escape(safe_name[:mid] + '…')}</code>\n\n"
                f"<b>📦 Original:</b> <code>{html_escape(hbs(org_s))}</code> → "
                f"<b>Encoded:</b> <code>{html_escape(hbs(out_s))}</code> (<code>{html_escape(per)}</code> saved)\n"
            )
            if _utf16_len(cand_hdr) <= max_utf16 - 256:
                lo = mid
            else:
                hi = mid - 1
        header = (
            f"<b>✅ Encode Complete</b>\n"
            f"<code>{html_escape(safe_name[:lo] + '…')}</code>\n\n"
            f"<b>📦 Original:</b> <code>{html_escape(hbs(org_s))}</code> → "
            f"<b>Encoded:</b> <code>{html_escape(hbs(out_s))}</code> (<code>{html_escape(per)}</code> saved)\n"
        )

    lines = [str(x) for x in (phase_lines or ()) if x is not None and str(x) != ""]
    candidate = f"{header}{expandable_quote(lines)}"
    if _utf16_len(candidate) <= max_utf16:
        return candidate

    trimmed_lines = list(lines)
    while len(trimmed_lines) > 1:
        trimmed_lines.pop()
        cand = f"{header}{expandable_quote(trimmed_lines + ['… (truncated)'])}"
        if _utf16_len(cand) <= max_utf16:
            return cand

    raw_body = "\n".join(lines).strip()
    if not raw_body:
        return header[:max_utf16]
    lo, hi = 0, len(raw_body)
    best = header
    while lo <= hi:
        mid = (lo + hi) // 2
        suffix = "…" if mid < len(raw_body) else ""
        snippet = (raw_body[:mid].rstrip() + suffix) if mid > 0 else "…"
        cand = f"{header}{expandable_quote(snippet)}"
        if _utf16_len(cand) <= max_utf16:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    if _utf16_len(best) <= max_utf16:
        return best
    return header if _utf16_len(header) <= max_utf16 else ""


def _freeze_job_val(job_val: Any) -> Any:
    """Create a deep-copied, message-handle-free snapshot of a queue entry for failed-job recording."""
    if not isinstance(job_val, (list, tuple)) or len(job_val) < 3:
        return None
    try:
        u_msg = job_val[1]
        u_id = u_msg[0] if isinstance(u_msg, (list, tuple)) and u_msg else None
        return (job_val[0], (u_id, None), copy.deepcopy(job_val[2]))
    except Exception:
        return None


def _freeze_mapping(raw: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if raw is None:
        return None
    try:
        return MappingProxyType(copy.deepcopy(dict(raw)))
    except Exception:
        return MappingProxyType(dict(raw))


@dataclass(frozen=True)
class UploadJobContext:
    """Immutable snapshot of a validated encoded output handed off from Stage 2 to Stage 3."""

    queue_id: Any
    chat_id: Any
    target_chat_id: Any
    target_c_id: Any
    enc_id: str
    name: str
    fname: str
    out: str
    dl_to_clean: str | None = None
    dl_client: Any = None
    used_prefetch: bool = False
    thumb_path: str | None = None
    src_uri: str | None = None
    org_size: int = 0
    out_size: int = 0
    meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    job_val: Any = None
    message: Any = None
    msg_p: Any = None
    msg_t: Any = None
    op: Any = None
    sender_id: Any = None
    sender_id_num: int = 777000
    log_enc_id: str | None = None
    caption: str = ""
    caption_template: str = ""
    caption_context: Mapping[str, Any] | None = None
    caption_parse_mode: str | None = None
    spoiler: bool = False
    src_meta: Mapping[str, Any] | None = None
    sminfo: str | None = None
    input_duration: float = 0.0
    encode_s: float = 0.0
    etime: str = "0s"
    dl_s: float = 0.0
    dtime: str = "0s"
    mux_msg: str = ""
    pass_idx: int = 0
    param_file: str = "ffmpeg.txt"
    pending_files: tuple[str, ...] = ("ffmpeg.txt",)
    remaining_jobs: int = 1
    template_hash: str = ""
    nani: str = ""
    checkpoint_stage: str = "ENCODED"
    resumed_stage: str | None = None
    ckpt_uploaded_targets: frozenset[str] = field(default_factory=frozenset)
    upload_targets: tuple[str, ...] = ("telegram",)
    log_channel: Any = 0
    fchannel: Any = 0
    fbanner: bool = False
    fsticker: Any = None
    fcodec: Any = None
    v: Any = None
    f: Any = None
    n: Any = None
    ani: Any = True
    rlsgrp: str | None = None
    select: Any = None
    cached_dl: bool = False
    quiet_mode: bool = False
    job_preset_name: str | None = None
    target_size_note: str | None = None
    watermark_note: str | None = None
    hdr_note: str | None = None
    vfr_guard_note: str | None = None
    container_guard_note: str | None = None
    size_guard_note: str | None = None
    autocrop_note: str | None = None
    hardsub_note: str | None = None
    loudnorm_note: str | None = None
    smart_audio_note: str | None = None
    acrf_note: str | None = None
    track_policy_note: str | None = None
    autorule_note: str | None = None
    smart_remuxed: bool = False
    smart_remux_note: str = ""
    hw_fallback_used: bool = False
    oom_fallback_used: bool = False
    dup_info: Mapping[str, Any] | None = None
    rec_height: int = 0
    rec_uid: str = ""
    avg_fps: float = 0.0
    lineage: Mapping[str, Any] | None = None
    out_profile: Mapping[str, Any] | None = None
    cancel_token: str | None = None

    variant_fp: str | None = None
    video_cover_override: str | None = None
    visual_restore_note: str | None = None
    quality_below_threshold: bool = False
    content_category: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "meta", _freeze_mapping(self.meta) or MappingProxyType({}))
        object.__setattr__(self, "src_meta", _freeze_mapping(self.src_meta))
        object.__setattr__(self, "caption_context", _freeze_mapping(self.caption_context))
        object.__setattr__(self, "dup_info", _freeze_mapping(self.dup_info))
        object.__setattr__(self, "out_profile", _freeze_mapping(self.out_profile))
        object.__setattr__(self, "lineage", _freeze_mapping(self.lineage))
        object.__setattr__(self, "job_val", _freeze_job_val(self.job_val))
        if self.cancel_token is None:
            tok = f"s3:{self.enc_id}:{uuid.uuid4().hex[:6]}" if self.msg_p is None else self.enc_id
            object.__setattr__(self, "cancel_token", tok)
        object.__setattr__(
            self,
            "upload_targets",
            tuple(str(t).strip().lower() for t in (self.upload_targets or ("telegram",)) if t),
        )
        object.__setattr__(
            self,
            "ckpt_uploaded_targets",
            frozenset(str(t).strip().lower() for t in (self.ckpt_uploaded_targets or ()) if t),
        )
        object.__setattr__(
            self,
            "pending_files",
            tuple(self.pending_files) if self.pending_files else (self.param_file,),
        )


def isolate_thumb_for_upload(src_thumb: str | None) -> str | None:
    """Move a shared thumbnail file (e.g. `thumb2.jpg`) to an isolated per-job temp path."""
    if not src_thumb or not file_exists(src_thumb):
        return None
    try:
        os.makedirs("temp", exist_ok=True)
        dst = safe_join_under("temp", f"thumb_up_{uuid.uuid4().hex[:10]}.jpg")
        try:
            os.replace(src_thumb, dst)
        except OSError:
            shutil.copy2(src_thumb, dst)
            try:
                os.remove(src_thumb)
            except OSError:
                pass
        return dst
    except Exception as exc:
        LOGS.debug(f"[pipeline] Failed isolating thumbnail {src_thumb}: {exc}")
        return None


def cleanup_video_cover(cover: str | None) -> None:
    """Only remove regular temporary covers owned by the upload pipeline."""
    if not cover:
        return
    try:
        path = Path(cover)
        if not path.is_symlink() and path.resolve().is_relative_to(Path("temp").resolve()) and path.is_file():
            path.unlink(missing_ok=True)
    except (OSError, RuntimeError, ValueError) as exc:
        LOGS.warning(f"[pipeline] Could not clean video cover: {exc}")


async def gather_post_work(*operations):
    """Keep shared job files owned until every user has finished cleanup."""
    tasks = [asyncio.ensure_future(op) for op in operations]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        # gather propagates the first error while siblings may still use frames.
        for task in tasks:
            task.cancel()
        completion = asyncio.gather(*tasks, return_exceptions=True)
        while not completion.done():
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                continue
        raise


async def run_post_tasks(factories: list[Callable[[], Awaitable[Any]]], serial: bool):
    if serial or len(factories) == 1:
        for create in factories:
            await create()
    else:
        async def invoke(create):
            return await create()

        await gather_post_work(*(invoke(create) for create in factories))


class UploadPipelineManager:
    """Bounded `asyncio.Queue(maxsize=1)` Stage 3 upload/post-media background manager."""

    def __init__(self, *, maxsize: int = 1) -> None:
        self._maxsize = max(1, int(maxsize))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[UploadJobContext] | None = None
        self._idle_event: asyncio.Event | None = None
        self._worker_task: asyncio.Task | None = None
        self._active_ctx: UploadJobContext | None = None
        self._active_upload_binding: tuple[UploadJobContext, Any] | None = None
        self._queued_ctxs: list[UploadJobContext] = []
        self._in_flight_qids: set[Any] = set()
        self._exit_finalizer: asyncio.Task | None = None
        self._terminating = False
        self._shutting_down: bool = False
        self._preserve_checkpoints_on_cancel: bool = True
        self._custom_processor: Callable[[UploadJobContext], Awaitable[Any]] | None = None

    def _ensure_loop(self) -> None:
        running = asyncio.get_running_loop()
        if self._loop is not running or self._queue is None or self._idle_event is None:
            self._loop = running
            self._queue = asyncio.Queue(maxsize=self._maxsize)
            self._idle_event = asyncio.Event()
            if not self._active_ctx and not self._in_flight_qids:
                self._idle_event.set()
            self._worker_task = None
            self._queued_ctxs.clear()

    def _ensure_worker_started(self) -> None:
        self._ensure_loop()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = track_background_task(
                self._upload_worker(),
                name="upload_pipeline_worker",
            )

    @property
    def in_flight_qids(self) -> frozenset[Any]:
        return frozenset(self._in_flight_qids)

    def is_in_flight(self, queue_id: Any) -> bool:
        return queue_id in self._in_flight_qids

    @property
    def is_active(self) -> bool:
        if self._active_ctx is not None or self._in_flight_qids:
            return True
        if self._queue is not None and not self._queue.empty():
            return True
        return False

    @property
    def active_context(self) -> UploadJobContext | None:
        return self._active_ctx

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def _bind_dashboard_upload_slot(self, ctx: UploadJobContext, slot: Any) -> None:
        if self._active_ctx is ctx:
            self._active_upload_binding = (ctx, slot)

    def dashboard_upload_context(self) -> tuple[UploadJobContext | None, Any]:
        # Read an immutable binding and verify its exact context identity.
        # A newly active context must never inherit the previous upload's slot.
        ctx, binding = self._active_ctx, self._active_upload_binding
        return ctx, binding[1] if binding is not None and binding[0] is ctx else None

    def get_status(self) -> dict[str, Any]:
        active = self._active_ctx
        queued_cnt = self._queue.qsize() if self._queue is not None else len(self._queued_ctxs)
        return {
            "enabled": is_pipeline_overlap_enabled(),
            "state": "uploading" if active is not None else "idle",
            "active_name": active.name if active is not None else None,
            "active_queue_id": active.queue_id if active is not None else None,
            "active_category": "nsfw" if active is not None and active.content_category == "nsfw" else None,
            "queued_count": int(queued_cnt),
            "in_flight_count": len(self._in_flight_qids),
        }

    @staticmethod
    def _norm_path(path: str | None) -> str | None:
        if not path:
            return None
        try:
            return os.path.normcase(os.path.abspath(str(path)))
        except OSError:
            return str(path)

    def active_paths(self) -> frozenset[str]:
        """Return normalized absolute `dl_to_clean` and `out` paths currently owned by Stage 3."""
        paths: set[str] = set()
        ctxs: list[UploadJobContext] = []
        if self._active_ctx is not None:
            ctxs.append(self._active_ctx)
        ctxs.extend(self._queued_ctxs)
        for ctx in ctxs:
            for p in (ctx.dl_to_clean, ctx.out, getattr(ctx, "thumb_path", None), getattr(ctx, "video_cover_override", None)):
                norm = self._norm_path(p)
                if norm:
                    paths.add(norm)
        return frozenset(paths)

    def estimated_split_scratch_bytes(self) -> int:
        """Estimate additional space for the largest pending Telegram split."""
        from bot.utils.sample_utils import TG_BOT_SPLIT_THRESHOLD_BYTES
        from bot.workers.uploaders.coordinator import has_reusable_split_parts

        if not getattr(_bot, "auto_split_2gb", conf.AUTO_SPLIT_2GB):
            return 0
        contexts = list(self._queued_ctxs)
        active_ctx = self._active_ctx
        if active_ctx is not None:
            contexts.append(active_ctx)
        return max(
            (
                ctx.out_size for ctx in contexts
                if "telegram" in ctx.upload_targets
                and "telegram" not in ctx.ckpt_uploaded_targets
                and ctx.out_size > TG_BOT_SPLIT_THRESHOLD_BYTES
                and not has_reusable_split_parts(ctx.out, ctx.target_chat_id, expected_size=ctx.out_size)
            ),
            default=0,
        )

    def has_path_conflict(self, *paths: str | None) -> bool:
        """Return True if any non-empty candidate path matches an active or queued Stage 3 `dl`/`out` path."""
        if not self.is_active:
            return False
        owned = self.active_paths()
        if not owned:
            return False
        for p in paths:
            norm = self._norm_path(p)
            if norm and norm in owned:
                return True
        return False

    async def wait_if_path_conflicts(self, *paths: str | None) -> bool:
        """Wait until Stage 3 is idle if any candidate path collides with an active/queued Stage 3 job."""
        if not self.has_path_conflict(*paths):
            return False
        LOGS.info(
            "[pipeline] Path collision detected between Stage 2 and active Stage 3 job; "
            "waiting for upload worker to finish before touching shared path…"
        )
        waited = False
        while self.is_active and self.has_path_conflict(*paths):
            waited = True
            await self.wait_until_idle()
        return waited

    async def enqueue(self, ctx: UploadJobContext) -> None:
        """Enqueue an immutable `UploadJobContext`, applying `maxsize=1` backpressure."""
        if self._shutting_down or getattr(_bot, "shutting_down", False):
            if self._preserve_checkpoints_on_cancel:
                self._ensure_checkpoint_preserved(ctx)
            cleanup_video_cover(ctx.video_cover_override)
            raise PipelineShuttingDownError("UploadPipelineManager is shutting down; refusing new enqueue.")
        self._ensure_loop()
        self._ensure_worker_started()
        assert self._queue is not None and self._idle_event is not None

        my_queue = self._queue
        my_idle = self._idle_event
        if ctx.queue_id is not None:
            self._in_flight_qids.add(ctx.queue_id)
        my_idle.clear()
        try:
            await my_queue.put(ctx)
            if self._shutting_down or getattr(_bot, "shutting_down", False):
                kept = []
                while not my_queue.empty():
                    try:
                        item = my_queue.get_nowait()
                        my_queue.task_done()
                        if item is not ctx:
                            kept.append(item)
                    except asyncio.QueueEmpty:
                        break
                for item in kept:
                    try:
                        my_queue.put_nowait(item)
                    except asyncio.QueueFull:
                        break
                if self._preserve_checkpoints_on_cancel:
                    self._ensure_checkpoint_preserved(ctx)
                raise PipelineShuttingDownError(
                    "UploadPipelineManager shut down while enqueueing; preserving checkpoint."
                )
            self._queued_ctxs.append(ctx)
        except BaseException:
            cleanup_video_cover(ctx.video_cover_override)
            still_present = (
                (self._active_ctx is not None and self._active_ctx.queue_id == ctx.queue_id)
                or any(item.queue_id == ctx.queue_id for item in self._queued_ctxs)
            )
            if ctx.queue_id is not None and not still_present:
                self._in_flight_qids.discard(ctx.queue_id)
            if self._active_ctx is None and my_queue.empty() and not self._in_flight_qids:
                my_idle.set()
            raise

    async def wait_until_idle(self, timeout: float | None = None) -> bool:
        """Wait until all active and queued Stage 3 jobs have completed."""
        if not self.is_active:
            return True
        self._ensure_loop()
        assert self._idle_event is not None
        if not self.is_active:
            self._idle_event.set()
            return True
        if timeout is None:
            await self._idle_event.wait()
            return True
        try:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def ensure_disk_headroom(
        self,
        *,
        extra_gb: float = 1.5,
        min_free_gb: float | None = None,
        path: str = ".",
        disk_status_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> bool:
        """If Stage 3 is active and free disk < DISK_MIN_FREE_GB + extra_gb, wait for idle.

        Returns True when Stage 2 waited for Stage 3 to finish and reclaim disk space.
        """
        if not self.is_active:
            return False
        threshold_base = (
            float(min_free_gb)
            if min_free_gb is not None
            else float(getattr(conf, "DISK_MIN_FREE_GB", 2.0) or 0.0)
        )
        if threshold_base <= 0:
            return False
        needed_gb = threshold_base + max(0.0, float(extra_gb))
        _status_fn = disk_status_fn or get_disk_guard_status
        try:
            d_guard = await check_disk_guard_fast(_status_fn, path=path, min_free_gb=threshold_base)
            free_gb = float(d_guard.get("free_gb", 0.0))
        except Exception as exc:
            LOGS.warning(f"[pipeline] Disk headroom check failed (continuing): {exc}")
            return False
        if free_gb < needed_gb:
            from bot.utils.webhook_utils import emit
            emit("disk_guard", free_gb=free_gb, required_gb=needed_gb)
            LOGS.info(
                f"[pipeline] Low disk while Stage 3 active "
                f"(free={free_gb:.2f} GB < required={needed_gb:.2f} GB); "
                f"waiting for upload worker to finish and free space…"
            )
            await self.wait_until_idle()
            return True
        return False

    def begin_shutdown(self) -> None:
        """Stop accepting new Stage 3 jobs immediately during shutdown."""
        self._terminating = True
        self._shutting_down = True

    @staticmethod
    def _ensure_checkpoint_preserved(ctx: UploadJobContext) -> None:
        """Ensure an unfinished Stage 3 job keeps a valid post-encode checkpoint in `.job_journal.json`."""
        if ctx.queue_id is None:
            return
        if ctx.queue_id not in getattr(_bot, "queue", {}):
            return
        try:
            from bot.utils.journal_utils import load_valid_checkpoint, record_checkpoint

            existing = load_valid_checkpoint(
                ctx.queue_id,
                pass_index=ctx.pass_idx,
                batch_select=ctx.select,
                source_name=ctx.name,
            )
            if existing and str(existing.get("stage") or "").upper() in _POST_ENCODE_STAGES:
                return
            if ctx.out and file_exists(ctx.out):
                record_checkpoint(
                    ctx.queue_id,
                    ctx.checkpoint_stage or "ENCODED",
                    pass_index=ctx.pass_idx,
                    dl_path=ctx.dl_to_clean,
                    out_path=ctx.out,
                    template_hash=ctx.template_hash or None,
                    batch_select=ctx.select,
                    source_name=ctx.name,
                )
        except Exception as exc:
            LOGS.warning(f"[pipeline] Failed preserving checkpoint for {ctx.queue_id}: {exc}")

    async def shutdown(self, *, timeout: float = 1.0, preserve_checkpoints: bool = True) -> bool:
        """Gracefully stop Stage 3 on SIGTERM, preserving unfinished ENCODED checkpoints & queue entries."""
        self._shutting_down = True
        self._terminating |= preserve_checkpoints
        if self._exit_finalizer is not None:
            done, _ = await asyncio.wait({self._exit_finalizer}, timeout=timeout)
            return bool(done)
        self._preserve_checkpoints_on_cancel = bool(preserve_checkpoints)
        unfinished: list[UploadJobContext] = []
        if self._active_ctx is not None:
            unfinished.append(self._active_ctx)
        for qctx in list(self._queued_ctxs):
            if qctx not in unfinished:
                unfinished.append(qctx)

        if preserve_checkpoints:
            for ctx in unfinished:
                self._ensure_checkpoint_preserved(ctx)

        task = self._worker_task
        if task is not None and not task.done():
            task.cancel()
            done, pending = await asyncio.wait(
                {task},
                timeout=max(0.05, float(timeout)),
            )
            if pending:
                LOGS.warning("[pipeline] Upload worker did not exit within shutdown timeout.")
            else:
                for finished in done:
                    if not finished.cancelled():
                        finished.exception()

        if preserve_checkpoints:
            for ctx in unfinished:
                self._ensure_checkpoint_preserved(ctx)
        worker_stopped = task is None or task.done()
        my_queue = self._queue
        if my_queue is not None:
            while not my_queue.empty():
                try:
                    my_queue.get_nowait()
                    my_queue.task_done()
                except Exception:
                    break
            # Yield one event-loop turn so any putter blocked on maxsize=1 wakes,
            # sees `_shutting_down=True`, and rolls itself back cleanly.
            await asyncio.sleep(0)
            while not my_queue.empty():
                try:
                    my_queue.get_nowait()
                    my_queue.task_done()
                except Exception:
                    break
        if worker_stopped:
            await self._finish_exit(my_queue, unfinished)
        elif self._exit_finalizer is None:
            # The worker clears _worker_task in its own finally. Retain this
            # exact task and queue generation until its file ownership ends.
            async def settle():
                await asyncio.wait({task})
                if self._exit_finalizer is asyncio.current_task():
                    await self._finish_exit(my_queue, unfinished)
                    self._exit_finalizer = None
                    if not self._terminating and not _bot.shutting_down:
                        self._shutting_down = False

            self._exit_finalizer = track_background_task(settle(), name="upload_exit")
        return worker_stopped

    async def _finish_exit(self, generation, unfinished):
        for ctx in unfinished:
            if self._queue is not generation:
                return
            cleanup_video_cover(ctx.video_cover_override)
            if ctx.thumb_path:
                await file_io(s_remove, ctx.thumb_path)
        if self._queue is generation:
            self._queued_ctxs.clear()
            self._active_ctx = None
            self._active_upload_binding = None
            self._in_flight_qids.clear()
            self._worker_task = None
            if self._idle_event is not None:
                self._idle_event.set()

    async def cancel_all(self, *, timeout: float = 1.0) -> bool:
        """Abort active & queued Stage 3 uploads (used by full `/clean -y` workspace wipe)."""
        stopped = await self.shutdown(timeout=timeout, preserve_checkpoints=False)
        self._preserve_checkpoints_on_cancel = True
        if stopped and not self._terminating and not _bot.shutting_down:
            self._shutting_down = False
        return stopped

    def reset(self) -> None:
        """Synchronously reset pipeline state (primarily for test isolation)."""
        task = self._worker_task
        if task is not None and not task.done():
            try:
                task.cancel()
            except Exception:
                pass
        self._worker_task = None
        self._active_ctx = None
        self._active_upload_binding = None
        self._queued_ctxs.clear()
        self._in_flight_qids.clear()
        self._shutting_down = False
        self._preserve_checkpoints_on_cancel = True
        self._custom_processor = None
        self._exit_finalizer = None
        self._terminating = False
        self._queue = None
        self._idle_event = None
        self._loop = None

    async def _upload_worker(self) -> None:
        assert self._queue is not None and self._idle_event is not None
        generation = self._queue
        try:
            while not self._shutting_down:
                ctx = await self._queue.get()
                if ctx in self._queued_ctxs:
                    try:
                        self._queued_ctxs.remove(ctx)
                    except ValueError:
                        pass
                self._active_upload_binding = None
                self._active_ctx = ctx
                became_idle = False
                try:
                    if self._custom_processor is not None:
                        try:
                            await self._custom_processor(ctx)
                        finally:
                            cleanup_video_cover(ctx.video_cover_override)
                    else:
                        await self._process_job(ctx)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGS.error(
                        f"[pipeline] Unhandled Stage 3 error for queue_id={ctx.queue_id}: {exc}",
                        exc_info=True,
                    )
                finally:
                    if generation is not self._queue:
                        raise asyncio.CancelledError
                    self._active_ctx = None
                    self._active_upload_binding = None
                    if ctx.queue_id is not None:
                        still_queued = any(item.queue_id == ctx.queue_id for item in self._queued_ctxs)
                        if not still_queued:
                            self._in_flight_qids.discard(ctx.queue_id)
                    # The next queue.get() can block indefinitely, even after idle trim.
                    del ctx
                    self._queue.task_done()
                    if (
                        not self._shutting_down
                        and self._active_ctx is None
                        and self._queue.empty()
                        and not self._in_flight_qids
                    ):
                        became_idle = True
                        self._idle_event.set()
                        if not _bot.queue and not _bot.shutting_down:
                            from bot.utils.webhook_utils import emit
                            emit("queue_drained")
                if became_idle and not getattr(_bot, "shutting_down", False) and self._custom_processor is None:
                    try:
                        from bot.utils.telemetry import reclaim_memory

                        await asyncio.to_thread(reclaim_memory, "pipeline_idle")
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        finally:
            if asyncio is not None:
                try:
                    cur_task = asyncio.current_task()
                except (RuntimeError, AttributeError):
                    cur_task = None
                if cur_task is not None and self._worker_task is cur_task:
                    self._worker_task = None

    @staticmethod
    def _cleanup_cancel_markers(ctx: UploadJobContext) -> None:
        tokens = []
        for tok in (ctx.enc_id, ctx.cancel_token):
            if tok and tok not in tokens:
                tokens.append(tok)
        for tok in tokens:
            e_cancel().pop(tok, None)
            while tok in u_cancelled():
                u_cancelled().remove(tok)
        if ctx.log_enc_id:
            e_cancel().pop(ctx.log_enc_id, None)

    @staticmethod
    async def _cleanup_download_source(ctx: UploadJobContext, _tc: Any) -> None:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch, clear_self_cache

        if ctx.dl_client is not None:
            try:
                await ctx.dl_client.clean_download()
            except Exception as exc:
                LOGS.debug(f"[pipeline] dl_client.clean_download warning: {exc}")
        elif ctx.dl_to_clean:
            await file_io(_tc.s_remove, ctx.dl_to_clean, f"{ctx.dl_to_clean}.temp")
        if ctx.queue_id is not None:
            if ctx.used_prefetch or ctx.resumed_stage:
                try:
                    cancel_prefetch(target_qid=ctx.queue_id)
                except Exception:
                    pass
            try:
                clear_self_cache(target_qid=ctx.queue_id)
            except Exception:
                pass

    async def _maybe_send_quiet_followups(self, ctx: UploadJobContext, _tc: Any) -> None:
        if ctx.queue_id is None:
            return
        digest_chat = ctx.queue_id[0] if isinstance(ctx.queue_id, tuple) and ctx.queue_id else None
        if digest_chat is None:
            return
        q_empty = self._queue is None or self._queue.empty()
        if _tc._is_quiet_mode():
            if _tc.get_queue():
                await _tc._maybe_send_quiet_milestone_digest(digest_chat)
            elif q_empty:
                await _tc._maybe_send_quiet_digest(digest_chat)
        elif not _tc.get_queue() and q_empty:
            await _tc._maybe_send_run_recap(digest_chat)

    async def _process_job(self, ctx: UploadJobContext) -> None:
        """Execute full Stage 3 upload, post-media generation, history, forward, DB persist, and cleanup."""
        from bot.utils.journal_utils import clear_checkpoint, record_checkpoint
        from bot.utils.track_utils import clear_job_map_override
        from bot.workers.auto import transcode as _tc

        forward_task: asyncio.Task | None = None
        preserve_for_retry = False
        cancelled_by_shutdown = False
        retirement_pending = False
        uploaded_targets: set[str] = set(ctx.ckpt_uploaded_targets)

        async def retire_job() -> bool:
            nonlocal retirement_pending
            retirement_pending = True
            from bot.utils.queue_utils import QueueSnapshot

            async with queue_lock, batch_lock:
                before = QueueSnapshot(deleting=True)
                _tc.skip(ctx.queue_id, force=True, touch_ejob=False, defer_completion=True)
                _tc.mark_file_as_done(ctx.select, ctx.queue_id, force=True)
                if not await before.persist(_tc.save2db_queue_and_batches, finalize_removals=False):
                    LOGS.critical(
                        "[pipeline] Queue retirement incomplete for %s. Retaining checkpoint and artifacts.",
                        ctx.queue_id,
                    )
                    return False
                removed = before.record_removals()
                _tc._finish_skip(ctx.queue_id)
                # The queue is durably retired; optional subtitle cleanup
                # must not make cancellation retain a committed job's files.
                retirement_pending = False
                await before.discard_removed_subtitles(removed)
            return True

        try:
            sut = time.time()
            if ctx.msg_p:
                try:
                    await tg_gate.safe_edit_message(
                        ctx.msg_p,
                        f"`Encoding complete. Uploading {ctx.name}…`",
                        buttons=[],
                        priority=tg_gate.PRIORITY_NORMAL,
                        force=True,
                    )
                except Exception:
                    pass
            elif ctx.quiet_mode:
                await _tc._update_quiet_dashboard(
                    ctx.chat_id, active_name=ctx.name, stage="Uploading", force=False
                )
            if ctx.op:
                try:
                    await _tc.edit_message(ctx.op, f"`Uploading…` `{ctx.out}`", force=True, min_interval=0.0)
                except Exception:
                    pass

            def _on_upload_target_done(dest_name: str, _res_obj: Any) -> None:
                if ctx.queue_id is None:
                    return
                try:
                    dest_low = str(dest_name).lower()
                    uploaded_targets.add(dest_low)
                    stage_lbl = "UPLOADED_TG" if dest_low == "telegram" else f"UPLOADED_{dest_low.upper()}"
                    record_checkpoint(
                        ctx.queue_id,
                        stage_lbl,
                        pass_index=ctx.pass_idx,
                        dl_path=ctx.dl_to_clean,
                        out_path=ctx.out,
                        template_hash=ctx.template_hash or None,
                        uploaded_target=dest_low,
                        batch_select=ctx.select,
                        source_name=ctx.name,
                    )
                except Exception:
                    pass

            up_extra: dict[str, Any] = {
                "on_target_done": _on_upload_target_done,
                "targets": list(ctx.upload_targets),
            }
            if ctx.content_category == "nsfw":
                up_extra["content_category"] = "nsfw"
            if ctx.spoiler:
                up_extra["has_spoiler"] = True
            if uploaded_targets:
                up_extra["skip_targets"] = set(uploaded_targets)
            if ctx.caption_template and re.search(r"\{\??part_tag\}", ctx.caption_template, re.IGNORECASE) and ctx.caption_context:
                up_extra["caption_template"] = ctx.caption_template
                up_extra["caption_context"] = ctx.caption_context
            if ctx.caption_parse_mode is not None:
                up_extra["caption_parse_mode"] = ctx.caption_parse_mode
            if ctx.cancel_token and ctx.cancel_token != ctx.enc_id:
                up_extra["cancel_token"] = ctx.cancel_token
            if ctx.video_cover_override and await file_io(file_exists, ctx.video_cover_override):
                up_extra["video_cover_override"] = ctx.video_cover_override

            upload_stage = await _tc.upload_to_all(
                filepath=ctx.out,
                chat_id=ctx.target_chat_id,
                reply_msg=ctx.msg_p,
                thumb=ctx.thumb_path,
                caption=ctx.caption,
                message=ctx.message,
                sender_id=ctx.sender_id,
                _id=ctx.enc_id,
                title=ctx.name,
                dashboard_slot_sink=lambda slot: self._bind_dashboard_upload_slot(ctx, slot),
                **up_extra,
            )
            eut = time.time()
            utime = tf(eut - sut)

            tg_result = upload_stage.telegram
            tr_result = upload_stage.turbo
            upload_was_cancelled = (
                (tg_result and not tg_result.success and tg_result.state == "CANCELLED")
                or (
                    tr_result
                    and not tr_result.success
                    and tr_result.state == "CANCELLED"
                    and not (tg_result and tg_result.success)
                )
            )
            if upload_was_cancelled:
                from bot.workers.uploaders.coordinator import (
                    cleanup_split_upload_state,
                )

                await cleanup_split_upload_state(
                    ctx.cancel_token or ctx.enc_id, ctx.out, ctx.target_chat_id
                )
                cancel_msg = f"`Upload of {ctx.out} was cancelled!`"
                if ctx.msg_p:
                    await _tc.edit_message(
                        ctx.msg_p,
                        cancel_msg,
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                if ctx.op:
                    await _tc.edit_message(
                        ctx.op,
                        cancel_msg,
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                await retire_job()
                return

            up = tg_result.message if tg_result and tg_result.success else None
            if up is not None:
                try:
                    from bot.utils.compare_utils import record_compare_pair
                    from bot.utils.queue_utils import resolve_source_msg_id

                    _up_mid = getattr(up, "id", None)
                    _src_mid = (
                        resolve_source_msg_id(ctx.queue_id[1])
                        if isinstance(ctx.queue_id, tuple) and len(ctx.queue_id) == 2
                        else None
                    )
                    if isinstance(_up_mid, int) and not isinstance(_up_mid, bool):
                        _http_src_uri = (
                            str(ctx.src_uri)
                            if ctx.src_uri and str(ctx.src_uri).lower().startswith(("http://", "https://"))
                            else None
                        )
                        record_compare_pair(
                            ctx.target_chat_id or ctx.chat_id,
                            _up_mid,
                            src_chat_id=ctx.chat_id,
                            src_msg_id=_src_mid,
                            src_path=ctx.dl_to_clean if (ctx.dl_to_clean and await file_io(file_exists, ctx.dl_to_clean)) else None,
                            src_name=ctx.name,
                            enc_name=ctx.fname,
                            src_uri=_http_src_uri,
                        )
                except Exception:
                    pass
            tg_msgs = (
                list(tg_result.messages)
                if (tg_result and tg_result.success and getattr(tg_result, "messages", None))
                else ([up] if up else [])
            )
            LOGS.info(f"[pipeline] {upload_stage.summary}")

            retryable_delivery = any(
                result is not None and not result.success and getattr(result, "retryable", False)
                for result in (tg_result, tr_result)
            )
            if not upload_stage.overall_success or (
                retryable_delivery and ctx.queue_id in _tc.get_queue()
                and _tc.retry_attempts(ctx.queue_id) + 1 < _tc.MAX_JOB_RETRIES
            ):
                errors = []
                if tg_result and not tg_result.success:
                    errors.append(f"Telegram: {tg_result.error}")
                if tr_result and not tr_result.success:
                    errors.append(f"Turbo: {tr_result.error}")
                err_detail = "; ".join(errors) if errors else "unknown"
                active_results = [r for r in (tg_result, tr_result) if r is not None and not r.success]
                can_retry_upload = (
                    bool(active_results)
                    and any(getattr(r, "retryable", False) for r in active_results)
                    and ctx.queue_id is not None
                    and await _tc.schedule_retry(ctx.queue_id, err_detail, scope=_tc.upload_retry_scope(active_results), include_batches=True)
                )
                if can_retry_upload:
                    preserve_for_retry = True
                    await file_io(_tc.s_remove, ctx.thumb_path)
                    attempt_num = _tc._job_attempts[ctx.queue_id]
                    LOGS.warning(
                        f"[pipeline] Retryable upload failure (attempt {attempt_num}/{_tc.MAX_JOB_RETRIES}): {err_detail}"
                    )
                    self._ensure_checkpoint_preserved(ctx)
                    try:
                        if ctx.msg_p:
                            await _tc.edit_message(
                                ctx.msg_p,
                                f"`⚠️ Upload failed temporarily (attempt {attempt_num}/{_tc.MAX_JOB_RETRIES}). Retrying…`",
                                buttons=[],
                                force=True,
                                min_interval=0.0,
                                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                            )
                        if ctx.op:
                            await _tc.edit_message(
                                ctx.op,
                                f"`⚠️ Upload failed temporarily (attempt {attempt_num}/{_tc.MAX_JOB_RETRIES}). Retrying…`",
                                buttons=[],
                                force=True,
                                min_interval=0.0,
                                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                            )
                    except Exception:
                        pass
                    return

                from bot.workers.uploaders.coordinator import (
                    cleanup_split_upload_state,
                )

                await cleanup_split_upload_state(
                    ctx.cancel_token or ctx.enc_id, ctx.out, ctx.target_chat_id
                )
                LOGS.error(f"[pipeline] ALL UPLOADS FAILED | {err_detail}")
                await _tc.record_failure(
                    ctx.queue_id,
                    ctx.name,
                    err_detail or "Upload failed",
                    job_val=ctx.job_val,
                    timeline_job_id=ctx.enc_id,
                    err_type="UPLOAD",
                )
                _tc._record_quiet_job_outcome(ok=False)
                try:
                    if ctx.msg_p:
                        await _tc.edit_message(
                            ctx.msg_p,
                            f"`Upload failed: {err_detail}`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    if ctx.op:
                        await _tc.edit_message(
                            ctx.op,
                            f"`Upload failed: {err_detail}`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                except Exception:
                    pass
                if await retire_job():
                    await self._maybe_send_quiet_followups(ctx, _tc)
                return

            if ctx.msg_p:
                try:
                    await ctx.msg_p.delete()
                except Exception:
                    pass
            if ctx.op:
                try:
                    await ctx.op.delete()
                except Exception:
                    pass
            if tg_msgs and ctx.op:
                for part_msg in tg_msgs:
                    if hasattr(part_msg, "copy"):
                        try:
                            await tg_gate.execute(
                                part_msg.copy,
                                chat_id=ctx.log_channel,
                                priority=tg_gate.PRIORITY_NORMAL,
                                max_retries=2,
                            )
                        except Exception:
                            pass

            org_s = ctx.org_size or (
                await file_io(_tc.size_of, ctx.dl_to_clean) if (ctx.dl_to_clean and await file_io(file_exists, ctx.dl_to_clean)) else 0
            )
            out_s = await file_io(_tc.size_of, ctx.out) if (ctx.out and await file_io(file_exists, ctx.out)) else ctx.out_size
            pe = (100 - ((out_s / org_s) * 100)) if org_s > 0 else 0.0
            per = f"{pe:.2f}%"
            detail_notes: list[str] = []
            if ctx.job_preset_name:
                detail_notes.append(f"🎛 Preset: {ctx.job_preset_name}")
            if ctx.target_size_note:
                detail_notes.append(ctx.target_size_note)
            if ctx.watermark_note:
                detail_notes.append(f"💧 Watermark: {ctx.watermark_note}")
            if ctx.hdr_note:
                detail_notes.append(f"🌈 Tonemap: {ctx.hdr_note}")
            if ctx.vfr_guard_note:
                detail_notes.append(f"🎞 VFR Guard: {ctx.vfr_guard_note}")
            if ctx.container_guard_note:
                detail_notes.append(f"📦 Container Guard: {ctx.container_guard_note}")
            if ctx.size_guard_note:
                detail_notes.append(ctx.size_guard_note)
            if ctx.autocrop_note:
                detail_notes.append(f"✂️ Auto-Crop: {ctx.autocrop_note}")
            if ctx.hardsub_note:
                detail_notes.append(f"📝 Hardsub: {ctx.hardsub_note}")
            if ctx.loudnorm_note:
                detail_notes.append(f"🔊 Loudness: {ctx.loudnorm_note}")
            if ctx.smart_audio_note:
                detail_notes.append(f"🎵 {ctx.smart_audio_note}")
            if ctx.acrf_note:
                detail_notes.append(f"🎯 {ctx.acrf_note}")
            if ctx.track_policy_note:
                detail_notes.append(f"🎛 Tracks Rule: {ctx.track_policy_note}")
            if ctx.autorule_note:
                detail_notes.append(f"🧭 Auto-Rule: {ctx.autorule_note}")
            if ctx.spoiler:
                detail_notes.append("🫣 Privacy: Spoiler Mode")
            if ctx.resumed_stage:
                detail_notes.append(f"♻️ Resumed: {ctx.resumed_stage} checkpoint")
            if upload_stage.telegram and getattr(upload_stage.telegram, "part_count", 1) > 1:
                detail_notes.append(f"✂️ Telegram Auto-Split: {upload_stage.telegram.part_count} parts")
            if ctx.dup_info:
                detail_notes.append(f"♻️ History match: {ctx.dup_info.get('match_kind', '')}")
            if ctx.smart_remuxed:
                detail_notes.append(f"⚡ Mode: Smart Remuxed ({ctx.smart_remux_note})")
            if ctx.hw_fallback_used:
                detail_notes.append("🔄 Fallback: Software Encoder Retry")
            if ctx.oom_fallback_used:
                detail_notes.append("🧠 Fallback: Low-Memory OOM Retry")

            try:
                _kept_orig = bool(
                    ctx.out
                    and ctx.dl_to_clean
                    and os.path.abspath(ctx.out) == os.path.abspath(ctx.dl_to_clean)
                )
                from bot.utils.quarantine_utils import record_success
                from bot.workers.uploaders.coordinator import make_delivery_receipt

                from bot.utils.webhook_utils import emit
                emit("encode_completed", name=ctx.name, input_bytes=org_s, output_bytes=out_s)
                await record_success(ctx.queue_id)
                await _tc.record_encode_history(
                    name=path_split(ctx.out)[1] if ctx.out else ctx.name,
                    input_bytes=org_s,
                    output_bytes=out_s,
                    elapsed_s=ctx.encode_s,
                    codec=("copy" if _kept_orig else _tc._extract_target_codec(ctx.nani, remuxed=ctx.smart_remuxed)),
                    preset=ctx.job_preset_name or "",
                    remuxed=ctx.smart_remuxed,
                    fallback=bool(ctx.hw_fallback_used or ctx.oom_fallback_used),
                    media_seconds=ctx.input_duration,
                    dl_seconds=ctx.dl_s,
                    up_seconds=max(0.0, eut - sut),
                    height=ctx.rec_height,
                    file_unique_id=ctx.rec_uid,
                    delivery_receipt=make_delivery_receipt(
                        ctx.variant_fp, tg_result, ctx.target_chat_id, saved_bytes=org_s,
                        encode_sec=ctx.encode_s, caption=ctx.caption, parse_mode=ctx.caption_parse_mode,
                    ),
                    lineage=_tc.job_lineage(ctx.lineage, tg_result, ctx.target_chat_id),
                    timeline_job_id=str(ctx.enc_id or ctx.queue_id),
                    avg_fps=float(getattr(ctx, "avg_fps", 0.0) or 0.0),
                )
            except Exception as hist_exc:
                LOGS.warning(f"[pipeline] Failed to record encode history: {hist_exc}")

            _tc._record_quiet_job_outcome(
                ok=True,
                saved_bytes=max(0, org_s - out_s),
                name=ctx.name,
                input_bytes=org_s,
                output_bytes=out_s,
                auto_healed=bool(ctx.oom_fallback_used),
                chat_id=ctx.chat_id,
            )

            out_profile = dict(ctx.out_profile) if ctx.out_profile is not None else None
            mi = ctx.sminfo
            eff_fc = conf.FCHANNEL if ctx.fchannel is None else ctx.fchannel
            need_mi = bool(up) and (not ctx.quiet_mode or bool(eff_fc))
            want_dl_mi = bool(need_mi and not mi and ctx.dl_to_clean and await file_io(file_exists, ctx.dl_to_clean))
            mi_fetched = bool(mi)

            if up:
                async def _fetch_dl_mi() -> None:
                    nonlocal mi, mi_fetched
                    if mi_fetched or not (ctx.dl_to_clean and await file_io(file_exists, ctx.dl_to_clean)):
                        return
                    mi_fetched = True
                    try:
                        mi = await _tc.info(ctx.dl_to_clean)
                    except Exception:
                        mi = None

                from bot.utils.preview_sources import resolve_preview_sources

                shared_pool_dir = None
                shared_pool_frames: list[tuple[float, str]] = []

                async def _run_gallery() -> None:
                    ss_items = []
                    gal_owned_dir = None
                    try:
                        from bot.utils.screenshot_utils import (
                            cleanup_screenshots,
                            format_timestamp,
                            generate_screenshots,
                            overlay_timestamp_badge,
                        )
                        from bot.workers.uploaders.gallery import (
                            copy_gallery_to_log,
                            upload_screenshot_gallery,
                        )

                        if shared_pool_frames:
                            n_pool = len(shared_pool_frames)
                            pick_count = min(10, n_pool)
                            if pick_count == n_pool:
                                chosen = list(shared_pool_frames)
                            else:
                                chosen = [
                                    shared_pool_frames[int(round(i * (n_pool - 1) / max(1, pick_count - 1)))]
                                    for i in range(pick_count)
                                ]
                            gal_owned_dir = safe_join_under("temp", f"gal_{uuid.uuid4().hex[:10]}")
                            await file_io(os.makedirs, gal_owned_dir, exist_ok=True)
                            dur_ref = preview_sources.screenshot_duration(out_profile, ctx.input_duration)
                            from bot.utils.telemetry import should_serialize_stage3

                            gal_sem = asyncio.Semaphore(1 if should_serialize_stage3() else 2)

                            async def _prep_gal_frame(idx: int, ts_v: float, src_p: str):
                                async with gal_sem:
                                    dst_p = os.path.join(gal_owned_dir, f"screenshot_{idx:03d}.jpg")
                                    await file_io(shutil.copy2, src_p, dst_p)
                                    ts_str = format_timestamp(ts_v, dur_ref or ts_v)
                                    await file_io(overlay_timestamp_badge, dst_p, ts_str, title=ctx.name)
                                    return (ts_v, dst_p)

                            ss_items = list(
                                await gather_post_work(
                                    *(_prep_gal_frame(i, t, p) for i, (t, p) in enumerate(chosen, start=1))
                                )
                            )
                        else:
                            LOGS.info(f"[pipeline] Generating 10 screenshots from: {preview_sources.screenshot_path}")
                            ss_items = await generate_screenshots(
                                video_path=preview_sources.screenshot_path,
                                title=ctx.name,
                                count=10,
                            )
                        if ss_items:
                            gallery_reply_id = up.id if hasattr(up, "id") else None
                            gallery_res = await upload_screenshot_gallery(
                                chat_id=ctx.target_chat_id,
                                screenshot_items=ss_items,
                                reply_to_message_id=gallery_reply_id,
                                title=ctx.name,
                                screenshot_dir=gal_owned_dir,
                                has_spoiler=ctx.spoiler,
                                **({"content_category": "nsfw"} if ctx.content_category == "nsfw" else {}),
                            )
                            if gallery_res and ctx.log_channel and ctx.op:
                                await copy_gallery_to_log(gallery_res, ctx.log_channel, source_chat_id=ctx.target_chat_id)
                    except Exception as exc:
                        LOGS.error(f"[pipeline] Screenshot gallery stage failed: {exc}")
                    finally:
                        if gal_owned_dir:
                            await file_io(_tc.s_remove, gal_owned_dir, folders=True)
                        elif ss_items:
                            try:
                                from bot.utils.screenshot_utils import (
                                    cleanup_screenshots,
                                )

                                cleanup_screenshots(ss_items)
                            except Exception:
                                pass

                async def _run_auto_sample() -> None:
                    sample_dir = None
                    try:
                        from bot.utils.sample_utils import (
                            _visual_sampling_interval,
                            build_auto_sample_options,
                            format_auto_sample_caption,
                            generate_sample_montage,
                            get_effective_auto_sample_min_duration,
                        )
                        from bot.workers.uploaders.upload import (
                            Uploader as _SampleUploader,
                        )

                        valid_out_profile = (
                            out_profile
                            if isinstance(out_profile, dict) and float(out_profile.get("duration") or 0.0) > 0.0
                            else None
                        )
                        meta_d = valid_out_profile or await asyncio.wait_for(
                            _tc.probe_media_details(ctx.out, timeout=20.0), timeout=25.0
                        )
                        dur = _visual_sampling_interval(meta_d)[1] if isinstance(meta_d, dict) else None
                        min_dur = get_effective_auto_sample_min_duration()
                        s_opts, plan = build_auto_sample_options(
                            dur,
                            getattr(conf, "AUTO_SAMPLE_ARGS", "-res 480 -q 32 -preset superfast -fps 24"),
                            min_duration=min_dur,
                        )
                        if s_opts is None or plan is None:
                            return
                        sample_dir = safe_join_under("temp", f"sample_{uuid.uuid4().hex[:10]}")
                        sample_path, s_segs, _ = await asyncio.wait_for(
                            generate_sample_montage(
                                ctx.out,
                                sample_dir,
                                s_opts,
                                output_name=ctx.fname,
                                prefetched_meta=meta_d,
                            ),
                            timeout=180.0,
                        )
                        num_c, clip_s = plan
                        s_cap = format_auto_sample_caption(
                            ctx.fname,
                            dur,
                            len(s_segs) or num_c,
                            clip_s,
                            segments=s_segs,
                        )
                        s_up = _SampleUploader(ctx.sender_id_num, f"as:{ctx.target_c_id}:{getattr(up, 'id', 0)}")
                        s_msg = await asyncio.wait_for(
                            s_up.start(
                                ctx.target_chat_id,
                                sample_path,
                                None,
                                None,
                                s_cap,
                                up,
                                force_video=True,
                                has_spoiler=ctx.spoiler,
                            ),
                            timeout=180.0,
                        )
                        if s_msg and ctx.log_channel and ctx.op and hasattr(s_msg, "copy"):
                            await tg_gate.execute(
                                s_msg.copy,
                                chat_id=ctx.log_channel,
                                priority=tg_gate.PRIORITY_NORMAL,
                                max_retries=2,
                            )
                    except TimeoutError:
                        LOGS.warning("[AutoSample] Timed out generating/uploading highlights (non-fatal)")
                    except asyncio.CancelledError:
                        cur = asyncio.current_task()
                        if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                            raise
                    except Exception as as_exc:
                        LOGS.error(f"[AutoSample] Stage failed (non-fatal): {as_exc}")
                    finally:
                        if sample_dir:
                            await file_io(_tc.s_remove, sample_dir, folders=True)

                async def _run_auto_sheet() -> None:
                    sheet_dir = None
                    try:
                        from bot.utils.sheet_utils import (
                            SheetOptions,
                            format_sheet_caption,
                            generate_contact_sheet,
                            upload_contact_sheet,
                        )

                        sheet_opts = SheetOptions(rows=4, cols=4, as_doc=False)
                        sheet_dir = safe_join_under("temp", f"sheet_{uuid.uuid4().hex[:10]}")
                        valid_sheet_meta = preview_sources.sheet_metadata(out_profile)
                        sheet_path, smeta = await asyncio.wait_for(
                            generate_contact_sheet(
                                preview_sources.sheet_path,
                                sheet_dir,
                                sheet_opts,
                                display_name=ctx.fname,
                                prefetched_meta=valid_sheet_meta,
                                prefetched_frames=shared_pool_frames or None,
                            ),
                            timeout=120.0,
                        )
                        sh_cap = format_sheet_caption(
                            ctx.fname, sheet_opts, smeta,
                            **({"content_category": "nsfw"} if ctx.content_category == "nsfw" else {}),
                        )
                        sh_msg = await asyncio.wait_for(
                            upload_contact_sheet(
                                ctx.target_chat_id,
                                sheet_path,
                                sh_cap,
                                reply_to_msg=up,
                                as_doc=False,
                                has_spoiler=ctx.spoiler,
                            ),
                            timeout=60.0,
                        )
                        if sh_msg and ctx.log_channel and ctx.op and hasattr(sh_msg, "copy"):
                            await tg_gate.execute(
                                sh_msg.copy,
                                chat_id=ctx.log_channel,
                                priority=tg_gate.PRIORITY_NORMAL,
                                max_retries=2,
                            )
                    except TimeoutError:
                        LOGS.warning("[AutoSheet] Timed out generating/uploading contact sheet (non-fatal)")
                    except asyncio.CancelledError:
                        cur = asyncio.current_task()
                        if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                            raise
                    except Exception as sh_exc:
                        LOGS.error(f"[AutoSheet] Stage failed (non-fatal): {sh_exc}")
                    finally:
                        if sheet_dir:
                            await file_io(_tc.s_remove, sheet_dir, folders=True)

                if await file_io(file_exists, ctx.out) and not ctx.quiet_mode:
                    want_sample = bool(getattr(_bot, "auto_sample", conf.AUTO_SAMPLE))
                    want_sheet = bool(getattr(_bot, "auto_sheet", getattr(conf, "AUTO_SHEET", False)))
                    if out_profile is None:
                        try:
                            from bot.utils.media_profile import probe_media_profile

                            out_profile = await asyncio.wait_for(probe_media_profile(ctx.out, timeout=20.0), timeout=25.0)
                        except Exception:
                            out_profile = None
                    preview_sources = await resolve_preview_sources(
                        _bot, ctx.dl_to_clean, ctx.out, want_sheet=want_sheet
                    )
                    try:
                        from bot.utils.telemetry import (
                            Stage3CacheAdvice,
                            should_serialize_stage3,
                            wait_for_stage3_ram_gate,
                        )

                        serialize_s3 = should_serialize_stage3()
                        cache_advice = Stage3CacheAdvice(ctx.out)
                        if want_sheet and preview_sources.can_share_frames:
                            if await wait_for_stage3_ram_gate("shared_frame_pool", cache_advice=cache_advice):
                                try:
                                    from bot.utils.screenshot_utils import (
                                        generate_screenshots,
                                    )
                                    from bot.utils.sheet_utils import (
                                        get_sheet_frame_semaphore,
                                    )

                                    shared_pool_dir = safe_join_under("temp", f"fpool_{uuid.uuid4().hex[:10]}")
                                    await file_io(os.makedirs, shared_pool_dir, exist_ok=True)
                                    async with get_sheet_frame_semaphore():
                                        shared_pool_frames = await asyncio.wait_for(
                                            generate_screenshots(
                                                video_path=preview_sources.screenshot_path,
                                                title=ctx.name,
                                                count=16,
                                                work_dir=shared_pool_dir,
                                                overlay_timestamps=False,
                                            ),
                                            timeout=90.0,
                                        )
                                except Exception as pool_exc:
                                    LOGS.debug(f"[pipeline] Shared frame pool skipped: {pool_exc}")
                                    shared_pool_frames = []

                        gallery_deferred = False
                        async def _gated_gallery() -> None:
                            nonlocal gallery_deferred
                            if shared_pool_frames or await wait_for_stage3_ram_gate("gallery", cache_advice=cache_advice):
                                await _run_gallery()
                            else:
                                gallery_deferred = True

                        async def _gated_sample() -> None:
                            # Preserve recovery opportunities for a deferred gallery or later sheet.
                            if serialize_s3 and not gallery_deferred and not want_sheet:
                                from bot.utils.sample_utils import skip_known_short_auto_sample
                                if skip_known_short_auto_sample(
                                    out_profile,
                                    getattr(conf, "AUTO_SAMPLE_ARGS", "-res 480 -q 32 -preset superfast -fps 24"),
                                ):
                                    return
                            if await wait_for_stage3_ram_gate("auto_sample", cache_advice=cache_advice):
                                await _run_auto_sample()

                        async def _gated_sheet() -> None:
                            if shared_pool_frames or await wait_for_stage3_ram_gate("auto_sheet", cache_advice=cache_advice):
                                await _run_auto_sheet()

                        post_tasks = [_gated_gallery]
                        if want_sample:
                            post_tasks.append(_gated_sample)
                        if want_sheet:
                            post_tasks.append(_gated_sheet)
                        if want_dl_mi and not mi_fetched:
                            post_tasks.append(_fetch_dl_mi)
                        await run_post_tasks(post_tasks, serialize_s3)
                        # Other optional work may have released memory while the
                        # output is still owned by this job. Recheck once, without
                        # relaxing the safety gate or waiting another 20 seconds.
                        if gallery_deferred and await wait_for_stage3_ram_gate("gallery_retry", max_wait_s=0.0):
                            LOGS.info("[Stage3Gate] RAM recovered; running previously deferred gallery")
                            await _run_gallery()
                    finally:
                        if shared_pool_dir:
                            await file_io(_tc.s_remove, shared_pool_dir, folders=True)

                if want_dl_mi and not mi_fetched:
                    await _fetch_dl_mi()

                forward_task = track_background_task(
                    _tc.forward_(
                        ctx.name,
                        ctx.out,
                        tg_msgs if len(tg_msgs) > 1 else up,
                        mi,
                        ctx.f,
                        ctx.ani,
                        ctx.n,
                        ctx.param_file,
                        queue_id=ctx.queue_id,
                        remaining_jobs=ctx.remaining_jobs,
                        current_name=ctx.name,
                        pending_files=list(ctx.pending_files),
                        fchannel=ctx.fchannel,
                        fbanner=ctx.fbanner,
                        fsticker=ctx.fsticker,
                        fcodec=ctx.fcodec,
                    ),
                    name=f"forward:{ctx.queue_id}",
                )

            if upload_stage.turbo and upload_stage.turbo.success:
                ti = upload_stage.turbo
                detail_notes.append(f"TurboViPlay Status: {ti.state}")
                if ti.video_id:
                    detail_notes.append(f"TurboViPlay video_id: {ti.video_id}")
            elif upload_stage.turbo and not upload_stage.turbo.success:
                ti = upload_stage.turbo
                err_txt = ti.error or "Upload failed"
                detail_notes.append(f"TurboViPlay: ❌ {ti.state} ({err_txt})")

            dl_verb = "Cached" if ctx.cached_dl else "Downloaded"
            phase_lines = [
                f"• {dl_verb} in {ctx.dtime}",
                f"• Encoded in {ctx.etime}",
            ]
            if ctx.mux_msg:
                phase_lines.append(f"• {ctx.mux_msg.strip()}")
            phase_lines.append(f"• Uploaded in {utime}")
            phase_lines.extend(detail_notes)

            try:
                from bot.utils.media_profile import probe_media_profile
                from bot.utils.ui_utils import format_encode_diff

                if out_profile is None and ctx.out and await file_io(file_exists, ctx.out):
                    try:
                        out_profile = await asyncio.wait_for(
                            probe_media_profile(ctx.out, timeout=15.0), timeout=20.0
                        )
                    except Exception:
                        out_profile = dict(ctx.out_profile) if ctx.out_profile is not None else None
                src_meta_dict = dict(ctx.src_meta) if ctx.src_meta is not None else None
                if src_meta_dict is None and ctx.dl_to_clean and await file_io(file_exists, ctx.dl_to_clean):
                    try:
                        src_meta_dict = await asyncio.wait_for(
                            probe_media_profile(ctx.dl_to_clean, timeout=15.0), timeout=20.0
                        )
                    except Exception:
                        src_meta_dict = None

                diff_fname = path_split(ctx.out)[1] if ctx.out else ctx.name
                diff_mode_notes = " · ".join(
                    x
                    for x in (
                        f"Preset: {ctx.job_preset_name}" if ctx.job_preset_name else "",
                        ctx.smart_remux_note if ctx.smart_remuxed else "",
                        ctx.hdr_note or "",
                        ctx.autocrop_note or "",
                        ctx.track_policy_note or "",
                    )
                    if x
                )
                diff_inline = format_encode_diff(
                    src_meta_dict,
                    out_profile,
                    input_bytes=org_s,
                    output_bytes=out_s,
                    elapsed_s=ctx.encode_s,
                    filename=diff_fname,
                    mode_note=diff_mode_notes,
                    as_card=False,
                )
                diff_card = format_encode_diff(
                    src_meta_dict,
                    out_profile,
                    input_bytes=org_s,
                    output_bytes=out_s,
                    elapsed_s=ctx.encode_s,
                    filename=diff_fname,
                    mode_note=diff_mode_notes,
                    as_card=True,
                )
                _bot.last_encode_diff = diff_card
                if not isinstance(getattr(_bot, "recent_encode_diffs", None), list):
                    _bot.recent_encode_diffs = []
                _bot.recent_encode_diffs.append(diff_card)
                if len(_bot.recent_encode_diffs) > 10:
                    del _bot.recent_encode_diffs[:-10]
                if diff_inline:
                    phase_lines.append("")
                    phase_lines.extend(diff_inline.splitlines())
            except Exception as diff_exc:
                LOGS.debug(f"[pipeline] Diff card generation skipped: {diff_exc}")

            stats_html = build_encode_stats_html(
                path_split(ctx.out)[1] if ctx.out else ctx.name,
                org_s,
                out_s,
                per,
                phase_lines,
            )

            mi_parts = []
            if ctx.rlsgrp:
                mi_parts.append(f"<b>🏷 Source:</b> <code>[{html_escape(ctx.rlsgrp)}]</code>")
            if mi:
                mi_parts.append(f'<b>📊 MediaInfo:</b> <a href="{html_escape(mi, quote=True)}">View Report</a>')
            mi_html = "\n\n".join(mi_parts)

            if up:
                if not ctx.quiet_mode:
                    if mi_html:
                        try:
                            mi_msg = await tg_gate.execute(
                                up.reply,
                                mi_html,
                                parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                                disable_web_page_preview=True,
                                max_retries=2,
                            )
                            if mi_msg and ctx.op:
                                try:
                                    await tg_gate.execute(
                                        mi_msg.copy,
                                        chat_id=ctx.log_channel,
                                        priority=tg_gate.PRIORITY_NORMAL,
                                        max_retries=2,
                                    )
                                except Exception:
                                    pass
                        except Exception:
                            pass

                    try:
                        st_msg = await tg_gate.execute(
                            up.reply,
                            stats_html,
                            parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                            disable_web_page_preview=True,
                            max_retries=2,
                        )
                        if st_msg and ctx.op:
                            try:
                                await tg_gate.execute(
                                    st_msg.copy,
                                    chat_id=ctx.log_channel,
                                    priority=tg_gate.PRIORITY_NORMAL,
                                    max_retries=2,
                                )
                            except Exception:
                                pass
                    except Exception:
                        pass
                elif ctx.op:
                    try:
                        await _tc.reply_message(
                            ctx.op,
                            stats_html,
                            quote=True,
                            parse_mode="html",
                            disable_preview=True,
                            max_retries=2,
                            max_wait=5.0,
                            raise_on_flood=False,
                        )
                    except Exception:
                        pass
                if forward_task:
                    await forward_task
                    forward_task = None
            elif ctx.log_channel:
                try:
                    await _tc.pyro.send_message(
                        ctx.log_channel,
                        stats_html,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                    )
                except Exception:
                    pass

            if await retire_job():
                await self._maybe_send_quiet_followups(ctx, _tc)

        except asyncio.CancelledError:
            # SIGTERM / shutdown cancellation: preserve out, dl_to_clean, _bot.queue entry,
            # and .job_journal.json ENCODED checkpoint so the job resumes directly at upload on reboot!
            # A job removed from memory can still exist in the durable queue while saves are pending.
            _still_queued = ctx.queue_id is not None and ctx.queue_id in _tc.get_queue()
            preserve_for_retry = retirement_pending or (
                bool(self._preserve_checkpoints_on_cancel) and _still_queued
            )
            cancelled_by_shutdown = True
            if preserve_for_retry:
                LOGS.info(
                    f"[pipeline] Stage 3 cancelled for queue_id={ctx.queue_id}; "
                    f"preserving ENCODED checkpoint and output for resume."
                )
            else:
                LOGS.info(
                    f"[pipeline] Stage 3 cancelled for queue_id={ctx.queue_id} (cleanup/abort); "
                    f"skipping checkpoint preservation."
                )
            if forward_task and not forward_task.done():
                forward_task.cancel()
            await file_io(_tc.s_remove, ctx.thumb_path)
            if preserve_for_retry and _still_queued:
                self._ensure_checkpoint_preserved(ctx)
            raise

        except Exception as exc:
            await _tc.logger(exc)
            if retirement_pending or str(exc) == "Database refused retry":
                preserve_for_retry = True
                if self._preserve_checkpoints_on_cancel:
                    self._ensure_checkpoint_preserved(ctx)
                LOGS.warning(
                    f"[pipeline] Preserving Stage 3 job {ctx.queue_id} after post-upload/retry-DB error: {exc}"
                )
            elif await _tc.schedule_retry(ctx.queue_id, type(exc).__name__, include_batches=True):
                preserve_for_retry = True
                self._ensure_checkpoint_preserved(ctx)
                await file_io(_tc.s_remove, ctx.thumb_path)
                LOGS.warning(
                    f"[pipeline] Preserving Stage 3 job {ctx.queue_id} & ENCODED checkpoint after error: {exc}"
                )
            else:
                await _tc.record_failure(
                    ctx.queue_id,
                    ctx.name,
                    f"{type(exc).__name__}: {exc}",
                    job_val=ctx.job_val,
                    timeline_job_id=ctx.enc_id,
                    err_type=type(exc).__name__,
                )
                _tc._record_quiet_job_outcome(ok=False)
                await retire_job()

        finally:
            cleanup_video_cover(ctx.video_cover_override)
            if forward_task is not None:
                if not forward_task.done():
                    try:
                        if cancelled_by_shutdown:
                            forward_task.cancel()
                            await asyncio.wait_for(asyncio.gather(forward_task, return_exceptions=True), timeout=0.2)
                        else:
                            await asyncio.wait_for(asyncio.shield(forward_task), timeout=15)
                    except TimeoutError:
                        forward_task.cancel()
                    except Exception:
                        pass
                if not cancelled_by_shutdown:
                    try:
                        await forward_task
                    except (asyncio.CancelledError, Exception):
                        pass

            self._cleanup_cancel_markers(ctx)
            if not preserve_for_retry and not retirement_pending:
                try:
                    await file_io(_tc.s_remove, ctx.thumb_path, ctx.out)
                except Exception:
                    pass
                await self._cleanup_download_source(ctx, _tc)
                if ctx.queue_id is not None:
                    try:
                        await asyncio.to_thread(clear_checkpoint, ctx.queue_id)
                    except Exception:
                        pass
                    try:
                        clear_job_map_override(ctx.queue_id)
                    except Exception:
                        pass


upload_pipeline = UploadPipelineManager(maxsize=1)
