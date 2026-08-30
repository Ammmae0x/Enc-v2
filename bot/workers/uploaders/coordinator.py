"""
UploadCoordinator — orchestrates multi-destination delivery of validated media.

Supports destinations in any combination:
  - telegram: Direct streaming upload via Pyrogram
  - turbo: Remote URL upload to TurboViPlay
  - dood: Remote URL upload to DoodStream (with background status monitoring)

Guarantees:
  1. Single encoding/muxing work is reused across all destinations.
  2. Failure isolation: failure in one destination does not abort or invalidate another.
  3. Safe remote upload lifecycle: local file is kept alive while remote services download it.
  4. Bounded RAM usage: temporary public media gateway streams data directly from disk.
  5. Deterministic file cleanup when all destinations and retention windows finish.
"""

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any, List, Optional, Set

from bot import LOGS
from bot.config import conf
from bot.media_gateway import token_store, MediaToken
from bot.utils.os_utils import s_remove
from bot.workers.uploaders.dood import (
    DoodUploadResult,
    monitor_dood_upload,
    upload_to_dood_remote,
)
from bot.workers.uploaders.turbo import (
    TurboUploadResult,
    upload_to_turbo_remote,
)
from bot.workers.uploaders.upload import Uploader as TelegramUploader


@dataclass
class UploadResult:
    destination: str
    success: bool
    state: str = "PENDING"  # "SUCCESS", "REMOTE_ACCEPTED", "DOWNLOADING", "FAILED", "TIMEOUT", "CANCELLED"
    # Telegram
    message: Any = None
    # Turbo
    video_id: Optional[str] = None
    slug: Optional[str] = None
    turbo_title: Optional[str] = None
    total_slots: Optional[str] = None
    used_slots: Optional[str] = None
    # Dood
    filecode: Optional[str] = None
    download_url: Optional[str] = None
    # Errors & Diagnostics
    error: Optional[str] = None
    retryable: bool = False


@dataclass
class UploadStageResult:
    telegram: Optional[UploadResult] = None
    turbo: Optional[UploadResult] = None
    dood: Optional[UploadResult] = None
    has_remote_consumers: bool = False
    media_token: Optional[MediaToken] = None

    @property
    def overall_success(self) -> bool:
        """True if at least one enabled destination succeeded or was accepted."""
        results = [r for r in (self.telegram, self.turbo, self.dood) if r is not None]
        return any(r.success for r in results)

    @property
    def overall_status(self) -> str:
        results = [r for r in (self.telegram, self.turbo, self.dood) if r is not None]
        if not results:
            return "FAILED"

        all_success = all(r.state == "SUCCESS" for r in results)
        if all_success:
            return "SUCCESS"

        all_failed = all(r.state in ("FAILED", "TIMEOUT", "CANCELLED") for r in results)
        if all_failed:
            return "FAILED"

        has_accepted = any(r.state in ("REMOTE_ACCEPTED", "DOWNLOADING") for r in results)
        if has_accepted:
            return "PENDING_REMOTE"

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
                if self.turbo.used_slots and self.turbo.total_slots:
                    lines.append(f"    Slots: {self.turbo.used_slots}/{self.turbo.total_slots}")
            elif self.turbo.error:
                lines.append(f"    Reason: {self.turbo.error}")

        if self.dood:
            icon = "✅" if self.dood.success else "❌"
            lines.append(f"  DoodStream: {icon} ({self.dood.state})")
            if self.dood.filecode:
                lines.append(f"    filecode: {self.dood.filecode}")
            if not self.dood.success and self.dood.error:
                lines.append(f"    Reason: {self.dood.error}")

        return "\n".join(lines)


async def _manage_remote_lifecycle(
    filepath: str,
    media_token: MediaToken,
    dood_filecode: Optional[str],
    has_turbo: bool,
    has_dood: bool,
) -> None:
    """
    Background lifecycle coordinator for asynchronous remote upload destinations.
    Holds the file reference and media token until all remote consumers finish or expire.
    """
    token_str = media_token.token
    token_hash = media_token.token_hash
    LOGS.info(
        f"[coordinator] Remote lifecycle tracker started for token_id={token_hash} | "
        f"file={os.path.basename(filepath)} | has_turbo={has_turbo} | has_dood={has_dood}"
    )

    tasks = []

    # 1. DoodStream monitoring task
    if has_dood and dood_filecode:
        async def _dood_monitor():
            try:
                res = await monitor_dood_upload(
                    filecode=dood_filecode,
                    poll_interval=conf.DOOD_POLL_INTERVAL_SECONDS,
                    timeout_seconds=conf.DOOD_POLL_TIMEOUT_SECONDS,
                )
                LOGS.info(f"[coordinator] DoodStream finished with state: {res.state}")
            except asyncio.CancelledError:
                LOGS.info(f"[coordinator] DoodStream monitor cancelled for token_id={token_hash}")
            except Exception as exc:
                LOGS.error(f"[coordinator] DoodStream monitor error: {exc}")
            finally:
                await token_store.release_consumer(token_str, "dood")

        tasks.append(asyncio.create_task(_dood_monitor()))

    # 2. TurboViPlay conservative retention task
    if has_turbo:
        async def _turbo_retention():
            retention_s = conf.TURBO_RETENTION_SECONDS or 1800
            LOGS.info(
                f"[coordinator] TurboViPlay retention active: retaining file for {retention_s}s "
                f"(token_id={token_hash})"
            )
            try:
                await asyncio.sleep(retention_s)
                LOGS.info(f"[coordinator] TurboViPlay retention elapsed for token_id={token_hash}")
            except asyncio.CancelledError:
                LOGS.info(f"[coordinator] TurboViPlay retention cancelled for token_id={token_hash}")
            finally:
                await token_store.release_consumer(token_str, "turbo")

        tasks.append(asyncio.create_task(_turbo_retention()))

    if tasks:
        # Wait for all remote consumer tasks to complete
        await asyncio.gather(*tasks, return_exceptions=True)

    # All registered remote consumers have finished or timed out
    await token_store.revoke_token(token_str)

    # Check if file is still referenced by any other active reader/job
    still_in_use = await token_store.is_file_in_use(filepath)
    if not still_in_use:
        LOGS.info(f"[coordinator] Safe cleanup: removing local media file {filepath}")
        s_remove(filepath)
    else:
        LOGS.info(f"[coordinator] Deferred cleanup: file {filepath} is still referenced by another task")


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
    Upload the validated final output to all configured destinations.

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
        UploadStageResult with per-destination results and lifecycle flags.
    """
    targets = conf.UPLOAD_TARGETS
    stage = UploadStageResult()

    if not title:
        title = os.path.basename(filepath)

    remote_targets = [t for t in targets if t in ("turbo", "dood")]
    media_token: Optional[MediaToken] = None
    media_url: Optional[str] = None

    # Step 1: Create signed media gateway URL if any remote targets are selected
    if remote_targets:
        if not conf.PUBLIC_BASE_URL:
            err_msg = "PUBLIC_BASE_URL is not configured; cannot serve media to remote hosts"
            LOGS.error(f"[coordinator] {err_msg}")
            if "turbo" in targets:
                stage.turbo = UploadResult(destination="turbo", success=False, state="FAILED", error=err_msg)
            if "dood" in targets:
                stage.dood = UploadResult(destination="dood", success=False, state="FAILED", error=err_msg)
        else:
            try:
                media_token = await token_store.create_token(
                    job_id=_id,
                    filepath=filepath,
                    consumers=set(remote_targets),
                    ttl_seconds=conf.MEDIA_TOKEN_TTL_SECONDS,
                    filename=os.path.basename(filepath),
                )
                media_url = f"{conf.PUBLIC_BASE_URL.rstrip('/')}/media/{media_token.token}/{os.path.basename(filepath)}"
                stage.media_token = media_token
            except Exception as exc:
                err_msg = f"Failed to generate media gateway token: {exc}"
                LOGS.error(f"[coordinator] {err_msg}")
                if "turbo" in targets:
                    stage.turbo = UploadResult(destination="turbo", success=False, state="FAILED", error=err_msg)
                if "dood" in targets:
                    stage.dood = UploadResult(destination="dood", success=False, state="FAILED", error=err_msg)

    # Step 2: Upload to Telegram directly if enabled
    if "telegram" in targets:
        stage.telegram = await _upload_telegram(
            filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id
        )

    # Step 3: Dispatch Turbo remote upload if enabled and media URL is ready
    if "turbo" in targets and media_url and stage.turbo is None:
        stage.turbo = await _upload_turbo(media_url, title, _id)

    # Step 4: Dispatch DoodStream remote upload if enabled and media URL is ready
    if "dood" in targets and media_url and stage.dood is None:
        stage.dood = await _upload_dood(media_url, title, _id)

    # Step 5: Check if any remote uploads were accepted
    turbo_accepted = stage.turbo is not None and stage.turbo.success and stage.turbo.state == "REMOTE_ACCEPTED"
    dood_accepted = stage.dood is not None and stage.dood.success and stage.dood.state == "REMOTE_ACCEPTED"

    if (turbo_accepted or dood_accepted) and media_token is not None:
        stage.has_remote_consumers = True
        dood_fcode = stage.dood.filecode if (stage.dood and stage.dood.filecode) else None
        # Spawn background lifecycle manager to keep file safe and monitor
        asyncio.create_task(
            _manage_remote_lifecycle(
                filepath=filepath,
                media_token=media_token,
                dood_filecode=dood_fcode,
                has_turbo=turbo_accepted,
                has_dood=dood_accepted,
            )
        )
    elif media_token is not None:
        # No remote consumers were actually accepted; revoke the token immediately
        await token_store.revoke_token(media_token.token)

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
        return UploadResult(
            destination="telegram",
            success=True,
            state="SUCCESS",
            message=up,
        )
    except Exception as exc:
        _err_str = str(exc)
        LOGS.error(f"[coordinator] TELEGRAM UPLOAD FAILED | {_err_str}")
        return UploadResult(
            destination="telegram",
            success=False,
            state="FAILED",
            error=_err_str,
            retryable=True,
        )


async def _upload_turbo(
    media_url: str,
    title: Optional[str],
    _id: str,
) -> UploadResult:
    """Submit remote upload request to TurboViPlay."""
    try:
        res: TurboUploadResult = await upload_to_turbo_remote(media_url=media_url, title=title)
        return UploadResult(
            destination="turbo",
            success=res.success,
            state=res.state,
            turbo_title=res.title,
            total_slots=res.total_slots,
            used_slots=res.used_slots,
            error=res.error,
            retryable=res.retryable,
        )
    except Exception as exc:
        _err_str = str(exc)
        LOGS.error(f"[coordinator] TURBO REMOTE EXCEPTION | {_err_str}")
        return UploadResult(
            destination="turbo",
            success=False,
            state="FAILED",
            error=_err_str,
            retryable=True,
        )


async def _upload_dood(
    media_url: str,
    title: Optional[str],
    _id: str,
) -> UploadResult:
    """Submit remote upload request to DoodStream."""
    try:
        res: DoodUploadResult = await upload_to_dood_remote(media_url=media_url, title=title)
        return UploadResult(
            destination="dood",
            success=res.success,
            state=res.state,
            filecode=res.filecode,
            download_url=res.download_url,
            error=res.error,
            retryable=res.retryable,
        )
    except Exception as exc:
        _err_str = str(exc)
        LOGS.error(f"[coordinator] DOOD REMOTE EXCEPTION | {_err_str}")
        return UploadResult(
            destination="dood",
            success=False,
            state="FAILED",
            error=_err_str,
            retryable=True,
        )
