"""Lifecycle-bound interval jobs. APScheduler invokes these on the bot loop."""

import asyncio
import gzip
import io
from bot.utils.file_io import file_io, temporary_directory
from datetime import UTC, datetime
from pathlib import Path

from bot import LOGS, pyro
from bot.config import _bot, conf
from bot.utils.bot_utils import track_background_task

_scheduler = None
_backup_lock = asyncio.Lock()
_cleanup_lock = asyncio.Lock()
_last_delivery = None


def last_delivery():
    return _last_delivery


def _compress(payload, target: Path | None = None):
    from bot.utils.backup_utils import iter_backup_bytes

    expanded = 0
    with (target.open("wb") if target is not None else io.BytesIO()) as output:
        with gzip.GzipFile(filename="", fileobj=output, mode="wb", compresslevel=5) as stream:
            for chunk in iter_backup_bytes(payload):
                expanded += len(chunk)
                if expanded > 25 * 1024 * 1024:
                    raise ValueError("Backup exceeds the 25 MiB restore limit")
                stream.write(chunk)
        if target is None:
            return output.getvalue()
    return None


async def send_backup(owner, client=None):
    from bot.utils.backup_utils import format_backup_export_caption
    from bot.utils.db_utils import export_portable_backup
    from bot.utils.tg_gate import normalize_parse_mode, tg_gate

    global _last_delivery
    if int(owner) <= 0 or str(owner) not in str(conf.OWNER).split():
        raise PermissionError("Expected a configured owner")
    if _backup_lock.locked():
        raise RuntimeError("Backup already running")
    async with _backup_lock, asyncio.timeout(180):
        payload = await export_portable_backup()
        export_warnings = list(payload.get("export_warnings") or [])
        if export_warnings:
            LOGS.warning(
                "[backup] Scheduled/DM backup generated with %d warning(s): %s",
                len(export_warnings),
                "; ".join(export_warnings[:3]),
            )
        async with temporary_directory(prefix="owner_backup_") as folder:
            # Stream directly to the private output file. Keep the lock and
            # workspace until the admitted compressor has finished, even on
            # cancellation or timeout.
            pending = Path(folder) / "backup.json.gz"
            caption_prefix = format_backup_export_caption(payload)
            batches = len(payload.get("batch_queue") or [])
            # Executor work items can retain their argument tuple briefly after
            # the awaited future completes. Transfer the payload to a one-shot
            # holder and empty it in the worker, not in the event-loop caller.
            owned_payload = [payload]
            del payload

            def compress_owned():
                return _compress(owned_payload.pop(), pending)

            await file_io(compress_owned)
            stamp = datetime.now(UTC)
            caption = caption_prefix + f"\n{stamp:%Y-%m-%d %H:%M UTC} · Batches {batches}"
            target = Path(folder) / f"enc_backup_{stamp:%Y%m%d_%H%M%S}.json.gz"
            await file_io(pending.replace, target)
            async with tg_gate.media_upload_slot():
                await (client or pyro).send_document(
                    chat_id=int(owner),
                    document=str(target),
                    caption=caption,
                    parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                )
            _last_delivery = datetime.now(UTC)


async def cleanup():
    from bot.utils.os_utils import (
        clean_inactive_workspace_dirs,
        cleanup_safe_temp_files,
    )

    if _cleanup_lock.locked() or not getattr(_bot, "orphan_cleanup_interval_hours", 6):
        return
    from bot.workers.uploaders.coordinator import prune_orphaned_split_uploads

    async with _cleanup_lock:
        await prune_orphaned_split_uploads()
        # Cancellation must not admit another cleanup while a filesystem
        # scan or removal is still executing in the worker.
        count, size = await file_io(
            clean_inactive_workspace_dirs, min_age=86400
        )
        extra, more = await file_io(cleanup_safe_temp_files, 86400)
        from bot.workers.downloaders.dl_helpers import prefetch_manager

        stale, cached = await file_io(
            prefetch_manager.cleanup_orphaned_staging_files, min_age=86400, max_entries=256,
        )
        extra += stale
        more += cached
        if size + more:
            LOGS.info(
                "Removed %d orphan entries, reclaimed %.2f MB",
                count + extra,
                (size + more) / 1048576,
            )


async def _dispatch(job):
    if _scheduler is None or getattr(_bot, "shutting_down", False):
        return
    if job == "owner_backup":
        if not getattr(_bot, "auto_backup_enabled", False) or _backup_lock.locked():
            return
        task = send_backup(str(conf.OWNER).split()[0])
    else:
        task = cleanup()
    await track_background_task(task, name=job)


def configure(scheduler=None):
    global _scheduler
    if scheduler is not None:
        _scheduler = scheduler
    if _scheduler is None:
        return
    for job, hours in (
        (
            "owner_backup",
            getattr(_bot, "auto_backup_interval_hours", 24)
            if getattr(_bot, "auto_backup_enabled", False)
            else 0,
        ),
        ("orphan_cleanup", getattr(_bot, "orphan_cleanup_interval_hours", 6)),
    ):
        existing = _scheduler.get_job(job)
        if hours:
            if existing and existing.trigger.interval.total_seconds() == hours * 3600:
                continue
            if existing:
                _scheduler.reschedule_job(job, trigger="interval", hours=hours)
                continue
            _scheduler.add_job(
                _dispatch,
                "interval",
                args=[job],
                hours=hours,
                id=job,
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
        elif existing:
            _scheduler.remove_job(job)


def stop():
    global _scheduler
    _scheduler = None
