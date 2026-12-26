from __future__ import annotations

from datetime import UTC
from typing import Any


def read_backup(path, limit):
    import gzip

    with open(path, "rb") as stream:
        compressed = stream.read(2) == b"\x1f\x8b"
        stream.seek(0)
        if compressed:
            with gzip.GzipFile(fileobj=stream) as gz:
                raw = gz.read(limit + 1)
        else:
            raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Backup exceeds decompressed size limit")
    return raw.decode("utf-8")


async def qexport_cmd(event, args, client=None):
    """Export queue, queue_meta, failed_jobs, presets, autorules & settings as versioned UTF-8 JSON (`/qexport`)."""
    import uuid as _uuid
    from datetime import datetime as _dt

    from bot import LOGS
    from bot.utils.backup_utils import format_backup_export_caption, write_backup_file
    from bot.utils.file_io import file_io
    from bot.utils.db_utils import export_portable_backup
    from bot.utils.tg_gate import normalize_parse_mode

    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_owner(user):
        return await facade.try_delete(event)

    if str(args or "").strip().lower() == "dm":
        from bot.workers.auto.maintenance import send_backup

        try:
            return await facade.track_background_task(
                send_backup(user, client or facade.pyro), name="manual_backup"
            )
        except Exception as exc:
            await facade.logger(exc)
            return await facade.reply_message(
                event,
                "Private backup failed. Check the bot DM and try again.",
                quote=True,
            )
    chat_id = facade.extract_chat_id(event)
    work_dir = facade.os.path.join("temp", f"qexport_{_uuid.uuid4().hex[:8]}")
    try:
        await facade.asyncio.to_thread(facade.os.makedirs, work_dir, exist_ok=True)
        payload = await export_portable_backup()
        export_warnings = list(payload.get("export_warnings") or [])
        if export_warnings:
            LOGS.warning(
                "[backup] /qexport generated with %d warning(s): %s",
                len(export_warnings),
                "; ".join(export_warnings[:3]),
            )
        stamp = _dt.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
        out_path = facade.os.path.join(work_dir, f"enc_backup_{stamp}.json")
        await file_io(write_backup_file, out_path, payload=payload)

        cap_html = format_backup_export_caption(payload)
        cli = client or facade.pyro
        send_kw: dict[str, Any] = {
            "caption": cap_html,
            "parse_mode": normalize_parse_mode("html", is_pyrogram=True),
        }
        try:
            from wzgram.types import ReplyParameters
        except ImportError:
            try:
                from pyrogram.types import ReplyParameters
            except ImportError:
                ReplyParameters = None
        mid = getattr(event, "id", None)
        if (
            ReplyParameters is not None
            and isinstance(mid, int)
            and not isinstance(mid, bool)
            and mid < 2_147_483_647
        ):
            send_kw["reply_parameters"] = ReplyParameters(message_id=mid)

        curr_attempt = 1
        max_retries = 3
        while curr_attempt <= max_retries:
            try:
                async with facade.tg_gate.media_upload_slot():
                    await cli.send_document(
                        chat_id=chat_id, document=out_path, **send_kw
                    )
                break
            except facade.pyro_errors.FloodWait as exc:
                wait_val = float(getattr(exc, "value", 5) or 5)
                await facade.tg_gate.record_flood_wait(wait_val, method="send_document")
                if wait_val > 60.0 or curr_attempt >= max_retries:
                    raise
                await facade.asyncio.sleep(wait_val + 1)
                curr_attempt += 1
    except Exception as exc:
        await facade.logger(exc)
        await facade.reply_message(
            event,
            f"<b>🚨 Queue export failed:</b> <code>{facade.html_escape(str(exc)[:600])}</code>",
            quote=True,
            parse_mode="html",
        )
    finally:
        from bot.utils.os_utils import async_rmtree

        await async_rmtree(work_dir)


async def qimport_cmd(event, args, client=None):
    """Restore queue & config from a replied `/qexport` JSON document or pre-clear snapshot (`/qimport [merge|replace|last|list]`)."""
    import json as _json
    import uuid as _uuid
    from datetime import datetime as _dt

    from bot.utils.backup_utils import (
        format_backup_restore_html,
        get_latest_pre_clear_backup,
        list_pre_clear_backups,
        validate_backup_payload,
    )
    from bot.utils.db_utils import import_portable_backup

    from . import queue as facade

    user = event.sender_id
    if not facade.user_is_owner(user):
        return await facade.try_delete(event)

    tokens = [t.strip().lower() for t in str(args or "").split() if t.strip()]
    confirm_empty = "--confirm-empty" in tokens and "replace" in tokens
    if confirm_empty:
        tokens.remove("--confirm-empty")
    if tokens and tokens[0] in ("list", "backups") and len(tokens) == 1:
        snaps = await facade.asyncio.to_thread(list_pre_clear_backups)
        if not snaps:
            return await facade.reply_message(
                event,
                "<b>ℹ️ No pre-clear backup snapshots found.</b>",
                quote=True,
                parse_mode="html",
            )
        lines = ["<b>💾 Available Pre-Clear Snapshots (newest first):</b>"]
        for idx, sp in enumerate(snaps, start=1):
            bn = facade.os.path.basename(sp)
            q_cnt_str = "?"
            try:
                raw_snap = await facade.asyncio.to_thread(
                    read_backup, sp, facade._MAX_QIMPORT_BYTES
                )
                snap_obj = await facade.asyncio.to_thread(_json.loads, raw_snap)
                if isinstance(snap_obj, dict) and isinstance(
                    snap_obj.get("queue"), list
                ):
                    q_cnt_str = str(len(snap_obj["queue"]))
            except (ValueError, OSError, EOFError):
                q_cnt_str = "unreadable"
            try:
                mt = _dt.fromtimestamp(
                    await facade.asyncio.to_thread(facade.os.path.getmtime, sp),
                    tz=UTC,
                ).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
            except OSError:
                mt = "unknown"
            lines.append(
                f"{idx}. <code>{facade.html_escape(bn)}</code> — <code>{q_cnt_str}</code> job(s) (<i>{mt}</i>)"
            )
        lines.append(
            "\n<i>Restore newest with <code>/qimport last [merge|replace]</code>.</i>"
        )
        return await facade.reply_message(
            event, "\n".join(lines), quote=True, parse_mode="html"
        )

    if "last" in tokens:
        other_tokens = [t for t in tokens if t != "last"]
        if len(other_tokens) > 1 or (
            other_tokens and other_tokens[0] not in ("merge", "replace")
        ):
            return await facade.reply_message(
                event,
                "<b>Usage:</b> <code>/qimport last [merge|replace]</code> or <code>/qimport list</code>.",
                quote=True,
                parse_mode="html",
            )
        mode = other_tokens[0] if other_tokens else "merge"
        latest = await facade.asyncio.to_thread(get_latest_pre_clear_backup)
        if latest is None:
            return await facade.reply_message(
                event,
                "<b>ℹ️ No valid pre-clear backup snapshots found.</b>",
                quote=True,
                parse_mode="html",
            )
        snap_path, parsed = latest
        ok, val_err, _ = validate_backup_payload(parsed)
        if not ok:
            return await facade.reply_message(
                event,
                f"<b>⚠️ Snapshot validation failed:</b> <code>{facade.html_escape(str(val_err))}</code>",
                quote=True,
                parse_mode="html",
            )
        try:
            summary = await import_portable_backup(parsed, mode=mode, confirm_empty=confirm_empty)
        except Exception as exc:
            await facade.logger(exc)
            return await facade.reply_message(
                event,
                f"<b>🚨 Queue import failed:</b> <code>{facade.html_escape(str(exc)[:600])}</code>",
                quote=True,
                parse_mode="html",
            )
        report = format_backup_restore_html(summary) + (
            f"\n• <b>Snapshot:</b> <code>{facade.html_escape(facade.os.path.basename(snap_path))}</code>"
        )
        return await facade.reply_message(event, report, quote=True, parse_mode="html")

    mode = tokens[0] if tokens else "merge"
    if len(tokens) > 1 or mode not in ("merge", "replace"):
        return await facade.reply_message(
            event,
            "<b>Usage:</b> Reply to an exported JSON backup with <code>/qimport merge</code> or <code>/qimport replace</code>, or run <code>/qimport last [merge|replace]</code> / <code>/qimport list</code>.",
            quote=True,
            parse_mode="html",
        )

    if not getattr(event, "is_reply", False):
        return await facade.reply_message(
            event,
            "<b>⚠️ Reply to a <code>/qexport</code> JSON document</b> with <code>/qimport [merge|replace]</code>, or run <code>/qimport last [merge|replace]</code> / <code>/qimport list</code>.",
            quote=True,
            parse_mode="html",
        )

    work_dir = facade.os.path.join("temp", f"qimport_{_uuid.uuid4().hex[:8]}")
    try:
        rep_ev = await event.get_reply_message()
        if rep_ev is None:
            return await facade.reply_message(
                event,
                "<b>⚠️ Could not read replied message.</b>",
                quote=True,
                parse_mode="html",
            )

        raw_text: str | None = None
        chat_id = facade.extract_chat_id(event)
        cli = client or facade.pyro
        pyro_rep = None
        if (
            chat_id
            and getattr(rep_ev, "id", None) is not None
            and hasattr(cli, "get_messages")
        ):
            try:
                pyro_rep = await cli.get_messages(chat_id, int(rep_ev.id))
            except Exception:
                pyro_rep = None

        doc = (
            getattr(pyro_rep, "document", None)
            if pyro_rep is not None
            else getattr(rep_ev, "document", None)
        )
        if doc is not None:
            fsize = int(getattr(doc, "file_size", None) or getattr(doc, "size", 0) or 0)
            if fsize > facade._MAX_QIMPORT_BYTES:
                return await facade.reply_message(
                    event,
                    "<b>⚠️ Backup file exceeds 25 MiB safety limit.</b>",
                    quote=True,
                    parse_mode="html",
                )
            await facade.asyncio.to_thread(facade.os.makedirs, work_dir, exist_ok=True)
            dl_target = facade.os.path.join(work_dir, "import_backup.json")
            if pyro_rep is not None and hasattr(cli, "download_media"):
                curr_dl_try = 1
                saved_p = None
                while curr_dl_try <= 3:
                    try:
                        async with facade.tg_gate.media_download_slot():
                            saved_p = await cli.download_media(
                                pyro_rep, file_name=dl_target
                            )
                        break
                    except facade.pyro_errors.FloodWait as exc:
                        wait_val = float(getattr(exc, "value", 5) or 5)
                        await facade.tg_gate.record_flood_wait(
                            wait_val, method="download_media"
                        )
                        if wait_val > 60.0 or curr_dl_try >= 3:
                            raise
                        await facade.asyncio.sleep(wait_val + 1)
                        curr_dl_try += 1
            elif hasattr(rep_ev, "download_media"):
                saved_p = await rep_ev.download_media(file=dl_target)
            else:
                saved_p = None
            if not saved_p or not await facade.asyncio.to_thread(
                facade.os.path.isfile, str(saved_p)
            ):
                return await facade.reply_message(
                    event,
                    "<b>⚠️ Failed to download replied backup document.</b>",
                    quote=True,
                    parse_mode="html",
                )
            raw_text = await facade.asyncio.to_thread(
                read_backup, saved_p, facade._MAX_QIMPORT_BYTES
            )
        else:
            raw_text = str(
                getattr(rep_ev, "raw_text", None) or getattr(rep_ev, "text", None) or ""
            ).strip()
            if raw_text.startswith("```") and raw_text.endswith("```"):
                inner = raw_text[3:-3].strip()
                if inner.lower().startswith("json"):
                    inner = inner[4:].strip()
                raw_text = inner

        if not raw_text:
            return await facade.reply_message(
                event,
                "<b>⚠️ Replied message contains neither a JSON document nor JSON text.</b>",
                quote=True,
                parse_mode="html",
            )

        try:
            def _parse_qimport(text: str):
                obj = _json.loads(text)
                _json.dumps(obj, allow_nan=False)
                return obj

            parsed = await facade.asyncio.to_thread(_parse_qimport, raw_text)
        except (_json.JSONDecodeError, ValueError, RecursionError) as exc:
            return await facade.reply_message(
                event,
                f"<b>⚠️ Invalid UTF-8 JSON:</b> <code>{facade.html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )

        ok, val_err, _ = await facade.asyncio.to_thread(validate_backup_payload, parsed)
        if not ok:
            return await facade.reply_message(
                event,
                f"<b>⚠️ Backup schema validation failed:</b> <code>{facade.html_escape(str(val_err))}</code>",
                quote=True,
                parse_mode="html",
            )

        summary = await import_portable_backup(parsed, mode=mode, confirm_empty=confirm_empty)
        return await facade.reply_message(
            event,
            format_backup_restore_html(summary),
            quote=True,
            parse_mode="html",
        )
    except Exception as exc:
        await facade.logger(exc)
        return await facade.reply_message(
            event,
            f"<b>🚨 Queue import failed:</b> <code>{facade.html_escape(str(exc)[:600])}</code>",
            quote=True,
            parse_mode="html",
        )
    finally:
        from bot.utils.os_utils import async_rmtree

        await async_rmtree(work_dir)
