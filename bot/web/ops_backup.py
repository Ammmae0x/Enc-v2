"""Implementation for ops backup."""

from __future__ import annotations

from . import ops as facade


def _reject_non_finite_json(token: str) -> None:
    raise ValueError(f"Non-finite JSON constant not allowed: {token!r}")


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not facade.math.isfinite(value):
        raise ValueError("Non-finite JSON number not allowed")
    return value


async def build_gzip_backup_with_warnings() -> tuple[bytes, str, list[str]]:
    import tempfile

    if facade.maintenance._backup_lock.locked():
        raise facade.APIError("Backup generation already in progress", 409)
    async with facade.maintenance._backup_lock:
        payload = await facade.db_utils.export_portable_backup()

        def _pack(data: dict[str, facade.Any]) -> bytes:
            with tempfile.SpooledTemporaryFile(max_size=512 * 1024) as spooled:
                expanded_bytes = 0
                with facade.gzip.GzipFile(fileobj=spooled, mode="wb", compresslevel=5) as gz:
                    for encoded in facade.backup_utils.iter_backup_bytes(data, allow_nan=False):
                        expanded_bytes += len(encoded)
                        gz.write(encoded)
                compressed_bytes = spooled.tell()
                if expanded_bytes > facade._MAX_BACKUP:
                    raise facade.APIError(
                        f"Backup expands to {expanded_bytes} bytes, above the dashboard restore limit of "
                        f"{facade._MAX_BACKUP}. Use /qexport for Telegram recovery.", 413
                    )
                if compressed_bytes > facade._MAX_BACKUP - facade._RESTORE_MULTIPART_RESERVE:
                    raise facade.APIError(
                        f"Compressed backup is {compressed_bytes} bytes and exceeds the dashboard multipart "
                        f"budget of {facade._MAX_BACKUP - facade._RESTORE_MULTIPART_RESERVE}. Use /qexport for Telegram recovery.",
                        413,
                    )
                spooled.seek(0)
                return spooled.read()

        warnings = list(payload.get("export_warnings") or [])
        # Keep backup admission until compression stops, even if the
        # request disconnects. A cancelled await cannot stop a thread.
        compressed = await facade.file_io(_pack, payload)
        del payload
        stamp = facade.datetime.now(facade.UTC)
        facade._last_backup_at = stamp.isoformat()
        filename = f"enc-v2-backup-{stamp:%Y%m%d-%H%M%S}.json.gz"
        if warnings:
            from bot import LOGS

            LOGS.warning(
                "[backup] Exported %s with %d warning(s): %s",
                filename,
                len(warnings),
                "; ".join(warnings[:3]),
            )
        from bot.utils.telemetry import reclaim_memory

        await facade.asyncio.to_thread(reclaim_memory, "post_backup")
        return compressed, filename, warnings


async def build_gzip_backup() -> tuple[bytes, str]:
    compressed, filename, _ = await facade.build_gzip_backup_with_warnings()
    return compressed, filename


def _decode_backup(content, filename):
    import io
    import json
    import zlib

    try:
        if filename.endswith(".json.gz"):
            with facade.gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:
                content = stream.read(facade._MAX_BACKUP + 1)
        if len(content) > facade._MAX_BACKUP:
            raise facade.APIError("Expanded backup exceeds 8 MiB", 413)
        raw = json.loads(
            content.decode("utf-8-sig"), parse_constant=facade._reject_non_finite_json,
            parse_float=facade._parse_finite_json_float,
        )
        valid, error, bundle = facade.backup_utils.validate_backup_payload(raw)
    except (OSError, EOFError, zlib.error, RecursionError, ValueError, TypeError) as exc:
        raise facade.APIError("Invalid JSON or gzip backup") from exc
    if not valid:
        raise facade.APIError(error)
    return bundle


async def _read_part_bounded(part, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = await part.read_chunk(facade._RESTORE_CHUNK_BYTES)
        if not chunk:
            break
        if len(buf) + len(chunk) > max_bytes:
            raise facade.APIError("Provide an upload of at most 8 MiB", 413)
        buf.extend(chunk)
    return bytes(buf)


async def restore_upload(request):
    if facade._bot.shutting_down:
        raise facade.web.HTTPServiceUnavailable()
    if request.content_type != "multipart/form-data" or request.headers.get("Content-Encoding"):
        raise facade.web.HTTPUnsupportedMediaType()
    if request.content_length is None or request.content_length > facade._MAX_BACKUP:
        raise facade.APIError("Provide an upload of at most 8 MiB", 413)
    # aiohttp also applies the app-wide JSON limit to each multipart body part.
    reader = await request.clone(client_max_size=facade._MAX_BACKUP).multipart()
    fields = {}
    while part := await reader.next():
        if not hasattr(part, "filename"):
            raise facade.APIError("Nested multipart uploads are not supported", 400)
        if part.name not in ("file", "mode", "dry_run", "confirm", "confirm_empty") or part.name in fields:
            raise facade.APIError("Unexpected upload field")
        if part.name == "file":
            filename = (part.filename or "").lower()
            if not filename.endswith((".json", ".json.gz")):
                raise facade.APIError("Choose a .json or .json.gz backup")
            raw_bytes = await facade._read_part_bounded(part, facade._MAX_BACKUP)
            fields["file"] = await facade.asyncio.to_thread(facade._decode_backup, raw_bytes, filename)
            del raw_bytes
        else:
            fields[part.name] = (await facade._read_part_bounded(part, 64)).decode()
    mode = fields.get("mode", "merge")
    dry_run = fields.get("dry_run", "true")
    if "file" not in fields or mode not in ("merge", "replace") or dry_run not in ("true", "false"):
        raise facade.APIError("Invalid backup options")
    if dry_run == "false" and fields.get("confirm") != "true":
        raise facade.APIError("Confirm the restore first")
    bundle = fields["file"]
    if mode == "replace" and not bundle["queue_present"]:
        raise facade.APIError("A backup without a queue list supports merge only.", 400)
    empty = mode == "replace" and not bundle["queue"]
    if empty and dry_run == "false" and fields.get("confirm_empty") != "true":
        raise facade.APIError("Explicitly confirm removal of all idle jobs.", 400)
    from .intake import resolve_and_validate_public_http_url

    async def _check_entry_url(entry_obj):
        try:
            is_url = bool(entry_obj[2][4][0])
            raw_url = str(entry_obj[2][4][1] or "").strip() if is_url else ""
        except (TypeError, IndexError):
            return
        if not raw_url:
            return
        low_url = raw_url.lower()
        if low_url.startswith(("http:", "https:")):
            await resolve_and_validate_public_http_url(raw_url, fail_closed_on_dns_error=True)
        elif not low_url.startswith("magnet:"):
            raise facade.APIError("Unsupported URL scheme in backup entry", 400)

    try:
        for _, entry, _ in bundle["queue"]:
            await _check_entry_url(entry)
        for row in (bundle.get("quarantine") or {}).values():
            rec = row.get("record") if isinstance(row, dict) else None
            if isinstance(rec, dict) and rec.get("job_entry"):
                await _check_entry_url(rec["job_entry"])
        for rec in (bundle.get("failed_jobs") or []):
            if isinstance(rec, dict) and rec.get("job_entry"):
                await _check_entry_url(rec["job_entry"])
        if dry_run == "true":
            preview = await facade.backup_utils.preview_portable_backup(bundle, mode=mode)
            return {"ok": True, "dry_run": True, "mode": mode, "preview": preview, "empty_replace": empty}
        summary = await facade.backup_utils.restore_portable_backup(bundle, mode=mode, confirm_empty=empty)
        return {"ok": True, "dry_run": False, "summary": summary}
    except ValueError as exc:
        raise facade.APIError(str(exc), 409) from exc
    finally:
        fields.clear()
        from bot.utils.telemetry import reclaim_memory

        await facade.asyncio.to_thread(reclaim_memory, "post_restore")
