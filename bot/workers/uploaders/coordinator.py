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

import asyncio
import os
from dataclasses import dataclass
from typing import Any, Optional

from bot import LOGS
from bot.config import conf
from bot.workers.uploaders.turbo import (
    TurboUploadResult,
    upload_to_turbo_direct,
)
from bot.workers.uploaders.upload import Uploader as TelegramUploader


@dataclass
class UploadResult:
    destination: str
    success: bool
    state: str = "PENDING"  # "SUCCESS", "FAILED", "CANCELLED"
    # Telegram
    message: Any = None
    # Turbo
    video_id: Optional[str] = None
    slug: Optional[str] = None
    turbo_title: Optional[str] = None
    # Errors & Diagnostics
    error: Optional[str] = None
    retryable: bool = False


@dataclass
class UploadStageResult:
    telegram: Optional[UploadResult] = None
    turbo: Optional[UploadResult] = None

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
    title: Optional[str] = None,
) -> UploadStageResult:
    """
    Upload the validated final local output to all configured destinations directly.

    Args:
        filepath: path to the validated final output file
        chat_id: Telegram chat ID for upload
        reply_msg: Telegram message to reply to / edit
        thumb: thumbnail path
        caption: caption text
        message: original Telegram message object
        sender_id: user ID of the requester
        _id: job identifier
        title: optional title for remote platforms (defaults to filename)

    Returns:
        UploadStageResult with per-destination results.
    """
    targets = conf.UPLOAD_TARGETS
    stage = UploadStageResult()

    if not title:
        title = os.path.basename(filepath)

    LOGS.info(
        f"[coordinator] Starting direct uploads to targets={targets} | "
        f"file={os.path.basename(filepath)}"
    )

    want_tg = "telegram" in targets
    want_turbo = "turbo" in targets

    if want_tg and want_turbo:
        from bot.utils.bot_utils import enc_canceller, u_cancelled

        if _id and (enc_canceller().get(_id) or _id in u_cancelled()):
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
                _upload_telegram(
                    filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id
                )
            )
            turbo_task = asyncio.create_task(_upload_turbo(filepath, title, _id))
            done, pending = await asyncio.wait(
                {tg_task, turbo_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if tg_task in done:
                stage.telegram = tg_task.result()
                if stage.telegram.state == "CANCELLED" and not turbo_task.done():
                    LOGS.info("[coordinator] Telegram upload cancelled; cancelling concurrent TurboViPlay upload.")
                    turbo_task.cancel()
                    try:
                        stage.turbo = await turbo_task
                    except asyncio.CancelledError:
                        stage.turbo = UploadResult(
                            destination="turbo",
                            success=False,
                            state="CANCELLED",
                            error="Upload was cancelled",
                            retryable=False,
                        )
                else:
                    stage.turbo = await turbo_task
            else:
                stage.turbo = turbo_task.result()
                stage.telegram = await tg_task
    elif want_tg:
        stage.telegram = await _upload_telegram(
            filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id
        )
    elif want_turbo:
        from bot.utils.bot_utils import enc_canceller, u_cancelled

        flag_cancelled = bool(_id and (enc_canceller().get(_id) or _id in u_cancelled()))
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
            stage.turbo = await _upload_turbo(filepath, title, _id)

    LOGS.info(f"[coordinator] Finished direct uploads | status={stage.overall_status}")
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
) -> UploadResult:
    """Upload via existing Telegram Uploader."""
    try:
        upload = TelegramUploader(sender_id, _id)
        up = await upload.start(chat_id, filepath, reply_msg, thumb, caption, message)
        if upload.is_cancelled:
            return UploadResult(
                destination="telegram",
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
        if not up:
            _err = getattr(upload, "upload_error", None) or "Telegram upload failed or returned empty response"
            LOGS.error(f"[coordinator] TELEGRAM UPLOAD FAILED | {_err}")
            return UploadResult(
                destination="telegram",
                success=False,
                state="FAILED",
                error=_err,
                retryable=True,
            )
        return UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=up,
        )
    except Exception as exc:
        _err_str = str(exc) or type(exc).__name__
        LOGS.error(f"[coordinator] TELEGRAM UPLOAD FAILED | {_err_str}")
        return UploadResult(
            destination="telegram",
            success=False,
            state="FAILED",
            error=_err_str,
            retryable=True,
        )


async def _upload_turbo(
    filepath: str,
    title: Optional[str],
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
        )
    except Exception as exc:
        _err_str = str(exc) or type(exc).__name__
        LOGS.error(f"[coordinator] TURBO DIRECT UPLOAD EXCEPTION | {_err_str}")
        return UploadResult(
            destination="turbo",
            success=False,
            state="FAILED",
            error=_err_str,
            retryable=True,
        )
