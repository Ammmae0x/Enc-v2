"""
UploadCoordinator — orchestrates direct multi-destination delivery of validated media.

Supports destinations in any combination:
  - telegram: Direct streaming upload via Pyrogram
  - turbo: Direct Web Upload via TurboViPlay API (streamed multipart/form-data)

Guarantees:
  1. Single encoding/muxing work is reused across all destinations.
  2. Failure isolation: failure in one destination does not abort or invalidate another.
  3. Safe direct upload lifecycle: local file is streamed directly from disk to each destination.
  4. Bounded RAM usage: file streaming without full in-memory buffering.
  5. Immediate post-upload file cleanup after all selected destinations reach terminal state.
"""

from bot.utils.file_io import file_io
import asyncio
import inspect
import os
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from bot import LOGS, pyro, pyro_errors
from bot.config import _bot, conf
from bot.utils.ui_utils import clamp_telegram_caption, nsfw_delivery_caption
from bot.workers.uploaders.receipts import DeliverySettlementError
from bot.workers.uploaders.turbo import (
    TurboUploadResult,
    upload_to_turbo_direct,
)
from bot.workers.uploaders.upload import Uploader as TelegramUploader

_SPLIT_UPLOAD_STATES: dict[tuple[str, str, str], dict[str, Any]] = {}


def _split_state_key(
    _id: str,
    filepath: str,
    chat_id: Any,
    file_fp: tuple[int, int | None] | None = None,
) -> tuple[str, str, str]:
    abs_p = os.path.abspath(filepath)
    if file_fp is None and filepath and os.path.isfile(filepath):
        try:
            _st = os.stat(filepath)
            file_fp = (_st.st_size, _st.st_mtime_ns)
        except OSError:
            file_fp = None
    fp_tok = f"{file_fp[0]}:{file_fp[1]}" if file_fp is not None else str(_id)
    return (abs_p, str(chat_id), fp_tok)


def _remaining_split_parts_exist(parts, completed_parts) -> bool:
    """A cached split is reusable when every not-yet-uploaded part exists."""
    from bot.workers.uploaders.receipts import normalize_split_parts

    completed = normalize_split_parts(completed_parts) if isinstance(completed_parts, dict) else completed_parts
    return bool(parts) and all(
        os.path.isfile(path)
        for idx, path in enumerate(parts, start=1)
        if idx not in completed
    )


def has_reusable_split_parts(filepath: str, chat_id: Any, *, expected_size: int) -> bool:
    """Check the exact managed split receipt without changing upload state.

    Used by disk admission to avoid charging again for parts already on
    disk. Unknown, changed or concurrently removed state remains conservative.
    """
    if not filepath:
        return False
    try:
        if not os.path.isfile(filepath):
            return False
        st = os.stat(filepath)
        if st.st_size != expected_size:
            return False
        fingerprint = (st.st_size, st.st_mtime_ns)
        key = _split_state_key("", filepath, chat_id, file_fp=fingerprint)
        state = dict(_SPLIT_UPLOAD_STATES.get(key) or {})
        if state.get("fingerprint") != fingerprint:
            return False
        parts = state.get("parts")
        completed = state.get("completed_parts") or {}
        if not isinstance(parts, (list, tuple)) or not isinstance(completed, Mapping):
            return False
        return _remaining_split_parts_exist(tuple(parts), frozenset(completed))
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


async def cleanup_split_upload_state(
    _id: str | None = None,
    filepath: str | None = None,
    chat_id: Any = None,
) -> None:
    """Remove preserved split-upload temp directory and cached part state after completion, cancel, or exhaustion."""
    if not _id and not filepath:
        return
    if filepath:
        abs_p = os.path.abspath(filepath)
        chat_s = str(chat_id)
        keys = [
            k
            for k, st in list(_SPLIT_UPLOAD_STATES.items())
            if (k[0] == abs_p and k[1] == chat_s)
            or (isinstance(st, dict) and _id and st.get("owner_id") == str(_id))
        ]
    else:
        keys = [
            k
            for k, st in list(_SPLIT_UPLOAD_STATES.items())
            if k[0] == str(_id) or (isinstance(st, dict) and st.get("owner_id") == str(_id))
        ]
    dirs_to_rm: list[str] = []
    for k in keys:
        st = _SPLIT_UPLOAD_STATES.pop(k, None)
        if isinstance(st, dict) and st.get("split_dir"):
            dirs_to_rm.append(str(st["split_dir"]))
    if dirs_to_rm:
        from bot.utils.os_utils import async_rmtree

        for d in dirs_to_rm:
            if await file_io(os.path.isdir, d):
                await async_rmtree(d)


async def prune_orphaned_split_uploads():
    from bot import queue_lock
    from bot.utils.os_utils import async_rmtree, safe_resolve_under
    from bot.workers.auto.pipeline import upload_pipeline

    async with queue_lock:
        live = {str(qid) for qid in _bot.queue}
        live.update(str(qid) for qid in upload_pipeline.in_flight_qids)
        stale = [
            _SPLIT_UPLOAD_STATES.pop(key)
            for key, state in list(_SPLIT_UPLOAD_STATES.items())
            if state.get("queue_id") is not None and state["queue_id"] not in live
        ]
    for state in stale:
        if path := state.get("split_dir"):
            try:
                target = await file_io(safe_resolve_under, "temp", path, allow_prefix_overlap=True)
            except (ValueError, OSError, RuntimeError):
                continue
            if target.name.startswith("tgsplit_"):
                await async_rmtree(str(target))


async def _settle_delivery_task(task):
    completion = asyncio.gather(task, return_exceptions=True)
    while not completion.done():
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError:
            continue
    return completion.result()[0]


@dataclass
class UploadResult:
    destination: str
    success: bool
    state: str = "PENDING"  # "SUCCESS", "FAILED", "CANCELLED"
    # Telegram
    message: Any = None
    messages: list[Any] = field(default_factory=list)
    part_count: int = 1
    message_ids: tuple[int, ...] = ()
    # Turbo
    video_id: str | None = None
    slug: str | None = None
    turbo_title: str | None = None
    # Errors & Diagnostics
    error: str | None = None
    retryable: bool = False
    # Exact Telegram file identity restored from a confirmed durable receipt.
    output_file_unique_id: str | None = None
    receipt_unconfirmed: bool = False


@dataclass
class UploadStageResult:
    telegram: UploadResult | None = None
    turbo: UploadResult | None = None

    @property
    def overall_success(self) -> bool:
        """True if at least one enabled destination succeeded."""
        results = [r for r in (self.telegram, self.turbo) if r is not None]
        return any(r.success for r in results)

    @property
    def overall_status(self) -> str:
        results = [r for r in (self.telegram, self.turbo) if r is not None]
        if not results:
            return "FAILED"

        all_success = all(r.state == "SUCCESS" for r in results)
        if all_success:
            return "SUCCESS"

        all_failed = all(r.state in ("FAILED", "CANCELLED") for r in results)
        if all_failed:
            return "FAILED"

        return "PARTIAL_SUCCESS"

    @property
    def summary(self) -> str:
        lines = ["Upload Status:"]
        if self.telegram:
            icon = "✅" if self.telegram.success else "❌"
            lines.append(f"  Telegram: {icon} ({self.telegram.state})")
            if not self.telegram.success and self.telegram.error:
                lines.append(f"    Reason: {self.telegram.error}")

        if self.turbo:
            icon = "✅" if self.turbo.success else "❌"
            lines.append(f"  TurboViPlay: {icon} ({self.turbo.state})")
            if self.turbo.success:
                if self.turbo.video_id:
                    lines.append(f"    video_id: {self.turbo.video_id}")
            elif self.turbo.error:
                lines.append(f"    Reason: {self.turbo.error}")

        return "\n".join(lines)


async def upload_to_all(
    filepath: str,
    # Telegram params
    chat_id: int,
    reply_msg: Any,
    thumb: str,
    caption: str,
    message: Any,
    sender_id: int,
    _id: str,
    # Common metadata
    title: str | None = None,
    has_spoiler: bool | None = None,
    skip_targets: set[str] | None = None,
    on_target_done: Callable[[str, UploadResult], Any] | None = None,
    targets: list[str] | tuple[str, ...] | None = None,
    caption_template: str | None = None,
    caption_context: Mapping[str, Any] | None = None,
    caption_parse_mode: Any | None = None,
    cancel_token: str | None = None,
    video_cover_override: str | None = None,
    video_settings: dict | None = None,
    split_state: dict[str, Any] | None = None,
    content_category: str | None = None,
    dashboard_slot_sink: Callable[[Any], None] | None = None,
    delivery_receipts=None,
) -> UploadStageResult:
    """
    Upload the validated final local output to all configured destinations directly.
    """
    targets = list(targets) if targets is not None else conf.UPLOAD_TARGETS
    stage = UploadStageResult()
    skip_set = {str(t).lower() for t in (skip_targets or ())}
    eff_cancel_id = cancel_token or _id

    async def deliver(destination, upload, *args, **kwargs):
        if delivery_receipts is None:
            return await upload(*args, **kwargs)

        from bot.utils.transfer_watchdog import observe_upload

        async def finish(result):
            task = asyncio.create_task(delivery_receipts.finish(destination, chat_id, result))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await _settle_delivery_task(task)
                raise

        start = asyncio.create_task(delivery_receipts.begin(destination, chat_id))
        if upload is _upload_telegram:
            kwargs["delivery_receipts"] = delivery_receipts
        with observe_upload() as bytes_fully_sent:
            try:
                await asyncio.shield(start)
                result = await upload(*args, **kwargs)
            except asyncio.CancelledError:
                if not isinstance(await _settle_delivery_task(start), BaseException):
                    settlement = asyncio.create_task(delivery_receipts.finish(
                        destination, chat_id,
                        UploadResult(destination=destination, success=False, state="CANCELLED",
                                     receipt_unconfirmed=bytes_fully_sent()),
                    ))
                    if isinstance(await _settle_delivery_task(settlement), Exception):
                        LOGS.warning("[coordinator] Cancelled %s delivery still awaiting settlement", destination)
                raise
            if result.state == "CANCELLED" and bytes_fully_sent():
                result.receipt_unconfirmed = True
        await finish(result)
        return result

    async def _cancel_peer(task: asyncio.Task, dest: str) -> UploadResult:
        task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            parent = asyncio.current_task()
            if parent is not None and parent.cancelling():
                raise
            return UploadResult(
                destination=dest,
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )

    async def _notify_done(dest: str, res: UploadResult | None):
        if on_target_done is None or res is None or not res.success:
            return
        try:
            rv = on_target_done(dest, res)
            if inspect.isawaitable(rv):
                await rv
        except Exception as cb_exc:
            LOGS.warning(f"[coordinator] on_target_done({dest}) callback failed: {cb_exc}")

    if not title:
        title = os.path.basename(filepath)

    LOGS.info(
        f"[coordinator] Starting direct uploads to targets={targets} | "
        f"skip={sorted(skip_set)} | file={os.path.basename(filepath)}"
    )

    want_tg = "telegram" in targets
    want_turbo = "turbo" in targets

    if delivery_receipts is not None:
        if delivery_receipts.has_records():
            skip_set.clear()
        for destination, wanted in (("telegram", want_tg), ("turbo", want_turbo)):
            if wanted and (receipt := delivery_receipts.confirmed(destination, chat_id)):
                setattr(stage, destination, UploadResult(
                    destination=destination, success=True, state="SUCCESS",
                    part_count=receipt.get("part_count", 1),
                    message_ids=tuple(receipt.get("message_ids") or ()),
                    video_id=receipt.get("video_id"), slug=receipt.get("slug"),
                    output_file_unique_id=receipt.get("output_file_unique_id") if destination == "telegram" else None,
                ))
                skip_set.add(destination)
    if want_tg and "telegram" in skip_set:
        LOGS.info("[coordinator] Skipping Telegram upload (already completed in checkpoint).")
        stage.telegram = stage.telegram or UploadResult(destination="telegram", success=True, state="SUCCESS")
        want_tg = False
    if want_turbo and "turbo" in skip_set:
        LOGS.info("[coordinator] Skipping TurboViPlay upload (already completed in checkpoint).")
        stage.turbo = stage.turbo or UploadResult(destination="turbo", success=True, state="SUCCESS")
        want_turbo = False

    if want_tg and want_turbo:
        from bot.utils.bot_utils import enc_canceller, u_cancelled

        if eff_cancel_id and (enc_canceller().get(eff_cancel_id) or eff_cancel_id in u_cancelled()):
            stage.telegram = UploadResult(
                destination="telegram",
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
            stage.turbo = UploadResult(
                destination="turbo",
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
        else:
            tg_task = asyncio.create_task(
                deliver("telegram", _upload_telegram,
                    filepath,
                    chat_id,
                    reply_msg,
                    thumb,
                    caption,
                    message,
                    sender_id,
                    eff_cancel_id,
                    has_spoiler=has_spoiler,
                    caption_template=caption_template,
                    caption_context=caption_context,
                    caption_parse_mode=caption_parse_mode,
                    video_cover_override=video_cover_override,
                    **({"video_settings": video_settings} if video_settings else {}),
                    split_state=split_state,
                    **({"content_category": "nsfw"} if content_category == "nsfw" else {}),
                    **({"dashboard_slot_sink": dashboard_slot_sink} if dashboard_slot_sink is not None else {}),
                )
            )
            async def background_upload():
                from bot.utils.transfer_watchdog import transfer_limit

                if transfer_limit(2) >= 2:
                    return await deliver("turbo", _upload_turbo, filepath, title, eff_cancel_id)
                while not tg_task.done() and transfer_limit(2) < 2:
                    await asyncio.wait({tg_task}, timeout=1)
                if tg_task.done() and (tg_task.cancelled() or tg_task.result().state == "CANCELLED"):
                    return UploadResult(destination="turbo",success=False,state="CANCELLED",retryable=False)
                return await deliver("turbo", _upload_turbo, filepath, title, eff_cancel_id)
            turbo_task = asyncio.create_task(background_upload())
            try:
                done, pending = await asyncio.wait(
                    {tg_task, turbo_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if tg_task in done:
                    stage.telegram = tg_task.result()
                    if stage.telegram.state == "CANCELLED" and not turbo_task.done():
                        LOGS.info("[coordinator] Telegram upload cancelled; cancelling concurrent TurboViPlay upload.")
                        stage.turbo = await _cancel_peer(turbo_task, "turbo")
                        await _notify_done("turbo", stage.turbo)
                    else:
                        if on_target_done is not None and stage.telegram.success:
                            await _notify_done("telegram", stage.telegram)
                        stage.turbo = await turbo_task
                        if on_target_done is not None and stage.turbo and stage.turbo.success:
                            await _notify_done("turbo", stage.turbo)
                else:
                    stage.turbo = turbo_task.result()
                    if on_target_done is not None and stage.turbo and stage.turbo.success:
                        await _notify_done("turbo", stage.turbo)
                    if stage.turbo.state == "CANCELLED" and not tg_task.done():
                        LOGS.info("[coordinator] TurboViPlay upload cancelled; cancelling concurrent Telegram upload.")
                        stage.telegram = await _cancel_peer(tg_task, "telegram")
                    else:
                        stage.telegram = await tg_task
                    await _notify_done("telegram", stage.telegram)
            except BaseException:
                for t in (tg_task, turbo_task):
                    if not t.done():
                        t.cancel()
                completion = asyncio.gather(tg_task, turbo_task, return_exceptions=True)
                while not completion.done():
                    try:
                        await asyncio.shield(completion)
                    except asyncio.CancelledError:
                        continue
                raise
    elif want_tg:
        stage.telegram = await deliver("telegram", _upload_telegram,
            filepath,
            chat_id,
            reply_msg,
            thumb,
            caption,
            message,
            sender_id,
            eff_cancel_id,
            has_spoiler=has_spoiler,
            caption_template=caption_template,
            caption_context=caption_context,
            caption_parse_mode=caption_parse_mode,
            video_cover_override=video_cover_override,
            **({"video_settings": video_settings} if video_settings else {}),
            split_state=split_state,
            **({"content_category": "nsfw"} if content_category == "nsfw" else {}),
            **({"dashboard_slot_sink": dashboard_slot_sink} if dashboard_slot_sink is not None else {}),
        )
        await _notify_done("telegram", stage.telegram)
    elif want_turbo:
        from bot.utils.bot_utils import enc_canceller, u_cancelled

        flag_cancelled = bool(eff_cancel_id and (enc_canceller().get(eff_cancel_id) or eff_cancel_id in u_cancelled()))
        if flag_cancelled:
            LOGS.info("[coordinator] Skipping TurboViPlay upload because upload was cancelled.")
            stage.turbo = UploadResult(
                destination="turbo",
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
        else:
            stage.turbo = await deliver("turbo", _upload_turbo, filepath, title, eff_cancel_id)
            await _notify_done("turbo", stage.turbo)

    if (
        any(result and result.receipt_unconfirmed for result in (stage.telegram, stage.turbo))
        and delivery_receipts is not None and delivery_receipts.has_records()
    ):
        raise DeliverySettlementError("Upload receipt unavailable; awaiting reconciliation")
    LOGS.info(f"[coordinator] Finished direct uploads | status={stage.overall_status}")
    if (
        video_settings and video_settings.get("video_cover_companion_hd_photo")
        and video_settings.get("video_cover_mode") == "grid_4x4"
        and video_cover_override and stage.telegram and stage.telegram.success
        and "telegram" not in skip_set
    ):
        from bot.utils.telegram_video import send_grid_companion

        await send_grid_companion(pyro, chat_id, video_cover_override, bool(has_spoiler), stage.telegram.message)
    return stage


async def _upload_telegram(
    filepath: str,
    chat_id: int,
    reply_msg: Any,
    thumb: str,
    caption: str,
    message: Any,
    sender_id: int,
    _id: str,
    has_spoiler: bool | None = None,
    caption_template: str | None = None,
    caption_context: Mapping[str, Any] | None = None,
    caption_parse_mode: Any | None = None,
    video_cover_override: str | None = None,
    video_settings: dict | None = None,
    split_state: dict[str, Any] | None = None,
    content_category: str | None = None,
    dashboard_slot_sink: Callable[[Any], None] | None = None,
    delivery_receipts=None,
) -> UploadResult:
    """Upload via existing Telegram Uploader, auto-splitting losslessly when > 1.95 GiB."""
    async def publish_dashboard_slot(uploader, path, known_size=None):
        if dashboard_slot_sink is not None:
            try:
                from bot.web.progress import TransferSlot, display_basename

                slot = getattr(uploader, "dashboard_progress", None)
                if isinstance(slot, TransferSlot):
                    slot.display_name = display_basename(path)
                    # For a split output the actual part, not the aggregate
                    # encoded file, owns this slot and its byte count.
                    size = known_size
                    if size is None:
                        try:
                            size = await file_io(os.path.getsize, path)
                        except OSError:
                            size = None
                    slot.expected_bytes = size if type(size) is int and size > 0 else None
                dashboard_slot_sink(slot)
            except Exception:
                LOGS.debug("[coordinator] Dashboard upload binding failed", exc_info=True)

    split_dir = None
    release_split = None
    cleanup_split = True
    state: dict[str, Any] | None = None
    managed_key: tuple[str, str, str] | None = None
    is_split_upload = False
    try:
        from bot.utils.os_utils import safe_join_under
        from bot.utils.sample_utils import (
            TG_BOT_SPLIT_THRESHOLD_BYTES,
            split_file_for_telegram_limit,
        )
        from bot.utils.ui_utils import _is_html_parse_mode

        _up_base_kw: dict[str, Any] = {}
        if video_settings:
            _up_base_kw["video_settings"] = video_settings
        if has_spoiler is not None:
            _up_base_kw["has_spoiler"] = has_spoiler
        if caption_parse_mode is not None:
            _up_base_kw["parse_mode"] = caption_parse_mode
        if video_cover_override is not None:
            _up_base_kw["video_cover_override"] = video_cover_override

        auto_split = bool(getattr(_bot, "auto_split_2gb", getattr(conf, "AUTO_SPLIT_2GB", True)))
        fsize = await file_io(os.path.getsize, filepath) if (filepath and await file_io(os.path.isfile, filepath)) else 0
        if auto_split and fsize > TG_BOT_SPLIT_THRESHOLD_BYTES:
            is_split_upload = True
            try:
                _st = await file_io(os.stat, filepath)
                file_fp: tuple[int, int | None] = (_st.st_size, _st.st_mtime_ns)
            except OSError:
                file_fp = (fsize, None)

            if split_state is not None:
                state = split_state
            elif _id:
                managed_key = _split_state_key(_id, filepath, chat_id, file_fp=file_fp)
                state = _SPLIT_UPLOAD_STATES.setdefault(managed_key, {})
                state["owner_id"] = str(_id)
                if delivery_receipts is not None and delivery_receipts.qid is not None:
                    state["queue_id"] = str(delivery_receipts.qid)

            existing_dir = state.get("split_dir") if state is not None else None
            existing_parts = state.get("parts") if state is not None else None
            completed_parts: dict[int, int] = (
                state.setdefault("completed_parts", {}) if state is not None else {}
            )
            if state is not None and state.get("fingerprint") != file_fp:
                if existing_dir and await file_io(os.path.isdir, existing_dir):
                    from bot.utils.os_utils import async_rmtree

                    await async_rmtree(existing_dir)
                existing_dir = None
                existing_parts = None
                completed_parts.clear()
                state.pop("split_dir", None)
                state.pop("parts", None)

            remaining_parts_exist = await file_io(
                _remaining_split_parts_exist, existing_parts, completed_parts
            )
            if remaining_parts_exist and state is not None:
                split_dir = existing_dir
                parts = list(existing_parts)
                LOGS.info(
                    f"[coordinator] Reusing existing split parts for {os.path.basename(filepath)} "
                    f"(completed={sorted(completed_parts.keys())}/{len(parts)})"
                )
            else:
                if existing_dir and await file_io(os.path.isdir, existing_dir):
                    from bot.utils.os_utils import async_rmtree

                    await async_rmtree(existing_dir)
                completed_parts.clear()
                LOGS.info(
                    f"[coordinator] Output {os.path.basename(filepath)} ({fsize} bytes) exceeds 1.95 GiB TG bot limit; "
                    f"splitting losslessly into keyframe-aligned parts…"
                )
                split_dir = await file_io(safe_join_under, "temp", f"tgsplit_{uuid.uuid4().hex[:10]}")
                from bot.utils.queue_utils import protect_temp_path
                release_split = protect_temp_path(split_dir)
                parts = await split_file_for_telegram_limit(filepath, split_dir)
                if state is not None:
                    state["split_dir"] = split_dir
                    state["parts"] = list(parts)
                    state["completed_parts"] = completed_parts
                    state["fingerprint"] = file_fp

            uploaded_msgs: list[Any] = []
            prev_up = None
            total_parts = len(parts)
            checkpoint = delivery_receipts.split_checkpoint(chat_id) if delivery_receipts is not None else None
            if checkpoint:
                if checkpoint["fingerprint"] != list(file_fp) or checkpoint["count"] != total_parts:
                    return UploadResult(
                        destination="telegram", success=False, state="FAILED", receipt_unconfirmed=True,
                        error="Previously delivered parts belong to a different output",
                    )
                from bot.workers.uploaders.receipts import normalize_split_parts

                completed_parts.update(normalize_split_parts(checkpoint["parts"]))
            has_part_tag = bool(
                caption_template and re.search(r"\{\??part_tag\}", caption_template, re.IGNORECASE)
            )
            html_override = _is_html_parse_mode(caption_parse_mode)
            for idx, part_path in enumerate(parts, start=1):
                if idx in completed_parts:
                    prev_up = None
                    mid = completed_parts[idx]
                    try:
                        recovered = await pyro.get_messages(chat_id, mid)
                    except Exception:
                        LOGS.debug("[coordinator] Could not resolve earlier split part reply")
                    else:
                        if getattr(recovered, "id", None) == mid and not getattr(recovered, "empty", False):
                            prev_up = recovered
                            uploaded_msgs.append(recovered)
                    LOGS.info(
                        f"[coordinator] Skipping already-uploaded split part {idx}/{total_parts} (resume)"
                    )
                    continue
                part_tag_lbl = f"[Part {idx}/{total_parts}]"
                part_cap = caption or ""
                if has_part_tag and caption_context:
                    from bot.utils.caption_template import render_caption_template

                    part_ctx = dict(caption_context)
                    part_ctx["part_tag"] = part_tag_lbl
                    part_cap = render_caption_template(
                        caption_template,
                        part_ctx,
                        html_mode=html_override,
                    )
                part_cap = nsfw_delivery_caption(
                    part_cap, content_category, parse_mode=caption_parse_mode
                ) or ""
                if part_tag_lbl not in part_cap:
                    # Rendering a long template can clamp away its part number.
                    part_suffix = f"\n{part_tag_lbl}"
                    max_base = max(0, 1024 - (len(part_suffix.encode("utf-16-le")) // 2))
                    base_cap = clamp_telegram_caption(part_cap, max_base, parse_mode=caption_parse_mode) or ""
                    part_cap = f"{base_cap}{part_suffix}".strip()
                upload = TelegramUploader(sender_id, _id)
                upload.content_category = content_category
                await publish_dashboard_slot(upload, part_path)
                upload.part_label = f"Part {idx}/{total_parts}"
                part_reply_target = (
                    prev_up
                    if (prev_up is not None and (hasattr(prev_up, "reply_video") or hasattr(prev_up, "reply_document")))
                    else message
                )
                up = await upload.start(chat_id, part_path, reply_msg, thumb, part_cap, part_reply_target, **_up_base_kw)
                if upload.is_cancelled:
                    cleanup_split = True
                    return UploadResult(
                        destination="telegram",
                        success=False,
                        state="CANCELLED",
                        messages=uploaded_msgs,
                        message_ids=tuple(completed_parts.values()),
                        error="Upload was cancelled",
                        retryable=False,
                        receipt_unconfirmed=getattr(upload, "receipt_unconfirmed", False),
                    )
                if not up:
                    _retryable = bool(getattr(upload, "upload_retryable", True))
                    cleanup_split = not _retryable
                    _err = getattr(upload, "upload_error", None) or f"Telegram upload failed on part {idx}/{total_parts}"
                    LOGS.error(f"[coordinator] TELEGRAM SPLIT UPLOAD FAILED | {_err}")
                    return UploadResult(
                        destination="telegram",
                        success=False,
                        state="FAILED",
                        message=uploaded_msgs[0] if uploaded_msgs else None,
                        messages=uploaded_msgs,
                        message_ids=tuple(completed_parts.values()),
                        error=_err,
                        retryable=_retryable,
                        receipt_unconfirmed=getattr(upload, "receipt_unconfirmed", False),
                    )
                mid = getattr(up, "id", None)
                if type(mid) is int:
                    completed_parts[idx] = mid
                    if delivery_receipts is not None:
                        await delivery_receipts.record_split(chat_id, file_fp, total_parts, completed_parts)
                elif delivery_receipts is not None:
                    return UploadResult(destination="telegram", success=False, state="FAILED", receipt_unconfirmed=True)
                uploaded_msgs.append(up)
                prev_up = up
            cleanup_split = True
            return UploadResult(
                destination="telegram",
                success=True,
                state="SUCCESS",
                message=uploaded_msgs[0] if uploaded_msgs else None,
                messages=uploaded_msgs,
                part_count=total_parts,
                message_ids=tuple(mid for _, mid in sorted(completed_parts.items())),
            )

        upload = TelegramUploader(sender_id, _id)
        upload.content_category = content_category
        await publish_dashboard_slot(upload, filepath, fsize)
        caption = nsfw_delivery_caption(caption, content_category, parse_mode=caption_parse_mode)
        up = await upload.start(chat_id, filepath, reply_msg, thumb, caption, message, **_up_base_kw)
        if upload.is_cancelled:
            return UploadResult(
                destination="telegram",
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
                receipt_unconfirmed=getattr(upload, "receipt_unconfirmed", False),
            )
        if not up:
            _err = getattr(upload, "upload_error", None) or "Telegram upload failed or returned empty response"
            LOGS.error(f"[coordinator] TELEGRAM UPLOAD FAILED | {_err}")
            return UploadResult(
                destination="telegram",
                success=False,
                state="FAILED",
                error=_err,
                retryable=bool(getattr(upload, "upload_retryable", True)),
                receipt_unconfirmed=getattr(upload, "receipt_unconfirmed", False),
            )
        return UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=up,
            messages=[up],
            part_count=1,
        )
    except DeliverySettlementError:
        raise
    except Exception as exc:
        _retryable = not isinstance(exc, pyro_errors.BadRequest)
        if is_split_upload and _retryable and state is not None and state.get("parts"):
            cleanup_split = False
        _err_str = str(exc) or type(exc).__name__
        LOGS.error(f"[coordinator] TELEGRAM UPLOAD FAILED | {_err_str}")
        return UploadResult(
            destination="telegram",
            success=False,
            state="FAILED",
            error=_err_str,
            retryable=_retryable,
        )
    finally:
        if release_split:
            release_split()
        if cleanup_split:
            if state is not None:
                state.pop("split_dir", None)
                state.pop("parts", None)
                state.pop("completed_parts", None)
                state.pop("fingerprint", None)
            if managed_key is not None:
                _SPLIT_UPLOAD_STATES.pop(managed_key, None)
            if split_dir and await file_io(os.path.isdir, split_dir):
                from bot.utils.os_utils import async_rmtree

                await async_rmtree(split_dir)


async def _upload_turbo(
    filepath: str,
    title: str | None,
    _id: str,
) -> UploadResult:
    """Perform direct multipart Web Upload to TurboViPlay."""
    try:
        from bot.utils.bot_utils import enc_canceller, u_cancelled

        def _cancel_check() -> bool:
            return bool((_id and enc_canceller().get(_id)) or (_id and _id in u_cancelled()))

        res: TurboUploadResult = await upload_to_turbo_direct(
            filepath=filepath,
            title=title,
            cancel_check=_cancel_check,
        )
        return UploadResult(
            destination="turbo",
            success=res.success,
            state=res.state,
            video_id=res.video_id,
            slug=res.slug,
            turbo_title=res.title,
            error=res.error,
            retryable=res.retryable,
            receipt_unconfirmed=res.receipt_unconfirmed,
        )
    except Exception as exc:
        error_type = type(exc).__name__
        LOGS.error("[coordinator] TurboViPlay upload exception (%s)", error_type)
        return UploadResult(
            destination="turbo",
            success=False,
            state="FAILED",
            error=f"TurboViPlay upload failed ({error_type})",
            retryable=True,
        )


def make_delivery_receipt(recipe_fp, result, chat_id, *, saved_bytes, encode_sec, caption="", parse_mode=None):
    from bot import bot_id

    if not recipe_fp or result is None or not result.success or result.part_count != 1:
        return None
    message = result.message
    media = getattr(message, "video", None) or getattr(message, "document", None)
    file_id = getattr(media, "file_id", None)
    msg_id = getattr(message, "id", None)
    if not isinstance(file_id, str) or not file_id or not isinstance(msg_id, int):
        return None
    if getattr(message, "has_protected_content", False):
        return None
    safe_caption = caption[:256] if isinstance(caption, str) else ""
    return {
        "recipe_fp": recipe_fp, "tg_chat_id": chat_id, "tg_msg_id": msg_id,
        "tg_file_id": file_id, "bot_id": bot_id, "is_split": False,
        "saved_bytes": saved_bytes, "encode_sec": encode_sec, "caption": safe_caption,
        "parse_mode": parse_mode if isinstance(parse_mode, str) else None,
    }


async def deliver_cached_variant(
    message, chat_id, receipt, *, sender_id, spoiler, current_caption=None, raise_on_error: bool = False,
):
    from bot import bot_id, pyro
    from bot.utils.msg_utils import extract_chat_id, user_is_allowed
    from bot.utils.tg_gate import normalize_parse_mode, tg_gate

    if (
        receipt.get("is_split") is not False or receipt.get("tg_chat_id") != chat_id
        or str(receipt.get("bot_id")) != str(bot_id)
        or extract_chat_id(message) != chat_id or not user_is_allowed(sender_id)
        or not receipt.get("tg_file_id") or getattr(message, "message_thread_id", None)
        or getattr(message, "has_protected_content", False)
    ):
        return None
    try:
        parse_mode = receipt.get("parse_mode")
        kwargs = {"parse_mode": normalize_parse_mode(parse_mode, is_pyrogram=True)} if parse_mode else {}
        return await tg_gate.execute(
            pyro.send_cached_media, chat_id, receipt["tg_file_id"],
            caption=receipt.get("caption", "") if current_caption is None else current_caption,
            has_spoiler=spoiler, reply_to_message_id=message.id,
            max_retries=1, max_wait=5, raise_on_flood=False, **kwargs,
        )
    except Exception:  # noqa: BLE001 - Cached delivery is an optional fast path unless caller reconciles.
        if raise_on_error:
            raise
        return None
