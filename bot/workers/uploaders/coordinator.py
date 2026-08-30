"""
UploadCoordinator — routes validated output to one or more upload destinations.

Supports three modes:
  TELEGRAM  — Telegram only (default, preserves existing behavior)
  TURBO     — TurboViPlay only
  BOTH      — Telegram + TurboViPlay sequentially

Failure isolation: a failure in one destination does not abort the other.
The output file is only cleaned up after ALL enabled destinations finish.
"""

import os
from dataclasses import dataclass, field
from typing import Any, Optional

from bot import LOGS
from bot.config import conf
from bot.utils.log_utils import logger

# Import the existing Telegram uploader (unchanged)
from bot.workers.uploaders.upload import Uploader as TelegramUploader


@dataclass
class UploadResult:
    destination: str
    success: bool
    # Telegram
    message: Any = None
    # Turbo
    video_id: Optional[str] = None
    slug: Optional[str] = None
    turbo_title: Optional[str] = None
    # Error info
    error: Optional[str] = None
    retryable: bool = False


@dataclass
class UploadStageResult:
    telegram: Optional[UploadResult] = None
    turbo: Optional[UploadResult] = None

    @property
    def overall_success(self) -> bool:
        """At least one destination succeeded."""
        t = self.telegram
        r = self.turbo
        return (t.success if t else False) or (r.success if r else False)

    @property
    def summary(self) -> str:
        lines = ["Upload:"]
        if self.telegram:
            icon = "✅" if self.telegram.success else "❌"
            lines.append(f"  Telegram: {icon}")
            if not self.telegram.success and self.telegram.error:
                lines.append(f"    Reason: {self.telegram.error}")
        if self.turbo:
            icon = "✅" if self.turbo.success else "❌"
            lines.append(f"  TurboViPlay: {icon}")
            if self.turbo.success:
                if self.turbo.video_id:
                    lines.append(f"    video_id: {self.turbo.video_id}")
                if self.turbo.slug:
                    lines.append(f"    slug: {self.turbo.slug}")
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
    # Turbo params
    title: Optional[str] = None,
) -> UploadStageResult:
    """
    Upload the validated final output to all configured destinations.

    This function does NOT delete the output file.
    The caller is responsible for cleanup after examining the result.

    Args:
        filepath: path to the validated final output file
        chat_id: Telegram chat ID for upload
        reply_msg: Telegram message to reply to / edit
        thumb: thumbnail path
        caption: caption text
        message: original Telegram message object
        sender_id: user ID of the requester
        _id: job identifier
        title: optional title for Turbo (defaults to filename)

    Returns:
        UploadStageResult with per-destination results
    """
    mode = conf.UPLOAD_MODE  # "telegram" | "turbo" | "both"
    stage = UploadStageResult()

    if mode == "telegram":
        stage.telegram = await _upload_telegram(
            filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id
        )
    elif mode == "turbo":
        stage.turbo = await _upload_turbo(filepath, title, _id)
    elif mode == "both":
        # Sequential: Telegram first, then Turbo
        stage.telegram = await _upload_telegram(
            filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id
        )
        stage.turbo = await _upload_turbo(filepath, title, _id)
    else:
        # Fallback to telegram
        stage.telegram = await _upload_telegram(
            filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id
        )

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
    """Upload via the existing Telegram Uploader. No changes to its behavior."""
    try:
        upload = TelegramUploader(sender_id, _id)
        up = await upload.start(chat_id, filepath, reply_msg, thumb, caption, message)
        if upload.is_cancelled:
            return UploadResult(
                destination="telegram",
                success=False,
                error="Upload was cancelled",
                retryable=False,
            )
        return UploadResult(
            destination="telegram",
            success=True,
            message=up,
        )
    except Exception as exc:
        _err_str = str(exc)
        LOGS.error(f"[upload] TELEGRAM FAILED | {_err_str}")
        return UploadResult(
            destination="telegram",
            success=False,
            error=_err_str,
            retryable=True,
        )


async def _upload_turbo(
    filepath: str,
    title: Optional[str],
    _id: str,
) -> UploadResult:
    """Upload via TurboViPlay streaming upload."""
    try:
        from bot.workers.uploaders.turbo import upload_to_turbo
        result = await upload_to_turbo(filepath, title=title)
        if result.success:
            LOGS.info(
                f"[upload] UPLOAD/TURBO SUCCESS | "
                f"video_id={result.video_id} | slug={result.slug} | "
                f"title={result.title}"
            )
        else:
            LOGS.error(
                f"[upload] UPLOAD/TURBO FAILED | "
                f"type=TURBO_UPLOAD_ERROR | retryable={result.retryable} | "
                f"detail={result.error}"
            )
        return UploadResult(
            destination="turbo",
            success=result.success,
            video_id=result.video_id,
            slug=result.slug,
            turbo_title=result.title,
            error=result.error,
            retryable=result.retryable,
        )
    except Exception as exc:
        _err_str = str(exc)
        LOGS.error(f"[upload] TURBO EXCEPTION | {_err_str}")
        return UploadResult(
            destination="turbo",
            success=False,
            error=_err_str,
            retryable=True,
        )

