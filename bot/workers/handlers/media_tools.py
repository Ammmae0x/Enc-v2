"""Telegram command & callback handlers for /sample, /crftest, /trim, and /split."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Optional

from bot import Button, ffmpeg_file, pyro, tele
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.utils.bot_utils import atomic_write_text, encode_job as ejob, get_filename, get_queue, is_url, video_mimetype
from bot.utils.callback_protocol import extract_callback_identity, safe_callback_answer
from bot.utils.db_utils import save2db2
from bot.utils.history_utils import clear_encode_history, format_history_report
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    edit_message,
    extract_chat_id,
    reply_message,
    report_failed_download,
    try_delete,
    user_is_allowed,
    user_is_owner,
)
from bot.utils.os_utils import file_exists, safe_join_under, safe_resolve_under, sanitize_filename
from bot.utils.sample_utils import (
    _tokenize_cli,
    build_crf_updated_template,
    compute_split_ranges,
    format_crftest_report,
    format_hms,
    generate_sample_montage,
    get_effective_auto_sample_min_duration,
    get_media_tool_semaphore,
    is_http_url,
    parse_crftest_args,
    parse_sample_args,
    parse_split_args,
    parse_trim_args,
    probe_media_details,
    run_crftest,
    run_subprocess_exec,
    run_trim_clip,
)
from bot.utils.track_utils import (
    build_map_args_from_selection,
    build_remux_selected_argv,
    build_tracks_keyboard,
    build_tracks_text,
    cleanup_track_session_async,
    create_track_session,
    extract_picker_streams,
    get_track_session,
    pop_track_session,
    set_pending_next_map,
)
from bot.utils.tg_gate import tg_gate
from bot.workers.downloaders.download import Downloader as downloader
from bot.workers.uploaders.upload import Uploader as uploader


def _get_sender_id(event: Any) -> Any:
    uid = getattr(event, "sender_id", None)
    if uid is None and getattr(event, "from_user", None) is not None:
        uid = getattr(event.from_user, "id", None)
    return uid


async def _resolve_pyro_message(client: Any, chat_id: Any, msg_id: Any) -> Any:
    """Resolve a Pyrogram Message cleanly, avoiding Telethon Event/Message objects."""
    if not chat_id or not msg_id:
        return None
    tg_client = pyro if (client is None or client is tele) else client
    if hasattr(tg_client, "get_messages"):
        try:
            msg = await tg_client.get_messages(chat_id, int(msg_id))
            if msg and getattr(msg, "empty", False) is not True:
                return msg
        except Exception:
            pass
    if tg_client is not pyro and hasattr(pyro, "get_messages"):
        try:
            msg = await pyro.get_messages(chat_id, int(msg_id))
            if msg and getattr(msg, "empty", False) is not True:
                return msg
        except Exception:
            pass
    return None


async def _get_pyro_reply_target(event: Any, client: Any, rep_event: Any = None) -> Any:
    chat_id = extract_chat_id(event)
    target_id = getattr(rep_event, "id", None) or getattr(event, "id", None)
    msg = await _resolve_pyro_message(client, chat_id, target_id)
    if msg is not None:
        return msg
    if hasattr(event, "reply_video") or hasattr(event, "reply_document"):
        return event
    return None


async def _acquire_media_source(
    event: Any,
    positional_tokens: list[str],
    client: Any,
    work_dir: str,
    status_msg: Any,
) -> tuple[Optional[str], Optional[str], Any, Any]:
    """Resolve input media from URL, owner local path, or replied Telegram media/link.

    Returns `(source_path_or_url, display_name, downloader_instance_or_None, pyro_reply_target)`.
    """
    os.makedirs(work_dir, exist_ok=True)
    pyro_client = client or pyro
    sender_id = _get_sender_id(event)
    chat_id = extract_chat_id(event)
    rep_event = await event.get_reply_message() if getattr(event, "is_reply", False) else None
    pyro_msg = None
    if rep_event is not None and chat_id:
        try:
            pyro_msg = await pyro_client.get_messages(chat_id, int(rep_event.id))
        except Exception:
            pyro_msg = None

    # 1. Explicit positional URL or owner-accessible workspace file path
    if positional_tokens:
        candidate = positional_tokens[0].strip()
        if is_http_url(candidate):
            try:
                meta = await probe_media_details(candidate, timeout=25.0)
                if meta["duration"] > 0:
                    disp = os.path.basename(candidate.split("?")[0]) or "remote_video.mp4"
                    reply_target = await _get_pyro_reply_target(event, pyro_client, rep_event)
                    return candidate, disp, None, reply_target
            except Exception:
                pass
            dl_obj = downloader(
                sender=sender_id or 0,
                _id=f"{chat_id}:{getattr(status_msg, 'id', 0)}",
                uri=candidate,
                folder=work_dir.rstrip("/") + "/",
            )
            downloaded = await dl_obj.start(None, 0, pyro_msg or event, status_msg)
            if dl_obj.is_cancelled or dl_obj.download_error or not downloaded:
                await report_failed_download(dl_obj, status_msg, dl_obj.file_name or candidate, sender_id)
                return None, None, dl_obj, pyro_msg
            reply_target = await _get_pyro_reply_target(event, pyro_client, rep_event)
            return dl_obj.path, dl_obj.file_name or os.path.basename(dl_obj.path), dl_obj, reply_target

        if user_is_owner(sender_id):
            try:
                resolved = safe_resolve_under(".", candidate)
                if os.path.isfile(str(resolved)):
                    reply_target = await _get_pyro_reply_target(event, pyro_client, rep_event)
                    return str(resolved), os.path.basename(str(resolved)), None, reply_target
            except ValueError:
                pass

    # 2. Replied Telegram message (link or media)
    if pyro_msg is None:
        if status_msg:
            await edit_message(
                status_msg,
                "`Reply to a Telegram video/document or pass a direct HTTP URL.`",
                force=True,
                min_interval=0.0,
            )
        return None, None, None, None

    if getattr(pyro_msg, "text", None):
        link_txt = pyro_msg.text.strip().split()[0]
        if is_http_url(link_txt):
            try:
                meta = await probe_media_details(link_txt, timeout=25.0)
                if meta["duration"] > 0:
                    disp = os.path.basename(link_txt.split("?")[0]) or "remote_video.mp4"
                    return link_txt, disp, None, pyro_msg
            except Exception:
                pass
        if is_url(link_txt):
            dl_obj = downloader(
                sender=sender_id or 0,
                _id=f"{chat_id}:{getattr(status_msg, 'id', 0)}",
                uri=link_txt,
                folder=work_dir.rstrip("/") + "/",
            )
            downloaded = await dl_obj.start(None, 0, pyro_msg, status_msg)
            if dl_obj.is_cancelled or dl_obj.download_error or not downloaded:
                await report_failed_download(dl_obj, status_msg, dl_obj.file_name or link_txt, sender_id)
                return None, None, dl_obj, pyro_msg
            return dl_obj.path, dl_obj.file_name or os.path.basename(dl_obj.path), dl_obj, pyro_msg
        await edit_message(status_msg, "`Replied text is not a valid video URL.`", force=True, min_interval=0.0)
        return None, None, None, pyro_msg

    if getattr(pyro_msg, "document", None):
        mime = getattr(pyro_msg.document, "mime_type", "") or ""
        fname = getattr(pyro_msg.document, "file_name", "") or ""
        if mime and mime not in video_mimetype and not fname.lower().endswith((".mkv", ".mp4", ".webm", ".mov", ".avi", ".ts", ".m4v")):
            await edit_message(status_msg, "`Replied document is not a supported video file.`", force=True, min_interval=0.0)
            return None, None, None, pyro_msg
    elif not getattr(pyro_msg, "video", None):
        await edit_message(status_msg, "`Reply to a video/document or direct video URL.`", force=True, min_interval=0.0)
        return None, None, None, pyro_msg

    fname = get_filename(pyro_msg) or "input_video.mkv"
    safe_name = sanitize_filename(fname)
    dl_obj = downloader(
        sender=sender_id or 0,
        _id=f"{chat_id}:{getattr(status_msg, 'id', 0)}",
        uri=None,
        folder=work_dir.rstrip("/") + "/",
    )
    downloaded = await dl_obj.start(safe_name, 0, pyro_msg, status_msg)
    if dl_obj.is_cancelled or dl_obj.download_error or not downloaded:
        await report_failed_download(dl_obj, status_msg, safe_name, sender_id)
        return None, None, dl_obj, pyro_msg
    return dl_obj.path or safe_join_under(work_dir, safe_name), safe_name, dl_obj, pyro_msg


def _get_active_ffmpeg_template() -> str:
    if file_exists(ffmpeg_file):
        try:
            with open(ffmpeg_file, "r", encoding="utf-8") as fh:
                content = fh.read().strip()
            if content:
                return content
        except Exception:
            pass
    return str(conf.FFMPEG)


async def sample_cmd(event, args, client):
    """
    Generate a multi-timestamp highlight montage reel (default ~60s MP4).
    Aliases: /sample, /highlights, /hl
    Flags:
      -t <sec>        Total target montage duration (default 60)
      -n <count>      Number of highlight clips (default 6)
      -c <sec>        Duration per highlight clip (overrides auto split)
      -trim <a[,b]>   Skip intro/outro % (default 5 -> skips first/last 5%)
      -q <crf>        Re-encode quality CRF (default 26)
      -res <height>   Max vertical height (default 720; 0/orig keeps source)
      -fast           Stream-copy keyframe seek mode (faster, no re-encode)
      -mute           Strip audio
      -stamp / -nostamp  Burn HH:MM:SS source badge (default ON)
      -sync           Align clips around evenly-spaced screenshot timestamps
      -auto <on|off|status|min <sec>>  Configure post-encode smart auto-highlights (owner)
    Usage:
      Reply to a video or pass a direct URL: /sample -t 60 -n 6 -res 720
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        opts, pos = parse_sample_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    if opts.auto_action is not None:
        if not user_is_owner(sender_id):
            return await reply_message(event, "`Only the owner can toggle auto-sample.`")
        if opts.auto_action == "min":
            if opts.auto_min_duration == -1:
                _bot.auto_sample_min_duration = None
                eff_min = get_effective_auto_sample_min_duration()
                return await reply_message(
                    event,
                    f"**Auto-Sample minimum duration reset to default:** `{eff_min}s`",
                )
            _bot.auto_sample_min_duration = int(opts.auto_min_duration)
            return await reply_message(
                event,
                f"**Auto-Sample minimum duration set to:** `{_bot.auto_sample_min_duration}s`",
            )
        if opts.auto_action == "status":
            cur = getattr(_bot, "auto_sample", conf.AUTO_SAMPLE)
            eff_min = get_effective_auto_sample_min_duration()
            src_tag = "runtime" if getattr(_bot, "auto_sample_min_duration", None) is not None else "default"
            return await reply_message(
                event,
                f"**Auto-Sample after encode:** `{'ON' if cur else 'OFF'}`\n"
                f"**Min Duration:** `{eff_min}s` ({src_tag})\n"
                f"**Default Args:** `{conf.AUTO_SAMPLE_ARGS}`",
            )
        enabled = opts.auto_action == "on"
        _bot.auto_sample = enabled
        eff_min = get_effective_auto_sample_min_duration()
        return await reply_message(
            event,
            f"**Auto-Sample after encode turned** `{'ON' if enabled else 'OFF'}`.\n"
            f"**Min Duration:** `{eff_min}s` | **Preset args:** `{conf.AUTO_SAMPLE_ARGS}`",
        )

    work_dir = os.path.join("temp", f"sample_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Preparing highlight montage…`")
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        async def _status_cb(text: str):
            await edit_message(status_msg, f"`{text}`")

        out_path, segments, fallback_used = await generate_sample_montage(
            src,
            work_dir,
            opts,
            output_name=disp_name,
            on_status=_status_cb,
        )

        stamps = ", ".join(format_hms(s) for s, _ in segments)
        mode_note = "Fast Copy" if opts.fast else f"x264 CRF {opts.crf}"
        fallback_note = "\n_(Timestamp overlay skipped: drawtext/font unavailable)_" if fallback_used else ""
        cap = (
            f"🎬 **Highlights Reel** — `{sanitize_filename(disp_name or 'video')}`\n"
            f"⏱ **Clips ({len(segments)}):** `{stamps}`\n"
            f"⚙️ **Mode:** `{mode_note}`{fallback_note}"
        )

        u_id = f"{extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
        up = uploader(sender_id or 0, u_id)
        sent = await up.start(
            extract_chat_id(event),
            out_path,
            status_msg,
            None,
            cap,
            reply_target,
            force_video=True,
        )
        if not up.is_cancelled:
            if sent:
                await try_delete(status_msg)
            else:
                await edit_message(
                    status_msg,
                    f"`Sample upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        else:
            await edit_message(status_msg, "`Sample upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`Sample failed: {exc}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)


async def crftest_cmd(event, args, client):
    """
    Test multiple CRF values on multi-point sample clips and project full file size.
    Flags / Arguments:
      [24,27,30] or -c 24,27,30   CRFs to benchmark (default 24,27,30)
      -n <points>                 Sample points across video (default 3)
      -d <sec>                    Duration per point (default 5s -> 3x5s = 15s)
      -pre <preset>               Override encoder preset temporarily
    Usage:
      Reply to a video or pass a direct URL: /crftest 24,27,30
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        crfs, points, clip_s, preset_ov, pos = parse_crftest_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    work_dir = os.path.join("temp", f"crftest_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Preparing multi-point CRF test ({','.join(map(str, crfs))})…`")
    try:
        src, disp_name, download_obj, _ = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        async def _status_cb(text: str):
            await edit_message(status_msg, text)

        base_tmpl = _get_active_ffmpeg_template()
        report = await run_crftest(
            src,
            work_dir,
            crfs,
            base_tmpl,
            points=points,
            clip_s=clip_s,
            preset_override=preset_ov,
            on_status=_status_cb,
        )
        text = format_crftest_report(report, disp_name or "video")

        buttons = []
        row = []
        for entry in report["results"]:
            crf_val = entry["crf"]
            row.append(Button.inline(f"Apply CRF {crf_val}", data=f"crfa_{crf_val}"))
            if len(row) == 3:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append([Button.inline("❌ Close", data="crfd")])

        await edit_message(
            status_msg,
            text,
            buttons=buttons,
            force=True,
            min_interval=0.0,
        )
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`CRF test failed: {exc}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)


async def apply_crftest_callback(client, query):
    """Apply selected CRF value from /crftest buttons into ffmpeg.txt & DB."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_owner(user_id):
        return await safe_callback_answer(query, "Owner only!", show_alert=True)

    raw_val = data.replace("crfa_", "", 1).strip()
    if not raw_val.isdigit():
        return await safe_callback_answer(query, "Invalid CRF value.", show_alert=True)
    crf_val = int(raw_val)
    if crf_val < 0 or crf_val > 51:
        return await safe_callback_answer(query, "CRF out of range (0-51).", show_alert=True)

    current_tmpl = _get_active_ffmpeg_template()
    updated = build_crf_updated_template(current_tmpl, crf_val)
    atomic_write_text(ffmpeg_file, updated + "\n")
    await save2db2(updated, "ffmpeg")
    if not ejob.busy:
        ejob.reset()

    await safe_callback_answer(query, f"✅ Updated FFmpeg preset to CRF {crf_val}", show_alert=True)


async def dismiss_crftest_callback(client, query):
    user_id, _, _, _ = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    await safe_callback_answer(query)
    try:
        if hasattr(query, "message") and query.message is not None:
            await tg_gate.execute(query.message.delete, max_retries=1, raise_on_flood=False)
        elif hasattr(query, "delete"):
            await tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
    except Exception:
        pass


async def trim_cmd(event, args, client):
    """
    Cut a time range or chapter cleanly without queueing a full encode.
    Usage:
      /trim <start> <end> [-enc] [-q <crf>]   e.g. /trim 01:24 03:50
      /trim -ch <N> [-enc]                    extract 1-based chapter N
      /trim -chapters                         list available chapters & times
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        opts, pos = parse_trim_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    if not opts.list_chapters and opts.chapter is None and (opts.start_s is None or opts.end_s is None):
        return await reply_message(event, f"`{trim_cmd.__doc__}`")

    work_dir = os.path.join("temp", f"trim_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Preparing trim…`")
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        meta = await probe_media_details(src)
        chapters = meta["chapters"]
        duration = meta["duration"]

        if opts.list_chapters:
            if not chapters:
                return await edit_message(status_msg, "`No chapters found in this video.`", force=True, min_interval=0.0)
            lines = [f"**📑 Chapters ({len(chapters)}) —** `{sanitize_filename(disp_name or 'video')}`\n"]
            for ch in chapters[:40]:
                lines.append(f"`{ch['index']:>2}.` **{ch['title']}** (`{format_hms(ch['start'])} → {format_hms(ch['end'])}`)")
            if len(chapters) > 40:
                lines.append(f"\n_...and {len(chapters) - 40} more chapters._")
            return await edit_message(status_msg, "\n".join(lines), force=True, min_interval=0.0)

        if opts.chapter is not None:
            if not chapters or opts.chapter > len(chapters):
                return await edit_message(
                    status_msg,
                    f"`Chapter {opts.chapter} not found (total chapters: {len(chapters)}).`",
                    force=True,
                    min_interval=0.0,
                )
            ch = chapters[opts.chapter - 1]
            start_s, end_s = ch["start"], ch["end"]
            suffix_tag = f"Ch{opts.chapter:02d}"
        else:
            start_s, end_s = float(opts.start_s), float(opts.end_s)
            suffix_tag = f"{format_hms(start_s).replace(':', '')}-{format_hms(end_s).replace(':', '')}"

        if duration > 0:
            if start_s >= duration:
                return await edit_message(status_msg, f"`Start time exceeds video duration ({format_hms(duration)}).`", force=True, min_interval=0.0)
            end_s = min(end_s, duration)
        if end_s <= start_s:
            return await edit_message(status_msg, "`End time must be greater than start time.`", force=True, min_interval=0.0)

        src_ext = Path(disp_name or "clip.mp4").suffix or ".mkv"
        out_ext = ".mp4" if opts.reencode or src_ext.lower() in (".mp4", ".m4v", ".mov") else src_ext
        stem = Path(sanitize_filename(disp_name or "clip")).stem
        out_name = f"{stem}_[{suffix_tag}]{out_ext}"

        await edit_message(status_msg, f"✂️ `Trimming {format_hms(start_s)} → {format_hms(end_s)}…`")
        out_path = await run_trim_clip(
            src,
            work_dir,
            start_s,
            end_s,
            out_filename=out_name,
            reencode=opts.reencode,
            crf=opts.crf,
            has_audio=bool(meta["has_audio"]),
        )

        cap = (
            f"✂️ **Trimmed Clip** — `{out_name}`\n"
            f"⏱ **Range:** `{format_hms(start_s)} → {format_hms(end_s)}` (`{'Re-encoded' if opts.reencode else 'Stream Copy'}`)"
        )
        u_id = f"{extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
        up = uploader(sender_id or 0, u_id)
        sent = await up.start(
            extract_chat_id(event),
            out_path,
            status_msg,
            None,
            cap,
            reply_target,
            force_video=True,
        )
        if not up.is_cancelled:
            if sent:
                await try_delete(status_msg)
            else:
                await edit_message(status_msg, f"`Upload failed: {up.upload_error or 'unknown error'}`", force=True, min_interval=0.0)
        else:
            await edit_message(status_msg, "`Trim upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`Trim failed: {exc}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)


async def split_cmd(event, args, client):
    """
    Split a video by duration (-m <minutes>) or chapters (-ch) and upload parts.
    Flags:
      -m <minutes>   Split into equal chunks (default 10m)
      -ch            Split by embedded MKV/MP4 chapters
      -enc           Re-encode cuts instead of fast stream-copy
      -q <crf>       CRF when using -enc (default 23)
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        opts, pos = parse_split_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    work_dir = os.path.join("temp", f"split_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Preparing video split…`")
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        meta = await probe_media_details(src)
        duration = meta["duration"]
        if duration <= 0:
            return await edit_message(status_msg, "`Could not determine video duration.`", force=True, min_interval=0.0)

        if opts.by_chapters:
            if not meta["chapters"]:
                return await edit_message(status_msg, "`No chapters found in this video for -ch split.`", force=True, min_interval=0.0)
            ranges = compute_split_ranges(duration, chapters=meta["chapters"])
        else:
            ranges = compute_split_ranges(duration, chunk_seconds=float(opts.minutes or 10.0) * 60.0)

        if not ranges:
            return await edit_message(status_msg, "`Nothing to split.`", force=True, min_interval=0.0)
        if len(ranges) > 30:
            return await edit_message(
                status_msg,
                f"`Split produced {len(ranges)} parts (>30 safety limit). Use larger -m duration.`",
                force=True,
                min_interval=0.0,
            )

        src_ext = Path(disp_name or "part.mp4").suffix or ".mkv"
        out_ext = ".mp4" if opts.reencode or src_ext.lower() in (".mp4", ".m4v", ".mov") else src_ext
        stem = Path(sanitize_filename(disp_name or "video")).stem
        total_parts = len(ranges)
        uploaded_count = 0

        for idx, (st_s, en_s, label) in enumerate(ranges, start=1):
            part_name = f"{stem}_{label}{out_ext}"
            await edit_message(
                status_msg,
                f"✂️ `Splitting & uploading part {idx}/{total_parts} ({format_hms(st_s)} → {format_hms(en_s)})…`",
            )
            part_path = await run_trim_clip(
                src,
                work_dir,
                st_s,
                en_s,
                out_filename=part_name,
                reencode=opts.reencode,
                crf=opts.crf,
                has_audio=bool(meta["has_audio"]),
            )
            try:
                cap = (
                    f"📦 **Part {idx}/{total_parts}** — `{part_name}`\n"
                    f"⏱ `{format_hms(st_s)} → {format_hms(en_s)}`"
                )
                u_id = f"{extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
                up = uploader(sender_id or 0, u_id)
                sent = await up.start(
                    extract_chat_id(event),
                    part_path,
                    status_msg,
                    None,
                    cap,
                    reply_target,
                    force_video=True,
                )
                if up.is_cancelled:
                    return await edit_message(status_msg, "`Split upload cancelled.`", force=True, min_interval=0.0)
                if sent:
                    uploaded_count += 1
            finally:
                try:
                    os.remove(part_path)
                except OSError:
                    pass

        await edit_message(
            status_msg,
            f"✅ `Split completed: uploaded {uploaded_count}/{total_parts} parts.`",
            force=True,
            min_interval=0.0,
        )
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`Split failed: {exc}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        shutil.rmtree(work_dir, ignore_errors=True)


async def tracks_cmd(event, args, client):
    """
    Inspect video/audio/subtitle streams and interactively toggle tracks to keep.
    Supports instant stream-copy remuxing or saving custom `-map` selection for encoding.
    Usage:
      Reply to a video/document or pass a direct URL: /tracks
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    pos = [a for a in _tokenize_cli(args or "") if a.strip()]
    work_dir = os.path.join("temp", f"tracks_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Inspecting media tracks…`")
    handoff_to_session = False
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        meta = await probe_media_details(src)
        streams = extract_picker_streams(meta)
        if not streams:
            return await edit_message(status_msg, "`No selectable video/audio/subtitle streams found.`", force=True, min_interval=0.0)

        rep_info = None
        has_tg_media = False
        if reply_target is not None:
            r_cid = extract_chat_id(reply_target)
            r_mid = getattr(reply_target, "id", None)
            if r_cid and r_mid:
                rep_info = (r_cid, int(r_mid))
                has_tg_media = bool(getattr(reply_target, "video", None) or getattr(reply_target, "document", None))

        token = create_track_session(
            owner_id=sender_id,
            src=src,
            display_name=disp_name or "video",
            work_dir=work_dir,
            streams=streams,
            reply_msg_info=rep_info,
            has_telegram_media=has_tg_media,
            download_obj=download_obj,
        )
        sess = get_track_session(token)
        handoff_to_session = True
        await edit_message(
            status_msg,
            build_tracks_text(sess),
            buttons=build_tracks_keyboard(token, sess),
            force=True,
            min_interval=0.0,
        )
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`Track inspection failed: {exc}`", force=True, min_interval=0.0)
    finally:
        if not handoff_to_session:
            if download_obj:
                try:
                    await download_obj.clean_download()
                except Exception:
                    pass
            shutil.rmtree(work_dir, ignore_errors=True)


async def tracks_callback(client, query):
    """Handle interactive /tracks inline buttons (`trk_<action>_<token>[_<idx>]`)."""
    user_id, chat_id, msg_id, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    parts = data.split("_")
    if len(parts) < 3 or parts[0] != "trk":
        return await safe_callback_answer(query, "Invalid track action.", show_alert=True)

    action = parts[1]
    token = parts[2]
    sess = get_track_session(token)
    if not sess:
        return await safe_callback_answer(query, "Track session expired. Run /tracks again.", show_alert=True)

    owner_id = sess.get("owner_id")
    if not (user_is_owner(user_id) or (owner_id is not None and user_id == owner_id)):
        return await safe_callback_answer(query, "Only the requester or owner can edit this session.", show_alert=True)

    if action == "x":
        popped = pop_track_session(token, cleanup_dir=True)
        await cleanup_track_session_async(popped, cleanup_dir=True)
        await safe_callback_answer(query, "Closed.")
        try:
            if hasattr(query, "message") and query.message is not None:
                await tg_gate.execute(query.message.delete, max_retries=1, raise_on_flood=False)
            elif hasattr(query, "delete"):
                await tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
        except Exception:
            pass
        return

    if action == "t":
        if len(parts) < 4 or not parts[3].isdigit():
            return await safe_callback_answer(query, "Invalid stream index.", show_alert=True)
        target_idx = int(parts[3])
        for st in sess.get("streams") or []:
            if int(st["index"]) == target_idx:
                st["selected"] = not bool(st.get("selected"))
                break
        await safe_callback_answer(query)
        await edit_message(
            query,
            build_tracks_text(sess),
            buttons=build_tracks_keyboard(token, sess),
            force=True,
            min_interval=0.0,
        )
        return

    map_args = build_map_args_from_selection(sess.get("streams") or [])
    if not map_args:
        return await safe_callback_answer(query, "Select at least one track!", show_alert=True)

    if action == "s":
        set_pending_next_map(map_args)
        popped = pop_track_session(token, cleanup_dir=True)
        await cleanup_track_session_async(popped, cleanup_dir=True)
        await safe_callback_answer(query, "✅ Saved track map for next encode!", show_alert=True)
        await edit_message(
            query,
            f"📌 **Saved Track Map for Next Encode:**\n`{' '.join(map_args)}`\n\n_(Next queued job will apply these `-map` streams automatically.)_",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
        return

    if action == "q":
        rep_info = sess.get("reply_msg_info")
        if sess.get("has_telegram_media") and rep_info:
            r_cid, r_mid = rep_info
            try:
                from bot.workers.handlers.queue import pencode

                media = await _resolve_pyro_message(client, r_cid, int(r_mid))
                if media is None:
                    return await safe_callback_answer(
                        query, "Original media message could not be fetched.", show_alert=True
                    )
                _bot.job_map_overrides[(r_cid, int(r_mid))] = list(map_args)
                queued_res = await pencode(media, None, user_id)
                is_queued = queued_res is not False and (
                    not isinstance(queued_res, bool) or (r_cid, int(r_mid)) in get_queue()
                )
                if not is_queued:
                    _bot.job_map_overrides.pop((r_cid, int(r_mid)), None)
                    await safe_callback_answer(
                        query,
                        "Could not queue encode (duplicate, unsupported file, or groupenc disabled).",
                        show_alert=True,
                    )
                    return
                popped = pop_track_session(token, cleanup_dir=True)
                await cleanup_track_session_async(popped, cleanup_dir=True)
                await safe_callback_answer(query, "✅ Queued encode with selected tracks!", show_alert=True)
                await edit_message(
                    query,
                    f"➕ **Queued Encode with Custom Map:**\n`{' '.join(map_args)}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
                return
            except Exception as exc:
                _bot.job_map_overrides.pop((r_cid, int(r_mid)), None)
                await logger(exc)
                return await safe_callback_answer(query, f"Failed to queue: {exc}", show_alert=True)

        set_pending_next_map(map_args)
        popped = pop_track_session(token, cleanup_dir=True)
        await cleanup_track_session_async(popped, cleanup_dir=True)
        await safe_callback_answer(query, "Map saved for your next /l job!", show_alert=True)
        await edit_message(
            query,
            f"📌 **Saved Track Map for Next `/l` Job:**\n`{' '.join(map_args)}`",
            buttons=[],
            force=True,
            min_interval=0.0,
        )
        return

    if action == "m":
        pop_track_session(token, cleanup_dir=False)
        await safe_callback_answer(query, "Remuxing selected tracks…")
        work_dir = sess.get("work_dir") or os.path.join("temp", f"tracks_{uuid.uuid4().hex[:8]}")
        os.makedirs(work_dir, exist_ok=True)
        try:
            disp_name = sanitize_filename(sess.get("display_name") or "remux.mkv")
            stem, ext = os.path.splitext(disp_name)
            out_ext = ext if ext.lower() in (".mkv", ".mp4", ".mov") else ".mkv"
            out_name = f"{stem}_[Tracks]{out_ext}"
            out_path = os.path.join(work_dir, out_name)

            await edit_message(
                query,
                f"✂️ **Remuxing selected tracks (`{' '.join(map_args)}`)…**",
                buttons=[],
                force=True,
                min_interval=0.0,
            )
            argv = build_remux_selected_argv(sess["src"], out_path, map_args)
            async with get_media_tool_semaphore():
                rc, _, err_txt = await run_subprocess_exec(argv, timeout=600.0)
            if rc != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
                await edit_message(
                    query,
                    f"`Remux failed: {err_txt.strip() or f'exit {rc}'}`",
                    force=True,
                    min_interval=0.0,
                )
                return

            up_msg = getattr(query, "message", None)
            if up_msg is None and chat_id and msg_id:
                up_msg = await _resolve_pyro_message(client, chat_id, int(msg_id))
            reply_target = (
                up_msg
                if (up_msg is not None and (hasattr(up_msg, "reply_video") or hasattr(up_msg, "reply_document")))
                else None
            )

            u_id = f"{chat_id}:{msg_id}"
            up = uploader(user_id or 0, u_id)
            cap = f"🎛 **Remuxed Selected Tracks** — `{out_name}`\n`{' '.join(map_args)}`"
            sent = await up.start(
                chat_id,
                out_path,
                up_msg or query,
                None,
                cap,
                reply_target,
                force_video=True,
            )
            if sent:
                if up_msg:
                    await try_delete(up_msg)
                elif hasattr(query, "delete"):
                    try:
                        await tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
                    except Exception:
                        pass
            elif not sent:
                await edit_message(
                    query,
                    f"`Upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        except Exception as exc:
            await logger(exc)
            await edit_message(query, f"`Remux failed: {exc}`", force=True, min_interval=0.0)
        finally:
            await cleanup_track_session_async(sess, cleanup_dir=False)
            shutil.rmtree(work_dir, ignore_errors=True)
        return

    await safe_callback_answer(query, "Unknown track command.", show_alert=True)


async def history_cmd(event, args, client):
    """
    View completed encode statistics ledger and cumulative space saved.
    Aliases: /history, /estats
    Arguments:
      clear / reset   Clear stored encode history (owner only)
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    cleaned = (args or "").strip().casefold()
    if cleaned in ("clear", "reset"):
        if not user_is_owner(sender_id):
            return await reply_message(event, "`Owner only!`")
        await clear_encode_history()
        return await reply_message(event, "`🗑️ Encode history ledger cleared.`")

    report = format_history_report(limit=10)
    return await reply_message(event, report)
