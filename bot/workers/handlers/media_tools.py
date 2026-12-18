"""Telegram command & callback handlers for /sample, /crftest, /trim, /split, /tracks, /history, /disk, /quiet, and /failed."""

from __future__ import annotations

import asyncio
import copy
import os
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any

from bot import ffmpeg_file, pyro, queue_lock, tele
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.utils.bot_utils import (
    atomic_write_text,
    get_filename,
    get_queue,
    hbs,
    is_url,
    sync_to_async,
    video_mimetype,
)
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.callback_protocol import extract_callback_identity, safe_callback_answer
from bot.utils.db_utils import save2db, save2db2
from bot.utils.history_utils import (
    clear_encode_history,
    format_history_records_report,
    format_history_report,
    format_history_stats_report,
    normalize_stats_window,
    render_history_chart,
)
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
from bot.utils.os_utils import (
    _dir_size_bytes,
    async_rmtree,
    clean_inactive_workspace_dirs,
    cleanup_safe_temp_files,
    file_exists,
    get_disk_guard_status,
    safe_join_under,
    safe_resolve_under,
    sanitize_filename,
)
from bot.utils.sample_utils import (
    _tokenize_cli,
    build_crf_updated_template,
    compute_split_ranges,
    format_crftest_report,
    format_estimator_report,
    format_hms,
    generate_sample_montage,
    get_effective_auto_sample_min_duration,
    get_media_tool_semaphore,
    is_http_url,
    parse_crftest_args,
    parse_crftest_est_args,
    parse_sample_args,
    parse_split_args,
    parse_trim_args,
    probe_media_details,
    run_compression_estimator,
    run_crftest,
    run_subprocess_exec,
    run_trim_clip,
)
from bot.utils.sheet_utils import (
    format_sheet_caption,
    generate_contact_sheet,
    parse_sheet_args,
    upload_contact_sheet,
)
from bot.utils.tg_gate import tg_gate
from bot.utils.time_utils import get_display_tz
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
from bot.utils.ui_utils import (
    expandable_quote,
    html_escape,
    render_progress_bar,
    ui_button,
)
from bot.workers.auto.schedule import (
    configure_encode_window,
    disable_encode_window,
    get_encode_window_status,
)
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
) -> tuple[str | None, str | None, Any, Any]:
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
        from bot.workers.handlers.settings import update_runtime_setting

        if opts.auto_action == "min":
            if opts.auto_min_duration == -1:
                update_runtime_setting("auto_sample_min_duration", None)
                eff_min = get_effective_auto_sample_min_duration()
                return await reply_message(
                    event,
                    f"**Auto-Sample minimum duration reset to default:** `{eff_min}s`",
                )
            saved_min = update_runtime_setting(
                "auto_sample_min_duration", int(opts.auto_min_duration)
            )
            return await reply_message(
                event,
                f"**Auto-Sample minimum duration set to:** `{saved_min}s`",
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
        from bot.workers.handlers.settings import update_runtime_setting

        update_runtime_setting("auto_sample", enabled)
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
            raw_t = str(text or "")
            await edit_message(status_msg, raw_t if "`" in raw_t else f"`{raw_t}`")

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
        from bot.utils.ui_utils import clamp_telegram_caption

        cap = clamp_telegram_caption(
            f"🎬 **Highlights Reel** — `{sanitize_filename(disp_name or 'video')}`\n"
            f"⏱ **Clips ({len(segments)}):** `{stamps}`\n"
            f"⚙️ **Mode:** `{mode_note}`{fallback_note}",
            1024,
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
        await edit_message(status_msg, f"`Sample failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


_ESTIMATOR_SESSIONS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_MAX_ESTIMATOR_SESSIONS = 32


def _register_estimator_session(
    chat_id: Any,
    msg_id: Any,
    user_id: Any,
    name: str,
    report_html: str = "",
) -> str:
    tok = uuid.uuid4().hex[:8]
    _ESTIMATOR_SESSIONS[tok] = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "user_id": user_id,
        "name": str(name or "video"),
        "report_html": report_html,
    }
    _ESTIMATOR_SESSIONS.move_to_end(tok)
    while len(_ESTIMATOR_SESSIONS) > _MAX_ESTIMATOR_SESSIONS:
        _ESTIMATOR_SESSIONS.popitem(last=False)
    return tok


async def crftest_cmd(event, args, client):
    """
    Test multiple CRF values on multi-point sample clips and project full file size.
    Flags / Arguments:
      [24,27,30] or -c 24,27,30   CRFs to benchmark (default 24,27,30)
      est [url|path]              What-If Compression Estimator (Fast vs 10-bit vs Active/Copy)
      -n <points>                 Sample points across video (default 3)
      -d <sec>                    Duration per point (default 5s -> 3x5s = 15s)
      -pre <preset>               Override encoder preset temporarily
    Usage:
      Reply to a video or pass a direct URL: /crftest 24,27,30  or  /crftest est
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    is_est, est_pos = parse_crftest_est_args(args)
    if is_est:
        work_dir = os.path.join("temp", f"crfest_{uuid.uuid4().hex[:10]}")
        download_obj = None
        status_msg = await reply_message(event, f"{enmoji()} `Running What-If compression estimator…`")
        try:
            src, disp_name, download_obj, reply_target = await _acquire_media_source(
                event, est_pos, client, work_dir, status_msg
            )
            if not src:
                return

            async def _status_cb(text: str):
                await edit_message(status_msg, text)

            base_tmpl = _get_active_ffmpeg_template()
            report = await run_compression_estimator(
                src,
                work_dir,
                active_template=base_tmpl,
                on_status=_status_cb,
            )
            text = format_estimator_report(report, disp_name or "video")
            tgt_chat_id = extract_chat_id(event)
            tgt_msg_id = getattr(reply_target, "id", None)
            if tgt_chat_id and tgt_msg_id:
                tok = _register_estimator_session(
                    tgt_chat_id, tgt_msg_id, sender_id, disp_name or "video", text
                )
                buttons = [
                    [
                        ui_button("▶️ Fast", data=f"crfe_{tok}_fast", style="primary"),
                        ui_button("▶️ 10-bit", data=f"crfe_{tok}_10bit", style="primary"),
                    ],
                    [
                        ui_button("⏭️ Skip", data=f"crfe_{tok}_skip", style="default"),
                        ui_button("❌ Close", data="crfd", style="danger"),
                    ],
                ]
            else:
                buttons = [[ui_button("❌ Close", data="crfd", style="danger")]]

            await edit_message(
                status_msg,
                text,
                buttons=buttons,
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
        except Exception as exc:
            await logger(exc)
            await edit_message(
                status_msg,
                f"<b>🚨 Estimator failed:</b> <code>{html_escape(str(exc)[:1000])}</code>",
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
        finally:
            if download_obj:
                try:
                    await download_obj.clean_download()
                except Exception:
                    pass
            await async_rmtree(work_dir)
        return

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
            row.append(ui_button(f"Apply CRF {crf_val}", data=f"crfa_{crf_val}", style="primary"))
            if len(row) == 3:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append([ui_button("❌ Close", data="crfd", style="danger")])

        await edit_message(
            status_msg,
            text,
            buttons=buttons,
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
    except Exception as exc:
        await logger(exc)
        await edit_message(
            status_msg,
            f"<b>🚨 CRF test failed:</b> <code>{html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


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


async def estimator_action_callback(client, query):
    """Handle one-tap queue/skip actions from `/crftest est` inline buttons."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    parts = str(data or "").split("_", 2)
    if len(parts) != 3 or parts[0] != "crfe":
        return await safe_callback_answer(query, "Invalid estimator action.", show_alert=True)
    _, tok, action = parts

    if action == "skip":
        sess = _ESTIMATOR_SESSIONS.pop(tok, None)
        await safe_callback_answer(query, "⏭️ Skipped queuing.", show_alert=False)
        target_msg = getattr(query, "message", None) or query
        if target_msg is not None:
            base_html = (sess or {}).get("report_html") or ""
            msg_html = f"{base_html}\n\n<i>⏭️ Skipped queuing.</i>" if base_html else "<i>⏭️ Skipped queuing.</i>"
            try:
                await edit_message(
                    target_msg,
                    msg_html,
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                    disable_preview=True,
                )
            except Exception:
                pass
        return

    preset_map = {"fast": "hevc720_fast", "10bit": "hevc720_10bit"}
    preset_name = preset_map.get(action)
    if not preset_name:
        return await safe_callback_answer(query, "Unknown estimator action.", show_alert=True)

    sess = _ESTIMATOR_SESSIONS.get(tok)
    if not isinstance(sess, dict):
        return await safe_callback_answer(
            query, "Estimator session expired. Run /crftest est again.", show_alert=True
        )

    chat_id = sess.get("chat_id")
    msg_id = sess.get("msg_id")
    media = None
    if chat_id and msg_id:
        try:
            tg_c = client or pyro
            media = await tg_c.get_messages(chat_id, int(msg_id))
        except Exception:
            media = None
    if media is None or getattr(media, "empty", False) is True:
        return await safe_callback_answer(
            query, "Source message unavailable. Reply again and run /crftest est.", show_alert=True
        )

    if not getattr(media, "file", None) and not getattr(media, "video", None) and not getattr(media, "document", None):
        return await safe_callback_answer(
            query, f"Use /addqueue -pre {preset_name} on link messages.", show_alert=True
        )

    from bot.workers.handlers.queue import pencode

    ok = await pencode(media, f"-pre {preset_name}", user_id or sess.get("user_id"))
    if ok is False:
        return await safe_callback_answer(
            query, f"Could not enqueue with {preset_name}.", show_alert=True
        )

    _ESTIMATOR_SESSIONS.pop(tok, None)
    await safe_callback_answer(query, f"✅ Queued with {preset_name}", show_alert=False)
    target_msg = getattr(query, "message", None) or query
    if target_msg is not None:
        base_html = sess.get("report_html") or ""
        suffix = f"<b>✅ Queued with preset:</b> <code>{html_escape(preset_name)}</code>"
        msg_html = f"{base_html}\n\n{suffix}" if base_html else suffix
        try:
            await edit_message(
                target_msg,
                msg_html,
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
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
                return await edit_message(
                    status_msg,
                    "<b>ℹ️ No chapters found in this video.</b>",
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
            lines = [f"<b>📑 Chapters ({len(chapters)}) —</b> <code>{html_escape(sanitize_filename(disp_name or 'video'))}</code>\n"]
            budget = len(lines[0]) + 1
            shown = 0
            for ch in chapters[:40]:
                row = (
                    f"<code>{ch['index']:>2}.</code> <b>{html_escape(ch['title'])}</b> "
                    f"(<code>{format_hms(ch['start'])} → {format_hms(ch['end'])}</code>)"
                )
                if shown > 0 and budget + len(row) + 1 > 3820:
                    break
                lines.append(row)
                budget += len(row) + 1
                shown += 1
            remaining = len(chapters) - shown
            if remaining > 0:
                lines.append(f"\n<i>…and {remaining} more chapters.</i>")
            return await edit_message(
                status_msg,
                "\n".join(lines),
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )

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
        await edit_message(status_msg, f"`Trim failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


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
        await edit_message(status_msg, f"`Split failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


async def _handle_tracks_rule_subcmd(event, tokens: list[str]) -> Any:
    """Handle `/tracks rule [show|on|off|reset|audio=...|sub=...|max_audio=...|drop_commentary=...|drop_pgs=...|default_audio=...|default_sub=...]`."""
    from bot.utils.track_utils import (
        default_track_policy,
        format_track_policy_html,
        get_track_policy,
        normalize_track_policy,
    )
    from bot.workers.handlers.settings import update_runtime_setting

    sender_id = _get_sender_id(event)
    pol = get_track_policy()
    if not tokens or (len(tokens) == 1 and tokens[0].lower() in ("show", "status", "view")):
        return await reply_message(event, format_track_policy_html(pol), quote=True, parse_mode="html")

    if not user_is_owner(sender_id):
        return await reply_message(
            event, "<b>🔒 Only the owner can modify track auto-selector rules.</b>", quote=True, parse_mode="html"
        )

    updated = dict(pol)
    explicit_enabled: bool | None = None
    errors_list: list[str] = []
    for tok in tokens:
        low = tok.strip().lower()
        if low in ("on", "enable", "enabled"):
            updated["enabled"] = True
            explicit_enabled = True
        elif low in ("off", "disable", "disabled"):
            updated["enabled"] = False
            explicit_enabled = False
        elif low == "reset":
            updated = default_track_policy()
            explicit_enabled = False
        elif "=" in tok:
            k_raw, v_raw = tok.split("=", 1)
            k = k_raw.strip().lower()
            v = v_raw.strip()
            v_low = v.lower()
            if k in ("audio", "audio_langs", "a"):
                updated["audio_langs"] = [] if v_low in ("all", "any", "*") else v
                if explicit_enabled is None:
                    updated["enabled"] = True
            elif k in ("sub", "subs", "sub_langs", "s"):
                updated["sub_langs"] = [] if v_low in ("all", "any", "*") else v
                if explicit_enabled is None:
                    updated["enabled"] = True
            elif k in ("max_audio", "max_audio_tracks"):
                try:
                    updated["max_audio_tracks"] = max(0, int(v))
                except ValueError:
                    errors_list.append(f"Invalid max_audio={v}")
            elif k in ("drop_commentary", "commentary"):
                updated["drop_commentary"] = v_low in ("on", "true", "1", "yes", "drop")
            elif k in ("drop_pgs", "drop_pgs_on_mp4", "pgs"):
                updated["drop_pgs_on_mp4"] = v_low in ("on", "true", "1", "yes", "drop")
            elif k in ("default_audio", "def_audio"):
                updated["default_audio_lang"] = "" if v_low in ("none", "off", "-") else v
            elif k in ("default_sub", "def_sub"):
                updated["default_sub_lang"] = "" if v_low in ("none", "off", "-") else v
            else:
                errors_list.append(f"Unknown key '{k_raw}'")
        else:
            errors_list.append(f"Unknown token '{tok}'")

    if errors_list:
        return await reply_message(
            event,
            f"<b>⚠️ Invalid <code>/tracks rule</code> args:</b> <code>{html_escape('; '.join(errors_list))}</code>\n\n"
            + format_track_policy_html(pol),
            quote=True,
            parse_mode="html",
        )

    if explicit_enabled is not None:
        updated["enabled"] = explicit_enabled
    saved_pol = update_runtime_setting("track_policy", normalize_track_policy(updated), persist=True)
    return await reply_message(
        event,
        "<b>✅ Track auto-selector rule updated.</b>\n\n" + format_track_policy_html(saved_pol),
        quote=True,
        parse_mode="html",
    )


async def tracks_cmd(event, args, client):
    """
    Inspect video/audio/subtitle streams and interactively toggle tracks to keep,
    or configure global declarative auto-selection rules (`/tracks rule ...`).
    Usage:
      Reply to a video/document or pass a direct URL: /tracks
      Configure auto rules: /tracks rule on audio=jpn,eng sub=eng max_audio=2 drop_commentary=on
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    pos = [a for a in _tokenize_cli(args or "") if a.strip()]
    if pos and pos[0].lower() in ("rule", "rules", "policy"):
        return await _handle_tracks_rule_subcmd(event, pos[1:])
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
            parse_mode="html",
            disable_preview=True,
        )
    except Exception as exc:
        await logger(exc)
        await edit_message(
            status_msg,
            f"<b>🚨 Track inspection failed:</b> <code>{html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        if not handoff_to_session:
            if download_obj:
                try:
                    await download_obj.clean_download()
                except Exception:
                    pass
            await async_rmtree(work_dir)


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
        popped = pop_track_session(token, cleanup_dir=False)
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
            parse_mode="html",
            disable_preview=True,
        )
        return

    map_args = build_map_args_from_selection(sess.get("streams") or [])
    if not map_args:
        return await safe_callback_answer(query, "Select at least one track!", show_alert=True)

    if action == "s":
        set_pending_next_map(map_args)
        popped = pop_track_session(token, cleanup_dir=False)
        await cleanup_track_session_async(popped, cleanup_dir=True)
        await safe_callback_answer(query, "✅ Saved track map for next encode!", show_alert=True)
        await edit_message(
            query,
            f"<b>📌 Saved Track Map for Next Encode:</b>\n<code>{html_escape(' '.join(map_args))}</code>\n\n<i>(Next queued job will apply these <code>-map</code> streams automatically.)</i>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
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
                popped = pop_track_session(token, cleanup_dir=False)
                await cleanup_track_session_async(popped, cleanup_dir=True)
                await safe_callback_answer(query, "✅ Queued encode with selected tracks!", show_alert=True)
                await edit_message(
                    query,
                    f"<b>➕ Queued Encode with Custom Map:</b>\n<code>{html_escape(' '.join(map_args))}</code>",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
                return
            except Exception as exc:
                _bot.job_map_overrides.pop((r_cid, int(r_mid)), None)
                await logger(exc)
                return await safe_callback_answer(query, f"Failed to queue: {exc}", show_alert=True)

        set_pending_next_map(map_args)
        popped = pop_track_session(token, cleanup_dir=False)
        await cleanup_track_session_async(popped, cleanup_dir=True)
        await safe_callback_answer(query, "Map saved for your next /l job!", show_alert=True)
        await edit_message(
            query,
            f"<b>📌 Saved Track Map for Next <code>/l</code> Job:</b>\n<code>{html_escape(' '.join(map_args))}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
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
                f"<b>✂️ Remuxing selected tracks</b> (<code>{html_escape(' '.join(map_args))}</code>)…",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
            argv = build_remux_selected_argv(sess["src"], out_path, map_args)
            async with get_media_tool_semaphore():
                rc, _, err_txt = await run_subprocess_exec(argv, timeout=600.0)
            if rc != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
                await edit_message(
                    query,
                    f"<b>🚨 Remux failed:</b> <code>{html_escape((err_txt.strip() or f'exit {rc}')[-1200:])}</code>",
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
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

            selected_streams = [st for st in (sess.get("streams") or []) if st.get("selected")]
            has_video = (
                any(str(st.get("codec_type") or "").lower() == "video" for st in selected_streams)
                if selected_streams
                else any(":v" in str(m).lower() or str(m).strip() == "0" for m in map_args)
            )
            u_id = f"{chat_id}:{msg_id}"
            up = uploader(user_id or 0, u_id)
            up.force_up_as_files = not has_video
            cap = f"🎛 **Remuxed Selected Tracks** — `{out_name}`\n`{' '.join(map_args)}`"
            sent = await up.start(
                chat_id,
                out_path,
                up_msg or query,
                None,
                cap,
                reply_target,
                force_video=has_video,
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
                    f"<b>🚨 Upload failed:</b> <code>{html_escape(up.upload_error or 'unknown error')}</code>",
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
        except Exception as exc:
            await logger(exc)
            await edit_message(
                query,
                f"<b>🚨 Remux failed:</b> <code>{html_escape(str(exc))}</code>",
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
        finally:
            await cleanup_track_session_async(sess, cleanup_dir=False)
            await async_rmtree(work_dir)
        return

    await safe_callback_answer(query, "Unknown track command.", show_alert=True)


async def history_cmd(event, args, client):
    """
    View completed encode statistics ledger, analytics breakdown, and compression charts.
    Aliases: /history, /estats
    Arguments:
      stats [7d|30d|all]   Rich compression & per-preset analytics + chart button
      chart [7d|30d|all]   Render and send dark-theme Pillow compression bar chart
      clear / reset        Clear stored encode history (owner only)
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    raw_args = (args or "").strip()
    parts = raw_args.split()
    sub = parts[0].casefold() if parts else ""
    win_arg = parts[1] if len(parts) > 1 else "all"
    if sub == "search":
        from bot.utils.history_utils import search_history
        text = search_history(" ".join(parts[1:]), user_is_owner(sender_id), extract_chat_id(event))
        return await reply_message(event, text, parse_mode="html", disable_preview=True)

    if sub in ("clear", "reset"):
        if not user_is_owner(sender_id):
            return await reply_message(event, "<b>🔒 Owner only!</b>", quote=True, parse_mode="html")
        await clear_encode_history()
        return await reply_message(event, "<b>🗑️ Encode history ledger cleared.</b>", quote=True, parse_mode="html")

    if sub in ("records", "rec", "hof"):
        html, buttons = format_history_records_report()
        return await reply_message(
            event,
            html,
            buttons=buttons,
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if sub in ("stats", "analytics", "7d", "30d"):
        win = normalize_stats_window(sub if sub in ("7d", "30d") else win_arg)
        html, buttons = format_history_stats_report(window=win)
        return await reply_message(
            event,
            html,
            buttons=buttons,
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if sub == "chart":
        win = normalize_stats_window(win_arg)
        chart_dir = safe_join_under("temp", f"hchart_{uuid.uuid4().hex[:8]}")
        chart_path = os.path.join(chart_dir, f"history_chart_{win}.png")
        try:
            await sync_to_async(render_history_chart, chart_path, win)
            chat_id = extract_chat_id(event)
            await _send_chart_photo(
                chat_id,
                chart_path,
                f"<b>📊 Encode Compression Chart ({win.upper()})</b>",
                source_msg=event,
            )
        except ValueError as exc:
            return await reply_message(event, f"<b>ℹ️ {html_escape(str(exc))}</b>", quote=True, parse_mode="html")
        except Exception as exc:
            await logger(exc)
            return await reply_message(
                event,
                f"<b>❌ Chart render failed:</b> <code>{html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )
        finally:
            await async_rmtree(chart_dir)
        return

    report = format_history_report(limit=10)
    buttons = [[
        ui_button("📈 Analytics & Chart", data="hst_w_all", style="primary"),
        ui_button("🏆 Records", data="hst_rec", style="success"),
    ]]
    return await reply_message(
        event,
        report,
        buttons=buttons,
        quote=True,
        parse_mode="html",
        disable_preview=True,
    )


async def _send_chart_photo(
    chat_id: Any,
    chart_path: str,
    caption: str,
    *,
    source_msg: Any = None,
) -> None:
    """Send a chart PNG with iterative FloodWait retry and topic/thread context preservation."""
    from pyrogram import errors as _pyro_errors

    from bot.utils.msg_utils import _extract_pyro_context_kwargs
    from bot.utils.tg_gate import normalize_parse_mode

    extra_kw: dict[str, Any] = {}
    if source_msg is not None:
        inner = getattr(source_msg, "message", None) or source_msg
        _extract_pyro_context_kwargs(inner, extra_kw)
    flood_types = (_pyro_errors.FloodWait,)
    fpw = getattr(_pyro_errors, "FloodPremiumWait", None)
    if fpw is not None:
        flood_types = (_pyro_errors.FloodWait, fpw)

    curr_attempt = 1
    max_retries = 3
    while curr_attempt <= max_retries:
        try:
            async with tg_gate.media_upload_slot():
                await pyro.send_photo(
                    chat_id=chat_id,
                    photo=chart_path,
                    caption=caption,
                    parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                    **extra_kw,
                )
            return
        except flood_types as fw:
            wait_val = float(getattr(fw, "value", 5) or 5)
            await tg_gate.record_flood_wait(wait_val, method="send_photo")
            if wait_val > 60.0 or curr_attempt >= max_retries:
                raise
            await asyncio.sleep(wait_val + 1.0)
            curr_attempt += 1


async def handle_history_stats_callback(client, query):
    """Callback handler for `hst_*` analytics timeframe tabs and chart rendering."""
    from bot.utils.tg_gate import normalize_parse_mode

    user_id, chat_id, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    raw = str(data or "").strip()
    if raw == "hst_main":
        report = format_history_report(limit=10)
        buttons = [[
            ui_button("📈 Analytics & Chart", data="hst_w_all", style="primary"),
            ui_button("🏆 Records", data="hst_rec", style="success"),
        ]]
        await safe_callback_answer(query, "Encode History")
        await edit_message(
            query,
            report,
            buttons=buttons,
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
        return

    if raw == "hst_rec":
        html, buttons = format_history_records_report()
        await safe_callback_answer(query, "Lifetime Records")
        await edit_message(
            query,
            html,
            buttons=buttons,
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
        return

    if raw.startswith("hst_w_"):
        win = normalize_stats_window(raw[len("hst_w_"):])
        html, buttons = format_history_stats_report(window=win)
        await safe_callback_answer(query, f"Showing {win.upper()} analytics")
        await edit_message(
            query,
            html,
            buttons=buttons,
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
        return

    if raw.startswith("hst_chart_"):
        win = normalize_stats_window(raw[len("hst_chart_"):])
        await safe_callback_answer(query, "Rendering chart…")
        chart_dir = safe_join_under("temp", f"hchart_{uuid.uuid4().hex[:8]}")
        chart_path = os.path.join(chart_dir, f"history_chart_{win}.png")
        try:
            await sync_to_async(render_history_chart, chart_path, win)
            await _send_chart_photo(
                chat_id,
                chart_path,
                f"<b>📊 Encode Compression Chart ({win.upper()})</b>",
                source_msg=query,
            )
        except Exception as exc:
            await logger(exc)
            try:
                await tg_gate.execute(
                    pyro.send_message,
                    chat_id,
                    f"<b>🚨 Compression chart failed:</b> <code>{html_escape(str(exc)[:400])}</code>",
                    parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                    max_retries=1,
                    raise_on_flood=False,
                )
            except Exception:
                pass
        finally:
            await async_rmtree(chart_dir)
        return

    await safe_callback_answer(query, "Unknown analytics action.")


def _has_active_encode() -> bool:
    """Return True when a Stage 2 encode or Stage 3 upload job is actively executing."""
    from bot.utils.queue_utils import is_any_stage_active

    return is_any_stage_active()


def _build_disk_view(note: str | None = None) -> tuple[str, list[list[Any]]]:
    """Render HTML disk-usage & guard panel with safe workspace cleanup buttons."""
    d = get_disk_guard_status()
    total_b = d["total_bytes"]
    used_b = d["used_bytes"]
    free_b = d["free_bytes"]
    used_pct = float(d["used_pct"])
    free_gb = float(d["free_gb"])
    min_free_gb = float(d["min_free_gb"])
    folders = d.get("folders") or {}

    if min_free_gb <= 0:
        guard_badge = "⚪ Disabled (<code>0 GB</code>)"
    elif d["ok"]:
        guard_badge = f"✅ OK (min <code>{min_free_gb:.2f} GB</code>)"
    else:
        guard_badge = f"🚨 LOW SPACE (<code>{free_gb:.2f} GB</code> &lt; <code>{min_free_gb:.2f} GB</code>)"

    bar = render_progress_bar(used_pct)
    active_flag = "🔴 Active Encode" if _has_active_encode() else "🟢 Idle"
    pf_bytes = _dir_size_bytes(os.path.join("downloads", ".prefetch"))
    pf_ready = 0
    pf_dl = 0
    try:
        from bot.workers.downloaders.dl_helpers import prefetch_manager

        pf_st = prefetch_manager.get_status()
        pf_ready = int(pf_st.get("ready_count", 0))
        pf_dl = int(pf_st.get("in_flight_count", 0))
    except Exception:
        pass
    lines = [
        "<b>💾 Workspace Disk Monitor</b>",
        f"<blockquote><code>{bar}</code> <b>{used_pct:.1f}% used</b></blockquote>",
        f"• <b>Used:</b> <code>{hbs(used_b) or '0 B'}</code> / <code>{hbs(total_b) or '0 B'}</code>",
        f"• <b>Free:</b> <code>{hbs(free_b) or '0 B'}</code> (<code>{free_gb:.2f} GB</code>)",
        f"• <b>Guard:</b> {guard_badge}",
        f"• <b>Pipeline:</b> {active_flag}",
        "",
        "<b>📁 Workspace Folders:</b>",
        f"• <code>downloads/</code>: <code>{hbs(folders.get('downloads', 0)) or '0 B'}</code>",
        f"• <code>Prefetch Staging</code> (<code>downloads/.prefetch/</code>): <code>{hbs(pf_bytes) or '0 B'}</code> (<code>{pf_ready} ready / {pf_dl} dl</code>)",
        f"• <code>encode/</code>: <code>{hbs(folders.get('encode', 0)) or '0 B'}</code>",
        f"• <code>temp/</code>: <code>{hbs(folders.get('temp', 0)) or '0 B'}</code>",
        f"• <code>thumbs/</code>: <code>{hbs(folders.get('thumbs', 0)) or '0 B'}</code>",
    ]
    if note:
        lines.extend(["", f"<i>{note}</i>"])

    buttons = [
        [
            ui_button("🧹 Clean Safe Temp", data="dsk_tmp", style="primary"),
            ui_button("🗑️ Clean Idle DL/Enc", data="dsk_dl", style="danger"),
        ],
        [
            ui_button("🔄 Refresh", data="dsk_ref", style="default"),
            ui_button("✖ Close", data="dsk_x", style="default"),
        ],
    ]
    return "\n".join(lines), buttons


async def disk_cmd(event, args, client):
    """Display workspace disk space breakdown and interactive cleanup buttons (`/disk`)."""
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)
    text, buttons = await sync_to_async(_build_disk_view)
    return await reply_message(
        event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
    )


async def disk_callback(client, query):
    """Handle `dsk_*` interactive disk cleanup and refresh actions."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    if data == "dsk_x":
        await safe_callback_answer(query, "Closed.")
        await try_delete(getattr(query, "message", None) or query)
        return

    note = None
    if data == "dsk_tmp":
        if not user_is_owner(user_id):
            return await safe_callback_answer(query, "Only the owner can clean temp files!", show_alert=True)
        max_age = 60.0 if _has_active_encode() else 0.0
        removed, reclaimed = await sync_to_async(cleanup_safe_temp_files, max_age)
        reclaimed_str = hbs(reclaimed) or "0 B"
        note = f"🧹 Cleaned <code>{removed}</code> temp item(s), reclaimed <code>{reclaimed_str}</code>."
        await safe_callback_answer(query, f"Cleaned {removed} temp item(s) ({reclaimed_str}).")
    elif data == "dsk_dl":
        if not user_is_owner(user_id):
            return await safe_callback_answer(
                query, "Only the owner can clean downloads/encode workspace!", show_alert=True
            )
        if _has_active_encode():
            return await safe_callback_answer(
                query,
                "Cannot clean downloads/encode while an encode is running! Use Clean Safe Temp instead.",
                show_alert=True,
            )
        from bot.workers.downloaders.dl_helpers import cancel_prefetch, prefetch_manager

        cancel_prefetch(force=True)
        removed, reclaimed = await sync_to_async(clean_inactive_workspace_dirs)
        prefetch_manager.prune_missing()
        reclaimed_str = hbs(reclaimed) or "0 B"
        note = f"🗑️ Cleaned <code>{removed}</code> idle workspace item(s), reclaimed <code>{reclaimed_str}</code>."
        await safe_callback_answer(query, f"Reclaimed {reclaimed_str} ({removed} items).")
    elif data == "dsk_ref":
        await safe_callback_answer(query, "Disk monitor refreshed.")
    else:
        return await safe_callback_answer(query, "Unknown disk action.", show_alert=True)

    text, buttons = await sync_to_async(_build_disk_view, note)
    await edit_message(query, text, buttons=buttons, force=True, min_interval=0.0, parse_mode="html")


def _render_quiet_status(prefix: str | None = None) -> str:
    """Format current Quiet Mode configuration and session counters in HTML."""
    q_on = bool(getattr(_bot, "quiet_mode", getattr(conf, "QUIET_MODE", False)))
    d_on = bool(getattr(_bot, "quiet_dashboard", getattr(conf, "QUIET_DASHBOARD", True)))
    st = getattr(_bot, "quiet_stats", None) or {}
    ok_cnt = int(st.get("ok") or 0)
    fail_cnt = int(st.get("failed") or 0)
    saved_b = int(st.get("saved_bytes") or 0)
    dash_msg = "Active" if st.get("dashboard_msg") is not None else "None"

    lines = []
    if prefix:
        lines.extend([prefix, ""])
    lines.extend(
        [
            "<b>🔕 Quiet Mode Configuration</b>",
            f"• <b>Quiet Mode:</b> <code>{'ON' if q_on else 'OFF'}</code>",
            f"• <b>Pinned Dashboard:</b> <code>{'ON' if d_on else 'OFF'}</code> (<code>{dash_msg}</code>)",
            f"• <b>Session Outcomes:</b> <code>{ok_cnt}</code> OK | <code>{fail_cnt}</code> Failed | Saved <code>{hbs(saved_b) or '0 B'}</code>",
            "",
            "<i>Usage: <code>/quiet on</code> | <code>/quiet off</code> | <code>/quiet dashboard on|off</code></i>",
        ]
    )
    return "\n".join(lines)


async def quiet_cmd(event, args, client):
    """Toggle or inspect Quiet Mode & 60s Pinned Dashboard (`/quiet [on|off|status|dashboard on|off]`)."""
    sender_id = _get_sender_id(event)
    if not user_is_owner(sender_id):
        return await reply_message(
            event, "<b>🔒 Only the owner can configure Quiet Mode.</b>", quote=True, parse_mode="html"
        )

    raw = (args or "").strip()
    tokens = [tok.casefold() for tok in raw.split() if tok.strip()]

    if not tokens or tokens == ["status"]:
        return await reply_message(
            event, _render_quiet_status(), quote=True, parse_mode="html", disable_preview=True
        )

    if tokens[0] in ("on", "1", "true", "enable"):
        from bot.workers.handlers.settings import update_runtime_setting

        update_runtime_setting("quiet_mode", True)
        if not isinstance(getattr(_bot, "quiet_stats", None), dict):
            _bot.quiet_stats = {
                "ok": 0,
                "failed": 0,
                "saved_bytes": 0,
                "started_at": None,
                "dashboard_msg": None,
                "last_dash_edit": 0.0,
                "last_milestone_total": 0,
            }
        return await reply_message(
            event,
            _render_quiet_status(
                "<b>🔕 Quiet Mode enabled.</b> Per-file progress cards are suppressed; a single pinned dashboard &amp; batch digest will summarize finished jobs."
            ),
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if tokens[0] in ("off", "0", "false", "disable"):
        from bot.workers.handlers.settings import update_runtime_setting

        update_runtime_setting("quiet_mode", False)
        return await reply_message(
            event,
            _render_quiet_status("<b>🔔 Quiet Mode disabled.</b> Full per-file progress cards restored."),
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if tokens[0] in ("dashboard", "dash") and len(tokens) >= 2:
        from bot.workers.handlers.settings import update_runtime_setting

        sub = tokens[1]
        if sub in ("on", "1", "true", "enable"):
            update_runtime_setting("quiet_dashboard", True)
            return await reply_message(
                event,
                _render_quiet_status("<b>📌 Quiet Pinned Dashboard enabled.</b>"),
                quote=True,
                parse_mode="html",
                disable_preview=True,
            )
        if sub in ("off", "0", "false", "disable"):
            update_runtime_setting("quiet_dashboard", False)
            return await reply_message(
                event,
                _render_quiet_status(
                    "<b>📌 Quiet Pinned Dashboard disabled.</b> Batch digest will still post when queue completes."
                ),
                quote=True,
                parse_mode="html",
                disable_preview=True,
            )

    return await reply_message(
        event,
        "<b>❓ Invalid <code>/quiet</code> arguments.</b>\n"
        "Use <code>/quiet</code>, <code>/quiet on</code>, <code>/quiet off</code>, or <code>/quiet dashboard on|off</code>.",
        quote=True,
        parse_mode="html",
        disable_preview=True,
    )


def _format_failed_ts(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=get_display_tz()).strftime("%Y-%m-%d %I:%M %p")
    except Exception:
        return "-"


_FAIL_CAT_ICONS = {
    "TRANSIENT_NET": "🌐",
    "OOM": "🧠",
    "STALL": "⏱",
    "CODEC_CONFIG": "⚙️",
    "CORRUPT_MEDIA": "💥",
    "UPLOAD_REJECTED": "🚫",
}


def _failed_item_category(item: dict[str, Any]) -> tuple[str, bool]:
    cat = str(item.get("category") or "").strip().upper()
    if cat and "is_transient" in item:
        return cat, bool(item.get("is_transient"))
    from bot.workers.auto.transcode import classify_failure_category

    return classify_failure_category(
        str(item.get("reason") or ""),
        str(item.get("err_type") or ""),
    )


async def _requeue_failed_jobs(*, only_transient: bool = False) -> tuple[int, int, int]:
    """Re-insert retryable failed job snapshots back into `_bot.queue` and save DB."""
    from bot.workers.auto.transcode import persist_failed_jobs
    from bot.workers.handlers.queue import sync_active_queue_uids

    requeued = 0
    already = 0
    unretryable = 0

    async with queue_lock:
        queue = get_queue()
        failed_list = getattr(_bot, "failed_jobs", None)
        if not isinstance(failed_list, list) or not failed_list:
            return 0, 0, 0

        from bot.workers.handlers.queue import _insert_queue_item_with_priority

        remaining = []
        for item in failed_list:
            _, is_trans = _failed_item_category(item)
            if only_transient and not is_trans:
                remaining.append(item)
                continue
            qid = item.get("queue_id")
            entry = item.get("job_entry")
            if qid is not None and isinstance(entry, (list, tuple)) and len(entry) >= 3:
                if qid in queue:
                    already += 1
                    remaining.append(item)
                else:
                    qmeta = item.get("queue_meta")
                    pri_val = 1
                    if isinstance(qmeta, dict) and qmeta:
                        _bot.queue_meta[qid] = copy.deepcopy(qmeta)
                        pri_val = int(qmeta.get("priority", 1) or 1)
                    _insert_queue_item_with_priority(
                        queue,
                        qid,
                        [entry[0], entry[1], copy.deepcopy(entry[2])],
                        pri_val,
                        _bot.queue_meta,
                    )
                    requeued += 1
            else:
                unretryable += 1
                remaining.append(item)
        failed_list[:] = remaining
        sync_active_queue_uids()
        if requeued > 0:
            from bot.utils.queue_utils import bump_queue_version

            bump_queue_version()

    if requeued > 0:
        await save2db()
        persist_failed_jobs()

    return requeued, already, unretryable


def _clear_failed_jobs(*, only_permanent: bool = False) -> int:
    """Clear all or only permanent failed job records and persist."""
    from bot.workers.auto.transcode import persist_failed_jobs

    fl = getattr(_bot, "failed_jobs", None)
    if not isinstance(fl, list) or not fl:
        return 0
    if not only_permanent:
        cleared = len(fl)
        fl.clear()
    else:
        kept = []
        cleared = 0
        for item in fl:
            _, is_trans = _failed_item_category(item)
            if is_trans:
                kept.append(item)
            else:
                cleared += 1
        fl[:] = kept
    if cleared > 0:
        persist_failed_jobs()
    return cleared


def _build_failed_view(note: str | None = None) -> tuple[str, list[list[Any]]]:
    """Format recorded failed jobs in HTML with category tags and smart Retry/Clear actions."""
    jobs = list(getattr(_bot, "failed_jobs", []) or [])
    total = len(jobs)
    retryable_all = 0
    retryable_trans = 0
    permanent_cnt = 0
    for item in jobs:
        _, is_trans = _failed_item_category(item)
        is_ret = (
            item.get("queue_id") is not None
            and isinstance(item.get("job_entry"), (list, tuple))
            and len(item.get("job_entry")) >= 3
        )
        if is_ret:
            retryable_all += 1
            if is_trans:
                retryable_trans += 1
        if not is_trans:
            permanent_cnt += 1

    lines = [
        f"<b>🚨 Failed Jobs</b> (<code>{total}</code> recorded · "
        f"transient: <code>{retryable_trans}</code> · permanent: <code>{permanent_cnt}</code>)"
    ]
    if not jobs:
        lines.append("\n<i>No failed jobs recorded.</i>")
    else:
        shown = list(reversed(jobs[-10:]))
        budget = 3500 - (len(note) + 8 if note else 0)
        used_plain = len(f"🚨 Failed Jobs ({total} recorded)") + 96
        entry_blocks: list[list[str]] = []
        for idx, item in enumerate(shown, 1):
            raw_name = str(item.get("name") or "unknown").strip() or "unknown"
            if len(raw_name) > 72:
                raw_name = raw_name[:71] + "…"
            cat, is_trans = _failed_item_category(item)
            cat_icon = _FAIL_CAT_ICONS.get(cat, "⚠️")
            raw_ts = _format_failed_ts(item.get("timestamp"))
            retry_tag = "🔁 Retryable" if isinstance(item.get("job_entry"), (list, tuple)) else "⚠️ No snapshot"
            raw_reason = str(item.get("reason") or "Unknown error").strip() or "Unknown error"
            if len(raw_reason) > 160:
                raw_reason = raw_reason[:159] + "…"

            entry_plain = (
                len(f"{idx}. {raw_name}")
                + len(f"   • {cat_icon} {cat} | {retry_tag} | {raw_ts}")
                + len(raw_reason)
                + 4
            )
            if entry_blocks and (used_plain + entry_plain) > budget:
                break
            used_plain += entry_plain
            entry_blocks.append(
                [
                    (
                        f"<b>{idx}.</b> <code>{html_escape(raw_name)}</code>\n"
                        f"   • {cat_icon} <code>{html_escape(cat)}</code> | {retry_tag} | <code>{html_escape(raw_ts)}</code>"
                    ),
                    expandable_quote(raw_reason),
                ]
            )

        if total > len(entry_blocks):
            lines.append(f"<i>Showing newest {len(entry_blocks)} of {total} entries:</i>")
        lines.append("")
        for blk in entry_blocks:
            lines.extend(blk)

    if note:
        lines.extend(["", f"<i>{note}</i>"])

    buttons: list[list[Any]] = []
    retry_row = []
    if retryable_trans > 0:
        retry_row.append(
            ui_button(f"🔁 Retry Transient ({retryable_trans})", data="fail_retry_trans", style="success")
        )
    if retryable_all > 0:
        retry_row.append(ui_button("🔁 Retry All", data="fail_all", style="primary"))
    if retry_row:
        buttons.append(retry_row)

    clear_row = []
    if permanent_cnt > 0:
        clear_row.append(
            ui_button(f"🗑 Clear Permanent ({permanent_cnt})", data="fail_clr_perm", style="danger")
        )
    if jobs:
        clear_row.append(ui_button("🧹 Clear All", data="fail_clr", style="danger"))
    if clear_row:
        buttons.append(clear_row)

    buttons.append(
        [
            ui_button("🔄 Refresh", data="fail_list", style="default"),
            ui_button("✖ Close", data="fail_x", style="default"),
        ]
    )
    return "\n".join(lines), buttons


async def failed_cmd(event, args, client):
    """Inspect, retry, or clear failed encode jobs (`/failed [retry [transient]|clear [permanent]]`)."""
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    tokens = [t.strip().casefold() for t in str(args or "").split() if t.strip()]
    sub = tokens[0] if tokens else ""
    sub2 = tokens[1] if len(tokens) > 1 else ""
    if sub in ("quarantine", "replay"):
        if not user_is_owner(sender_id):
            return await try_delete(event)
        from bot.utils.quarantine_utils import command, panel

        if sub == "quarantine" and sub2 != "clear":
            text, buttons = await panel(
                int(sub2) if sub2.isdecimal() and len(sub2) < 8 else 1
            )
            return await reply_message(event, text, buttons=buttons, parse_mode="html")
        return await reply_message(event, html_escape(await command(tokens)), parse_mode="html")
    if sub in ("clear", "reset"):
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can clear failed jobs.</b>", quote=True, parse_mode="html"
            )
        only_perm = sub2 in ("perm", "permanent")
        cleared = _clear_failed_jobs(only_permanent=only_perm)
        scope_lbl = "permanent " if only_perm else ""
        return await reply_message(
            event,
            f"<b>🧹 Cleared <code>{cleared}</code> {scope_lbl}failed job(s).</b>",
            quote=True,
            parse_mode="html",
        )

    note = None
    if sub in ("retry", "retryall"):
        if not user_is_owner(sender_id):
            return await reply_message(
                event, "<b>🔒 Only the owner can retry failed jobs.</b>", quote=True, parse_mode="html"
            )
        only_trans = sub2 in ("trans", "transient")
        requeued, already, unretryable = await _requeue_failed_jobs(only_transient=only_trans)
        scope_lbl = "transient " if only_trans else ""
        note = (
            f"🔁 Re-queued <code>{requeued}</code> {scope_lbl}job(s)"
            f" (already queued: <code>{already}</code>, no snapshot: <code>{unretryable}</code>)."
        )

    text, buttons = _build_failed_view(note=note)
    return await reply_message(
        event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
    )


async def failed_callback(client, query):
    """Handle `fail_*` callbacks for failed-job listing, retry, and clearing."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    if data == "fail_x":
        await safe_callback_answer(query, "Closed.")
        await try_delete(getattr(query, "message", None) or query)
        return

    note = None
    if data in ("fail_all", "fail_retry_trans"):
        if not user_is_owner(user_id):
            return await safe_callback_answer(
                query, "Only the owner can retry failed jobs!", show_alert=True
            )
        only_trans = data == "fail_retry_trans"
        requeued, already, unretryable = await _requeue_failed_jobs(only_transient=only_trans)
        scope_lbl = "transient " if only_trans else ""
        note = (
            f"🔁 Re-queued <code>{requeued}</code> {scope_lbl}job(s)"
            f" (already queued: <code>{already}</code>, no snapshot: <code>{unretryable}</code>)."
        )
        await safe_callback_answer(query, f"Re-queued {requeued} {scope_lbl}job(s).")
    elif data in ("fail_clr", "fail_clr_perm"):
        if not user_is_owner(user_id):
            return await safe_callback_answer(
                query, "Only the owner can clear failed jobs!", show_alert=True
            )
        only_perm = data == "fail_clr_perm"
        cleared = _clear_failed_jobs(only_permanent=only_perm)
        scope_lbl = "permanent " if only_perm else ""
        note = f"🧹 Cleared <code>{cleared}</code> {scope_lbl}failed job record(s)."
        await safe_callback_answer(query, f"Cleared {cleared} {scope_lbl}record(s).")
    elif data == "fail_list":
        await safe_callback_answer(query, "Failed jobs refreshed.")
    else:
        return await safe_callback_answer(query, "Unknown failed-jobs action.", show_alert=True)

    text, buttons = _build_failed_view(note=note)
    await edit_message(query, text, buttons=buttons, force=True, min_interval=0.0, parse_mode="html")


def _format_window_status_html(prefix: str | None = None) -> str:
    st = get_encode_window_status()
    win = st.get("window")
    lines = []
    if prefix:
        lines.extend([prefix, ""])
    lines.append("<b>🕒 Cairo Encode Window Scheduler</b>")
    lines.append(
        f"• <b>Current Time (<code>{html_escape(st['timezone'])}</code>):</b> "
        f"<code>{html_escape(st['now_12h'])}</code> (<code>{html_escape(st['now_24h'])}</code>)"
    )
    if win:
        state_badge = "🟢 Open (Encoding Allowed)" if win.get("active") else "🌙 Closed (Pipeline Paused)"
        lines.append(
            f"• <b>Window:</b> <code>{html_escape(win['start'])}–{html_escape(win['end'])}</code> "
            f"(<code>{html_escape(win['start_12h'])} – {html_escape(win['end_12h'])}</code>)"
        )
        lines.append(f"• <b>State:</b> {state_badge}")
    else:
        lines.append("• <b>Window:</b> ⚪ Disabled (24/7 encoding active)")
    lines.extend(
        [
            "",
            "<i>Usage: <code>/window HH:MM-HH:MM</code> (24h Cairo) | <code>/window off</code> | <code>/window status</code></i>",
        ]
    )
    return "\n".join(lines)


async def window_cmd(event, args, client):
    """
    Configure recurring Cairo-time automatic encode window (`/window HH:MM-HH:MM | off | status`).
    Example: `/window 01:00-09:00` or `/window 23:00-07:00` (overnight).
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    raw = (args or "").strip()
    low = raw.casefold()
    if not raw or low == "status":
        return await reply_message(
            event, _format_window_status_html(), quote=True, parse_mode="html", disable_preview=True
        )

    if not user_is_owner(sender_id):
        return await reply_message(
            event, "<b>🔒 Only the owner can modify the encode window.</b>", quote=True, parse_mode="html"
        )

    if low in ("off", "disable", "clear", "reset"):
        disable_encode_window()
        return await reply_message(
            event,
            _format_window_status_html("<b>🛑 Encode window disabled.</b> 24/7 encoding restored."),
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    try:
        win = configure_encode_window(raw)
    except ValueError as exc:
        return await reply_message(
            event,
            f"<b>🚨 Invalid window specification:</b> <code>{html_escape(str(exc))}</code>",
            quote=True,
            parse_mode="html",
        )

    badge = "open now" if win.get("active") else f"paused until {win['start_12h']}"
    return await reply_message(
        event,
        _format_window_status_html(
            f"<b>✅ Scheduled daily encode window</b> (<code>{html_escape(badge)}</code>)."
        ),
        quote=True,
        parse_mode="html",
        disable_preview=True,
    )


async def sheet_cmd(event, args, client):
    """
    Generate a tiled contact sheet grid with video metadata header (`/sheet [RxC] [-doc] [-auto on|off|status]`).
    Examples:
      `/sheet` (default 4x4 JPEG photo)
      `/sheet 3x3 -doc` (lossless PNG document)
      `/sheet -auto on|off|status` (owner toggle post-encode contact sheet)
    """
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        opts, pos = parse_sheet_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    if opts.auto_action is not None:
        if not user_is_owner(sender_id):
            return await reply_message(event, "<b>🔒 Only the owner can toggle auto-sheet.</b>", quote=True, parse_mode="html")
        if opts.auto_action == "status":
            cur = bool(getattr(_bot, "auto_sheet", getattr(conf, "AUTO_SHEET", False)))
            return await reply_message(
                event,
                f"<b>🖼 Auto Contact Sheet after encode:</b> <code>{'ON' if cur else 'OFF'}</code>",
                quote=True,
                parse_mode="html",
            )
        enabled = opts.auto_action == "on"
        from bot.workers.handlers.settings import update_runtime_setting

        update_runtime_setting("auto_sheet", enabled)
        return await reply_message(
            event,
            f"<b>🖼 Auto Contact Sheet after encode turned</b> <code>{'ON' if enabled else 'OFF'}</code>.",
            quote=True,
            parse_mode="html",
        )

    work_dir = os.path.join("temp", f"sheet_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Generating {opts.rows}x{opts.cols} contact sheet…`")
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        out_path, meta = await generate_contact_sheet(
            src,
            work_dir,
            opts,
            display_name=disp_name,
        )
        cap_html = format_sheet_caption(disp_name or "video", opts, meta)
        sheet_spoiler = bool(getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False)))
        await upload_contact_sheet(
            extract_chat_id(event),
            out_path,
            cap_html,
            reply_to_msg=reply_target,
            as_doc=opts.as_doc,
            has_spoiler=sheet_spoiler,
        )
        await try_delete(status_msg)
    except Exception as exc:
        await logger(exc)
        await edit_message(
            status_msg,
            f"<b>🚨 Sheet generation failed:</b> <code>{html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


async def diff_cmd(event, args, client=None):
    """Display the Before → After technical diff of the last (or Nth recent) completed encode (`/diff [N]`)."""
    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    raw = str(args or "").strip()
    recent = getattr(_bot, "recent_encode_diffs", None)
    if raw.isdigit() and isinstance(recent, list) and recent:
        idx = int(raw)
        if 1 <= idx <= len(recent):
            card = recent[-idx]
            return await reply_message(event, card, quote=True, parse_mode="html", disable_preview=True)
        return await reply_message(
            event,
            f"<b>ℹ️ Choose a recent diff index between <code>1</code> and <code>{len(recent)}</code>.</b>",
            quote=True,
            parse_mode="html",
        )

    last_diff = getattr(_bot, "last_encode_diff", None)
    if not last_diff:
        return await reply_message(
            event,
            "<b>🔍 Encode Diff</b>\n\n<i>No completed encode diff recorded in this session yet.</i>",
            quote=True,
            parse_mode="html",
        )
    return await reply_message(event, str(last_diff), quote=True, parse_mode="html", disable_preview=True)


async def digest_cmd(event, args, client=None):
    """Configure or trigger the Cairo daily 24h compression & health digest (`/digest [HH:MM|off|now]`)."""
    from bot.workers.auto.schedule import (
        build_daily_digest_html,
        configure_daily_digest,
        disable_daily_digest,
        get_daily_digest_status,
    )

    sender_id = _get_sender_id(event)
    if not user_is_owner(sender_id):
        return await reply_message(
            event, "<b>🔒 Only the owner can configure the daily digest.</b>", quote=True, parse_mode="html"
        )

    tok = str(args or "").strip()
    low = tok.lower()
    if not tok or low == "status":
        st = get_daily_digest_status()
        if st["enabled"]:
            msg = (
                "<b>🗞 Daily Cairo Digest</b>\n"
                f"• <b>Status:</b> <code>🟢 Scheduled</code>\n"
                f"• <b>Time:</b> <code>{html_escape(st['time_24h'])}</code> "
                f"(<code>{html_escape(st['time_12h'])}</code> · <code>{html_escape(st['timezone'])}</code>)\n\n"
                "<i>Usage: <code>/digest HH:MM</code> | <code>/digest now</code> | <code>/digest off</code></i>"
            )
        else:
            msg = (
                "<b>🗞 Daily Cairo Digest</b>\n"
                "• <b>Status:</b> <code>🔴 Disabled</code>\n\n"
                "<i>Schedule with <code>/digest 09:00</code> (24h Cairo time) or run <code>/digest now</code>.</i>"
            )
        return await reply_message(event, msg, quote=True, parse_mode="html")

    if low == "now":
        html = await sync_to_async(build_daily_digest_html)
        return await reply_message(event, html, quote=True, parse_mode="html", disable_preview=True)

    if low in ("off", "disable", "none", "stop"):
        disable_daily_digest(persist=True)
        return await reply_message(
            event,
            "<b>🗞 Daily Cairo Digest disabled.</b>",
            quote=True,
            parse_mode="html",
        )

    try:
        st = configure_daily_digest(tok, persist=True)
    except ValueError as exc:
        return await reply_message(
            event,
            f"<b>⚠️ Invalid time:</b> <code>{html_escape(str(exc))}</code>\n"
            "<i>Example: <code>/digest 09:00</code> or <code>/digest 22:30</code></i>",
            quote=True,
            parse_mode="html",
        )
    return await reply_message(
        event,
        f"<b>🗞 Daily Cairo Digest Scheduled</b>\n"
        f"• <b>Daily at:</b> <code>{html_escape(st['time_24h'])}</code> "
        f"(<code>{html_escape(st['time_12h'])}</code> · <code>{html_escape(st['timezone'])}</code>)\n"
        f"<i>Use <code>/digest now</code> to preview immediately or <code>/digest off</code> to disable.</i>",
        quote=True,
        parse_mode="html",
    )


# ======================================================================
# Stage 3 Pro Media Studio: /norm, /hardsub, and /compare
# ======================================================================


async def _download_pyro_doc_to_path(
    client: Any,
    pyro_msg: Any,
    dst_path: str,
) -> str | None:
    """Download a small Telegram document (e.g. `.srt`/`.ass`) with iterative FloodWait retries."""
    import asyncio as _asyncio

    from bot import pyro_errors as _pe

    cli = client or pyro
    curr_attempt = 1
    max_retries = 3
    while curr_attempt <= max_retries:
        try:
            async with tg_gate.media_download_slot():
                res = await cli.download_media(pyro_msg, file_name=dst_path)
            return str(res) if res and os.path.isfile(str(res)) else None
        except _pe.FloodWait as exc:
            wait_val = float(getattr(exc, "value", 5) or 5)
            await tg_gate.record_flood_wait(wait_val, method="download_media")
            if wait_val > 60.0 or curr_attempt >= max_retries:
                raise
            await _asyncio.sleep(wait_val + 1)
            curr_attempt += 1
    return None


async def _send_studio_document(
    client: Any,
    chat_id: Any,
    doc_path: str,
    caption_html: str,
    *,
    reply_to_msg: Any = None,
) -> Any:
    """Upload a lossless PNG/document via Pyrogram media plane with iterative FloodWait retries."""
    import asyncio as _asyncio

    from bot import pyro_errors as _pe
    from bot.utils.tg_gate import normalize_parse_mode

    cli = client or pyro
    try:
        from wzgram.types import ReplyParameters
    except ImportError:
        try:
            from pyrogram.types import ReplyParameters
        except ImportError:
            ReplyParameters = None

    send_kw: dict[str, Any] = {
        "caption": caption_html,
        "parse_mode": normalize_parse_mode("html", is_pyrogram=True),
    }
    mid = getattr(reply_to_msg, "id", None)
    if ReplyParameters is not None and isinstance(mid, int) and not isinstance(mid, bool) and mid < 2_147_483_647:
        send_kw["reply_parameters"] = ReplyParameters(message_id=mid)
    thread_id = getattr(reply_to_msg, "message_thread_id", None) if reply_to_msg is not None else None
    if isinstance(thread_id, int) and not isinstance(thread_id, bool):
        send_kw["message_thread_id"] = thread_id

    curr_attempt = 1
    max_retries = 3
    while curr_attempt <= max_retries:
        try:
            async with tg_gate.media_upload_slot():
                return await cli.send_document(chat_id=chat_id, document=doc_path, **send_kw)
        except _pe.FloodWait as exc:
            wait_val = float(getattr(exc, "value", 5) or 5)
            await tg_gate.record_flood_wait(wait_val, method="send_document")
            if wait_val > 60.0 or curr_attempt >= max_retries:
                raise
            await _asyncio.sleep(wait_val + 1)
            curr_attempt += 1
    return None


async def norm_cmd(event, args, client):
    """
    Fast EBU R128 2-pass linear audio loudness normalization with video stream-copy (`/norm`).
    Flags:
      -i <LUFS>    Target integrated loudness (default -16)
      -tp <dBTP>   Target true peak (default -1.5)
      -lra <LU>    Target loudness range (default 11)
      -c <codec>   Audio codec: aac (default), opus, ac3, flac
      -b <rate>    Audio bitrate (default 192k for aac, 128k for opus)
      -stereo      Downmix to stereo (2ch)
    Usage:
      Reply to a video or pass a direct URL: /norm [-c opus] [-i -16]
    """
    from bot.utils.audio_utils import (
        format_loudness_report_html,
        normalize_audio_remux,
        parse_norm_args,
    )

    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        opts, pos = parse_norm_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    work_dir = os.path.join("temp", f"norm_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Preparing EBU R128 2-pass loudness normalization…`")
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        async def _status_cb(text: str):
            await edit_message(status_msg, f"🔊 `{text}`")

        out_path, stats = await normalize_audio_remux(
            src,
            work_dir,
            opts,
            output_name=disp_name,
            on_status=_status_cb,
        )
        out_sz = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
        cap = format_loudness_report_html(os.path.basename(out_path), stats, opts, out_size=out_sz)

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
            parse_mode="html",
        )
        if not up.is_cancelled:
            if sent:
                await try_delete(status_msg)
            else:
                await edit_message(
                    status_msg,
                    f"`Normalized upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        else:
            await edit_message(status_msg, "`Normalized upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`Loudness normalization failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


async def hardsub_cmd(event, args, client):
    """
    Burn embedded or external `.srt`/`.ass` subtitles into a video (`/hardsub [idx|lang]`).
    Supports:
      • Reply to a video: `/hardsub`, `/hardsub 0`, `/hardsub ar`, `/hardsub eng -q 22`
      • Reply to an external `.srt`/`.ass`/`.ssa`/`.vtt` file first to stage it, then reply `/hardsub` to the video
      • Or pass an owner local `.srt`/`.ass` path alongside a replied video
    Flags:
      -q <crf>        CRF quality (default 23)
      -pre <preset>   x264/x265 preset (default veryfast)
      -c <codec>      libx264 (default) or libx265
    """
    from bot.utils.sub_utils import (
        format_hardsub_caption_html,
        is_external_subtitle_file,
        parse_hardsub_args,
        pop_pending_hardsub_file,
        run_standalone_hardsub,
        set_pending_hardsub_file,
    )

    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    try:
        opts, pos = parse_hardsub_args(args)
    except ValueError as err:
        return await reply_message(event, f"`Invalid argument: {err}`")

    chat_id = extract_chat_id(event)
    pyro_client = client or pyro
    rep_event = await event.get_reply_message() if getattr(event, "is_reply", False) else None
    pyro_rep = await _resolve_pyro_message(pyro_client, chat_id, getattr(rep_event, "id", None)) if rep_event else None

    # Check if user replied directly to an external subtitle document (.srt/.ass/.ssa/.vtt)
    rep_doc = getattr(pyro_rep, "document", None) if pyro_rep is not None else None
    rep_doc_name = getattr(rep_doc, "file_name", "") or "" if rep_doc is not None else ""
    if rep_doc is not None and is_external_subtitle_file(rep_doc_name):
        sub_stage_dir = os.path.join("temp", f"sub_stage_{uuid.uuid4().hex[:10]}")
        os.makedirs(sub_stage_dir, exist_ok=True)
        safe_sub_name = sanitize_filename(rep_doc_name)
        saved_sub = await _download_pyro_doc_to_path(
            pyro_client, pyro_rep, os.path.join(sub_stage_dir, safe_sub_name)
        )
        if not saved_sub:
            await async_rmtree(sub_stage_dir)
            return await reply_message(event, "`Failed to download replied subtitle file.`")

        # If no video URL/path was passed alongside, stage it for the next video reply
        if not pos:
            set_pending_hardsub_file(
                sender_id,
                chat_id,
                saved_sub,
                display_name=safe_sub_name,
                owned_dir=sub_stage_dir,
            )
            return await reply_message(
                event,
                f"<b>📝 Subtitle Staged:</b> <code>{html_escape(safe_sub_name)}</code>\n"
                f"<i>Now reply <code>/hardsub</code> to the target video within 15 minutes to burn it in.</i>",
                quote=True,
                parse_mode="html",
            )

        # User supplied both a replied subtitle AND a positional video URL/path: burn immediately!
        work_dir = os.path.join("temp", f"hardsub_{uuid.uuid4().hex[:10]}")
        download_obj = None
        status_msg = None
        try:
            status_msg = await reply_message(event, f"{enmoji()} `Preparing external subtitle burn-in…`")
            src, disp_name, download_obj, reply_target = await _acquire_media_source(
                event, pos, client, work_dir, status_msg
            )
            if not src:
                return

            async def _status_cb(text: str):
                await edit_message(status_msg, f"📝 `{text}`")

            out_path, sub_meta = await run_standalone_hardsub(
                src,
                work_dir,
                opts,
                external_sub_path=saved_sub,
                output_name=disp_name,
                on_status=_status_cb,
            )
            out_sz = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
            cap = format_hardsub_caption_html(os.path.basename(out_path), sub_meta, opts, out_size=out_sz)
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
                parse_mode="html",
            )
            if not up.is_cancelled and sent:
                await try_delete(status_msg)
            elif not up.is_cancelled:
                await edit_message(status_msg, f"`Hardsub upload failed: {up.upload_error or 'unknown'}`", force=True, min_interval=0.0)
            else:
                await edit_message(status_msg, "`Hardsub upload cancelled.`", force=True, min_interval=0.0)
        except Exception as exc:
            await logger(exc)
            if status_msg:
                await edit_message(status_msg, f"`Hardsub failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
        finally:
            if download_obj:
                try:
                    await download_obj.clean_download()
                except Exception:
                    pass
            await async_rmtree(work_dir)
            await async_rmtree(sub_stage_dir)
        return

    # Check if positional arg is an owner local external subtitle file (when replying to a video)
    ext_sub_path: str | None = None
    ext_sub_owned_dir: str | None = None
    video_pos = list(pos)
    if video_pos and is_external_subtitle_file(video_pos[0]) and user_is_owner(sender_id):
        try:
            resolved_sub = safe_resolve_under(".", video_pos[0])
            if os.path.isfile(str(resolved_sub)):
                ext_sub_path = str(resolved_sub)
                video_pos = video_pos[1:]
        except ValueError:
            pass

    work_dir = os.path.join("temp", f"hardsub_{uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await reply_message(event, f"{enmoji()} `Preparing subtitle burn-in…`")
    try:
        src, disp_name, download_obj, reply_target = await _acquire_media_source(
            event, video_pos, client, work_dir, status_msg
        )
        if not src:
            return

        # Pop any staged external subtitle only after source acquisition succeeds so failures do not discard it.
        if ext_sub_path is None and opts.selector is None:
            staged = pop_pending_hardsub_file(sender_id, chat_id)
            if staged:
                ext_sub_path = staged["path"]
                ext_sub_owned_dir = staged.get("dir")

        async def _status_cb(text: str):
            await edit_message(status_msg, f"📝 `{text}`")

        out_path, sub_meta = await run_standalone_hardsub(
            src,
            work_dir,
            opts,
            external_sub_path=ext_sub_path,
            output_name=disp_name,
            on_status=_status_cb,
        )
        out_sz = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
        cap = format_hardsub_caption_html(os.path.basename(out_path), sub_meta, opts, out_size=out_sz)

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
            parse_mode="html",
        )
        if not up.is_cancelled:
            if sent:
                await try_delete(status_msg)
            else:
                await edit_message(
                    status_msg,
                    f"`Hardsub upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        else:
            await edit_message(status_msg, "`Hardsub upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await logger(exc)
        await edit_message(status_msg, f"`Hardsub failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)
        if ext_sub_owned_dir:
            await async_rmtree(ext_sub_owned_dir)


def _msg_to_compare_spec(msg_obj: Any, fallback_name: str = "source.mkv") -> Any:
    """Validate a resolved Telegram message for `/compare`, returning `('msg'|'url', ...)` or `None`."""
    if msg_obj is None:
        return None
    if getattr(msg_obj, "video", None):
        return ("msg", msg_obj, fallback_name or get_filename(msg_obj) or "source.mkv")
    doc = getattr(msg_obj, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        fname = getattr(doc, "file_name", "") or ""
        if (
            not mime
            or mime in video_mimetype
            or fname.lower().endswith((".mkv", ".mp4", ".webm", ".mov", ".avi", ".ts", ".m4v"))
        ):
            return ("msg", msg_obj, fallback_name or get_filename(msg_obj) or "source.mkv")
        return None
    txt = getattr(msg_obj, "text", None) or getattr(msg_obj, "caption", None) or ""
    if isinstance(txt, str) and txt.strip():
        for tok in txt.strip().split():
            if is_http_url(tok):
                return ("url", tok, fallback_name or os.path.basename(tok.split("?")[0]) or "source.mkv")
    return None


async def _download_compare_media(
    pyro_msg: Any,
    sender_id: Any,
    chat_id: Any,
    status_msg: Any,
    dest_dir: str,
    label: str,
) -> tuple[str | None, str | None, Any]:
    """Download a Telegram video/document for `/compare` into `dest_dir`."""
    os.makedirs(dest_dir, exist_ok=True)
    fname = get_filename(pyro_msg) or f"{label}.mkv"
    safe_name = sanitize_filename(fname)
    dl_obj = downloader(
        sender=sender_id or 0,
        _id=f"{chat_id}:{getattr(status_msg, 'id', 0)}",
        uri=None,
        folder=dest_dir.rstrip("/") + "/",
    )
    downloaded = await dl_obj.start(safe_name, 0, pyro_msg, status_msg)
    if dl_obj.is_cancelled or dl_obj.download_error or not downloaded:
        await report_failed_download(dl_obj, status_msg, safe_name, sender_id)
        return None, None, dl_obj
    return dl_obj.path or safe_join_under(dest_dir, safe_name), safe_name, dl_obj


async def compare_cmd(event, args, client):
    """
    Objective (SSIM + PSNR + auto libvmaf) & 2x2 zoomed 1:1 crop visual comparison (`/compare`).
    Workflows:
      1. Reply `/compare` to any bot-encoded video (auto-matches recorded/cached source)
      2. Reply `/compare` to Source video (pins it), then reply `/compare` to Encoded video
      3. Reply to Encoded video with `/compare <src_msg_id|url|path>`, or pass two paths/IDs: `/compare <src> <enc>`
    """
    from bot.utils.compare_utils import (
        format_compare_caption_html,
        lookup_compare_source,
        pop_pending_compare_source,
        run_quality_comparison,
        set_pending_compare_source,
    )

    sender_id = _get_sender_id(event)
    if not user_is_allowed(sender_id):
        return await try_delete(event)

    chat_id = extract_chat_id(event)
    pyro_client = client or pyro
    tokens = _tokenize_cli(args)
    rep_event = await event.get_reply_message() if getattr(event, "is_reply", False) else None
    pyro_rep = await _resolve_pyro_message(pyro_client, chat_id, getattr(rep_event, "id", None)) if rep_event else None

    src_spec: Any = None  # ("path", path, name) | ("msg", pyro_msg) | ("url", url, name)
    enc_spec: Any = None

    def _resolve_token_spec(tok: str) -> Any:
        if is_http_url(tok):
            return ("url", tok, os.path.basename(tok.split("?")[0]) or "remote.mkv")
        if tok.isdigit():
            return ("msgid", int(tok), None)
        if user_is_owner(sender_id):
            try:
                rp = safe_resolve_under(".", tok)
                if os.path.isfile(str(rp)):
                    return ("path", str(rp), os.path.basename(str(rp)))
            except ValueError:
                pass
        return None

    # Case 1: Two explicit arguments `/compare <src> <enc>`
    if len(tokens) >= 2:
        src_spec = _resolve_token_spec(tokens[0])
        enc_spec = _resolve_token_spec(tokens[1])
    # Case 2: Replied message + 1 explicit argument (arg = source, reply = encoded)
    elif pyro_rep is not None and len(tokens) == 1:
        src_spec = _resolve_token_spec(tokens[0])
        enc_spec = _msg_to_compare_spec(pyro_rep, get_filename(pyro_rep) or "encoded.mkv")
    # Case 3: Replied message only -> auto-compare against recorded/cached source, or 2-step pin
    elif pyro_rep is not None:
        if not getattr(pyro_rep, "video", None) and not getattr(pyro_rep, "document", None):
            return await reply_message(event, "`Reply to a video/document message to run /compare.`")
        rep_mid = getattr(pyro_rep, "id", None)
        auto_src = lookup_compare_source(chat_id, rep_mid)
        if auto_src is not None:
            cached_p = auto_src.get("src_path")
            cached_uri = auto_src.get("src_uri")
            if cached_p and os.path.isfile(cached_p):
                src_spec = ("path", cached_p, auto_src.get("src_name") or os.path.basename(cached_p))
            elif cached_uri and is_http_url(str(cached_uri)):
                uri_str = str(cached_uri)
                src_spec = (
                    "url",
                    uri_str,
                    auto_src.get("src_name") or os.path.basename(uri_str.split("?")[0]) or "source.mkv",
                )
            elif auto_src.get("src_chat_id") and auto_src.get("src_msg_id"):
                src_msg = await _resolve_pyro_message(pyro_client, auto_src["src_chat_id"], auto_src["src_msg_id"])
                if src_msg is not None:
                    src_spec = _msg_to_compare_spec(
                        src_msg, auto_src.get("src_name") or get_filename(src_msg) or "source.mkv"
                    )
            enc_spec = ("msg", pyro_rep, auto_src.get("enc_name") or get_filename(pyro_rep) or "encoded.mkv")
            if src_spec is None:
                return await reply_message(
                    event,
                    "<b>⚠️ Recorded source video is no longer available</b> (deleted or expired).\n"
                    "<i>Pass an explicit source instead: <code>/compare &lt;src_msg_id|url|path&gt;</code></i>",
                    quote=True,
                    parse_mode="html",
                )

        if src_spec is None:
            pending = pop_pending_compare_source(sender_id, chat_id)
            if pending is not None and pending.get("msg_id") != rep_mid:
                if pending.get("local_path") and os.path.isfile(pending["local_path"]):
                    src_spec = ("path", pending["local_path"], pending.get("display_name") or "source.mkv")
                else:
                    p_msg = await _resolve_pyro_message(pyro_client, pending["chat_id"], pending["msg_id"])
                    if p_msg is not None:
                        src_spec = _msg_to_compare_spec(
                            p_msg, pending.get("display_name") or get_filename(p_msg) or "source.mkv"
                        )
                enc_spec = ("msg", pyro_rep, get_filename(pyro_rep) or "encoded.mkv")
            else:
                disp = get_filename(pyro_rep) or "source.mkv"
                set_pending_compare_source(sender_id, chat_id, rep_mid, display_name=disp)
                return await reply_message(
                    event,
                    f"<b>📌 Source Video Pinned:</b> <code>{html_escape(disp[:120])}</code>\n"
                    f"<i>Now reply <code>/compare</code> to the Encoded video within 15 minutes to run SSIM/PSNR/VMAF + 2×2 visual comparison.</i>",
                    quote=True,
                    parse_mode="html",
                )
    else:
        return await reply_message(
            event,
            "<b>🔬 /compare Usage</b>\n"
            "• Reply <code>/compare</code> to a bot-encoded video (auto-compares with source)\n"
            "• Or reply <code>/compare</code> to Source, then reply <code>/compare</code> to Encoded\n"
            "• Or pass two message IDs / paths: <code>/compare &lt;src&gt; &lt;enc&gt;</code>",
            quote=True,
            parse_mode="html",
        )

    if src_spec is None or enc_spec is None:
        return await reply_message(
            event,
            "<b>⚠️ Could not resolve both Source and Encoded media for /compare.</b>",
            quote=True,
            parse_mode="html",
        )

    work_dir = os.path.join("temp", f"compare_{uuid.uuid4().hex[:10]}")
    dl_objs: list[Any] = []
    status_msg = await reply_message(event, f"{enmoji()} `Preparing 3×4s SSIM/PSNR/VMAF + 2×2 visual comparison…`")
    try:
        async def _materialize(spec, label: str) -> tuple[str | None, str | None]:
            kind, val, disp = spec
            if kind in ("path", "url"):
                return str(val), str(disp or os.path.basename(str(val)))
            msg_obj = val
            if kind == "msgid":
                msg_obj = await _resolve_pyro_message(pyro_client, chat_id, val)
                if msg_obj is None:
                    await edit_message(status_msg, f"`Could not fetch message #{val} for {label}.`", force=True, min_interval=0.0)
                    return None, None
                resolved_spec = _msg_to_compare_spec(msg_obj, f"{label}.mkv")
                if resolved_spec is None:
                    await edit_message(
                        status_msg,
                        f"`Message #{val} for {label} has no downloadable video/document or HTTP URL.`",
                        force=True,
                        min_interval=0.0,
                    )
                    return None, None
                if resolved_spec[0] == "url":
                    return str(resolved_spec[1]), str(resolved_spec[2])
                msg_obj = resolved_spec[1]
            path_out, name_out, dl_o = await _download_compare_media(
                msg_obj, sender_id, chat_id, status_msg, os.path.join(work_dir, label), label
            )
            if dl_o is not None:
                dl_objs.append(dl_o)
            return path_out, name_out

        src_path, src_name = await _materialize(src_spec, "src")
        if not src_path:
            return
        enc_path, enc_name = await _materialize(enc_spec, "enc")
        if not enc_path:
            return

        async def _status_cb(text: str):
            await edit_message(status_msg, f"🔬 `{text}`")

        result = await run_quality_comparison(
            src_path,
            enc_path,
            work_dir,
            src_name=src_name,
            enc_name=enc_name,
            on_status=_status_cb,
        )
        cap_html = format_compare_caption_html(result)
        png_path = result.get("png_path")
        reply_target = await _get_pyro_reply_target(event, pyro_client, rep_event)
        if png_path and os.path.isfile(png_path):
            await _send_studio_document(
                pyro_client,
                chat_id,
                png_path,
                cap_html,
                reply_to_msg=reply_target,
            )
            await try_delete(status_msg)
        else:
            await edit_message(
                status_msg,
                cap_html,
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
    except Exception as exc:
        await logger(exc)
        await edit_message(
            status_msg,
            f"<b>🚨 Comparison failed:</b> <code>{html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        for dl_o in dl_objs:
            try:
                await dl_o.clean_download()
            except Exception:
                pass
        await async_rmtree(work_dir)


async def qplan_cmd(event, args, client=None):
    from bot.utils.queue_intel import forecast

    if not user_is_allowed(_get_sender_id(event)):
        return await try_delete(event)
    tokens = (args or "").casefold().split()
    detail = "detail" in tokens
    if detail:
        tokens.remove("detail")
    raw = " ".join(tokens) or "50"
    if raw != "all" and (not raw.isdecimal() or len(raw) > 8 or int(raw) < 1):
        return await reply_message(
            event, "Usage: /qplan [positive limit or all] [detail]"
        )
    async with queue_lock:
        keys = list(get_queue())
        if raw != "all":
            keys = keys[: int(raw)]
        rows = [
            dict(_bot.queue_meta.get(k) or {}, name=get_queue()[k][0]) for k in keys
        ]
    return await reply_message(
        event,
        html_escape(
            forecast(rows, (_bot.encode_history or {}).get("records", []), _bot, detail)
        ),
        parse_mode="html",
    )


_ab_choices = OrderedDict()


def parse_abtest(args):
    tokens = (args or "").split()
    options = {}
    for flag, key, low, high in (("--dur", "duration", 10, 60), ("--at", "at", 5, 90)):
        if flag in tokens:
            i = tokens.index(flag)
            if (
                i + 1 >= len(tokens)
                or not tokens[i + 1].isdecimal()
                or not low <= int(tokens[i + 1]) <= high
            ):
                raise ValueError(f"{flag} requires {low}–{high}")
            options[key] = int(tokens[i + 1])
            del tokens[i : i + 2]
    slot = None
    if len(tokens) > 2 and tokens[-1].lstrip("#").isdecimal():
        slot = tokens.pop().lstrip("#")
    if not 2 <= len(tokens) <= 4 or any(p.startswith("--") for p in tokens):
        raise ValueError(
            "Usage: /abtest presetA presetB [C] [D] [#slot] [--dur 10-60] [--at 5-90]"
        )
    return tokens, slot, options


def comparison_buttons(presets):
    import time

    buttons = []
    for preset in presets:
        token = uuid.uuid4().hex[:16]
        _ab_choices[token] = (time.monotonic() + 600, preset["name"], preset["command"])
        while len(_ab_choices) > 64:
            _ab_choices.popitem(last=False)
        buttons.append(ui_button("Use " + preset["name"], data="flex_ab_" + token))
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]


async def flex_callback(client, query):
    import time

    from bot.utils.preset_utils import activate_preset, get_preset
    from bot.utils.quarantine_utils import panel_action

    user, _, _, data = extract_callback_identity(query)
    if not user_is_owner(user):
        return await safe_callback_answer(query, "Owner only!", show_alert=True)
    if data.startswith("flex_ab_"):
        choice = _ab_choices.pop(data.removeprefix("flex_ab_"), None)
        if not choice or choice[0] < time.monotonic():
            return await safe_callback_answer(
                query, "Expired comparison. Run /abtest again.", show_alert=True
            )
        _, name, command = choice
        if name == "current":
            if _get_active_ffmpeg_template() != command:
                return await safe_callback_answer(
                    query,
                    "Active template changed. Run /abtest again.",
                    show_alert=True,
                )
        else:
            if (get_preset(name) or {}).get("command") != command:
                return await safe_callback_answer(
                    query, "Preset changed. Run /abtest again.", show_alert=True
                )
            await activate_preset(name)
        return await safe_callback_answer(query, f"Active preset · {name}")
    try:
        toast, (text, buttons) = await panel_action(data)
    except (ValueError, KeyError):
        return await safe_callback_answer(
            query, "Refresh /failed quarantine", show_alert=True
        )
    await safe_callback_answer(query, toast)
    return await edit_message(
        query, text, buttons=buttons, force=True, min_interval=0.0, parse_mode="html"
    )


async def abtest_cmd(event, args, client):
    """Compare existing presets without admitting work to the encode queue."""
    import tempfile

    from bot.utils.media_sampling import compare_presets
    from bot.utils.preset_utils import get_preset
    from bot.utils.queue_utils import is_any_stage_active, resolve_source_msg_id

    sender = _get_sender_id(event)
    if not user_is_allowed(sender):
        return await try_delete(event)
    try:
        parts, slot, options = parse_abtest(args)
    except ValueError as exc:
        return await reply_message(event, str(exc))
    presets = [
        {"name": "current", "command": _get_active_ffmpeg_template()}
        if p.lower() == "current"
        else get_preset(p)
        for p in parts
    ]
    if not all(presets):
        return await reply_message(event, "Unknown preset. Check /preset.")
    if slot is not None:
        if not user_is_owner(sender):
            return await try_delete(event)
        if not slot.isdecimal() or len(slot) > 8 or int(slot) >= len(get_queue()):
            return await reply_message(event, "Unknown queue slot.")
        chat, mid = list(get_queue())[int(slot)]
        source = await _resolve_pyro_message(client, chat, resolve_source_msg_id(mid))
    else:
        source = (
            await _get_pyro_reply_target(event, client, await event.get_reply_message())
            if getattr(event, "is_reply", False)
            else None
        )
    if not source or not (
        getattr(source, "video", None) or getattr(source, "document", None)
    ):
        return await reply_message(event, "Reply to a video or video document.")
    if (
        is_any_stage_active()
        or getattr(_bot, "abtest_active", False)
        or _bot.draining
        or "maintenance" in _bot.paused
    ):
        return await reply_message(
            event, "Worker busy or draining. Try again when idle."
        )
    _bot.abtest_active = True
    try:
        async with asyncio.timeout(300):
            with tempfile.TemporaryDirectory() as tmp:
                status = await reply_message(event, "Comparing presets…")
                dl = downloader(
                    sender=sender,
                    _id=f"{extract_chat_id(event)}:{status.id}",
                    uri=None,
                    folder=tmp + "/",
                )
                if not await dl.start("source.mkv", 0, source, status):
                    return await reply_message(
                        event, "Unable to download comparison source."
                    )
                result = await compare_presets(dl.path, presets, Path(tmp), **options)
                return await reply_message(
                    event,
                    "<pre>" + html_escape(result) + "</pre>",
                    parse_mode="html",
                    buttons=comparison_buttons(presets),
                )
    except TimeoutError:
        return await reply_message(event, "Preset test exceeded five minutes.")
    except (ValueError, TypeError, RuntimeError, OSError) as exc:
        await logger(exc)
        return await reply_message(
            event, "Comparison failed. Check the media and preset compatibility."
        )
    finally:
        _bot.abtest_active = False
