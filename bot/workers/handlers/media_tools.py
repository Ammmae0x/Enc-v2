"""Telegram command & callback handlers for /sample, /crftest, /trim, /split, /tracks, /history, /disk, /quiet, and /failed."""

from __future__ import annotations

from bot.utils.file_io import file_io
import asyncio
import copy
import hashlib
import os
import secrets
import time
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
    separate_media_volumes,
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

from .media_trim import (
    _get_active_ffmpeg_template,
    _register_estimator_session,
    apply_crftest_callback,
    crftest_cmd,
    dismiss_crftest_callback,
    estimator_action_callback,
    sample_cmd,
    split_cmd,
    trim_cmd,
)
from .media_streams import (
    _download_pyro_doc_to_path,
    _handle_tracks_rule_subcmd,
    _send_studio_document,
    hardsub_cmd,
    norm_cmd,
    tracks_callback,
    tracks_cmd,
)
from .media_visuals import (
    _download_compare_media,
    _msg_to_compare_spec,
    _send_chart_photo,
    abtest_cmd,
    compare_cmd,
    comparison_buttons,
    diff_cmd,
    flex_callback,
    parse_abtest,
    probe_cmd,
    qplan_cmd,
    sheet_cmd,
)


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
    await file_io(os.makedirs, work_dir, exist_ok=True)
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

    async def download_url(url, reply_target):
        from urllib.parse import urlsplit

        from bot.web.intake import APIError, resolve_and_validate_public_http_url

        try:
            clean_url = await resolve_and_validate_public_http_url(url, fail_closed_on_dns_error=True)
        except (APIError, ValueError):
            if status_msg:
                await edit_message(status_msg, "Media URL rejected.", force=True, min_interval=0.0)
            return None, None, None, reply_target
        name = sanitize_filename(os.path.basename(urlsplit(clean_url).path), default="remote_video.mp4")
        dl_obj = downloader(
            sender=sender_id or 0,
            _id=f"{chat_id}:{getattr(status_msg, 'id', 0)}",
            uri=clean_url,
            folder=work_dir.rstrip("/") + "/",
        )
        downloaded = await dl_obj.start(name, 0, pyro_msg or event, status_msg)
        if dl_obj.is_cancelled or dl_obj.download_error or not downloaded:
            await report_failed_download(dl_obj, status_msg, dl_obj.file_name or name, sender_id)
            return None, None, dl_obj, reply_target
        return dl_obj.path, dl_obj.file_name or name, dl_obj, reply_target

    # 1. Explicit positional URL or owner-accessible workspace file path
    if positional_tokens:
        candidate = positional_tokens[0].strip()
        if is_http_url(candidate):
            reply_target = await _get_pyro_reply_target(event, pyro_client, rep_event)
            return await download_url(candidate, reply_target)

        if user_is_owner(sender_id):
            try:
                resolved = safe_resolve_under(".", candidate)
                if await file_io(os.path.isfile, str(resolved)):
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
        parts = pyro_msg.text.strip().split(maxsplit=1)
        if parts and is_http_url(parts[0]):
            return await download_url(parts[0], pyro_msg)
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


_ESTIMATOR_SESSIONS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_MAX_ESTIMATOR_SESSIONS = 32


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
    if str(getattr(event, "text", "")).startswith("/stats"):
        raw_args = f"stats {raw_args}"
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
    volumes = separate_media_volumes()
    guard_label = "Workspace Guard" if volumes else "Guard"
    lines = [
        "<b>💾 Workspace Disk Monitor</b>",
        f"<blockquote><code>{bar}</code> <b>{used_pct:.1f}% used</b></blockquote>",
        f"• <b>Used:</b> <code>{hbs(used_b) or '0 B'}</code> / <code>{hbs(total_b) or '0 B'}</code>",
        f"• <b>Free:</b> <code>{hbs(free_b) or '0 B'}</code> (<code>{free_gb:.2f} GB</code>)",
        f"• <b>{guard_label}:</b> {guard_badge}",
        f"• <b>Pipeline:</b> {active_flag}",
        "",
        "<b>📁 Workspace Folders:</b>",
        f"• <code>downloads/</code>: <code>{hbs(folders.get('downloads', 0)) or '0 B'}</code>",
        f"• <code>Prefetch Staging</code> (<code>downloads/.prefetch/</code>): <code>{hbs(pf_bytes) or '0 B'}</code> (<code>{pf_ready} ready / {pf_dl} dl</code>)",
        f"• <code>encode/</code>: <code>{hbs(folders.get('encode', 0)) or '0 B'}</code>",
        f"• <code>temp/</code>: <code>{hbs(folders.get('temp', 0)) or '0 B'}</code>",
        f"• <code>thumbs/</code>: <code>{hbs(folders.get('thumbs', 0)) or '0 B'}</code>",
    ]
    if volumes:
        lines.extend(["", "<b>Separate storage volumes:</b>"])
        for volume in volumes:
            lines.append(
                f"• <b>{volume['name']}:</b> <code>{volume['free_bytes'] / (1024 ** 3):.2f} GiB free</code>"
                f" / <code>{volume['limit_bytes'] / (1024 ** 3):.2f} GiB total</code> ({volume['pct']:.1f}% used)"
            )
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
        from bot.workers.handlers.settings import persist_setting

        await persist_setting("quiet_mode", True)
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
        from bot.workers.handlers.settings import persist_setting

        await persist_setting("quiet_mode", False)
        return await reply_message(
            event,
            _render_quiet_status("<b>🔔 Quiet Mode disabled.</b> Full per-file progress cards restored."),
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if tokens[0] in ("dashboard", "dash") and len(tokens) >= 2:
        from bot.workers.handlers.settings import persist_setting

        sub = tokens[1]
        if sub in ("on", "1", "true", "enable"):
            await persist_setting("quiet_dashboard", True)
            return await reply_message(
                event,
                _render_quiet_status("<b>📌 Quiet Pinned Dashboard enabled.</b>"),
                quote=True,
                parse_mode="html",
                disable_preview=True,
            )
        if sub in ("off", "0", "false", "disable"):
            await persist_setting("quiet_dashboard", False)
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
    "AUTH_OR_POLICY": "🔒",
    "PERMANENT_SOURCE_GONE": "⛔",
}


def _failed_item_category(item: dict[str, Any]) -> tuple[str, bool]:
    from bot.workers.auto.transcode import classify_failure_category
    from bot.workers.auto.transcode_retry import (
        _NON_RETRYABLE_RECOVERY,
        _failed_record_is_transient,
        failure_playbook,
        is_source_access_blocked,
    )

    if is_source_access_blocked(item):
        return "AUTH_OR_POLICY", False
    cat = str(item.get("category") or "").strip().upper()
    if cat and "is_transient" in item:
        is_trans = bool(item.get("is_transient"))
    else:
        cat, is_trans = classify_failure_category(
            str(item.get("reason") or ""),
            str(item.get("err_type") or ""),
        )
    is_trans = _failed_record_is_transient(item, is_trans)
    recovery = failure_playbook(item)["recovery_category"]
    if recovery in _NON_RETRYABLE_RECOVERY:
        is_trans = False
        # Keep useful encoder/input error labels; source download records
        # must not display stale network categories for authorization/gone.
        if str(item.get("err_type") or "").upper() == "DOWNLOAD":
            cat = recovery.upper()
    return cat, is_trans


class QueueRetryError(RuntimeError):
    """Retried jobs could not be persisted."""


async def _requeue_failed_jobs(*, only_transient: bool = False, selected=None, revision=None, batch_ids=None, batch_plan=None) -> tuple[int, int, int]:
    """Re-insert retryable failed job snapshots back into `_bot.queue` and save DB."""
    from bot.utils.queue_utils import (
        QUEUE_SAVE_ERROR, QueueSnapshot, RetrySettlementUnconfirmed, bump_queue_version,
    )
    from bot import batch_lock, config_lock
    from bot.utils.batch_utils import retry_needs_batch_selection
    from bot.utils.db_utils import save2db_queue_and_batches
    from bot.workers.handlers.queue import sync_active_queue_uids
    from bot.workers.auto.transcode_retry import is_source_access_blocked

    requeued = 0
    already = 0
    unretryable = 0

    async with queue_lock, batch_lock, config_lock:
        queue = get_queue()
        failed_list = getattr(_bot, "failed_jobs", None)
        if selected is not None:
            from bot.workers.handlers.queue_bulk import QueueRevisionConflict
            failed_list = [r for r in failed_list or () if id(r) in selected and _failed_item_category(r)[1]]
            if _bot.queue_version != revision or len(failed_list) != len(selected):
                raise QueueRevisionConflict("Failures changed")
        if not isinstance(failed_list, list) or not failed_list:
            return 0, 0, 0

        from bot.workers.handlers.queue import _get_item_priority, _insert_queue_item_with_priority

        seen_uids: set[str] = set()
        for existing_qid in queue:
            em = _bot.queue_meta.get(existing_qid)
            if isinstance(em, dict):
                uid = str(em.get("file_unique_id") or "").strip()
                if uid:
                    seen_uids.add(uid)

        from bot.utils.queue_utils import get_protected_qids

        protected_qids = get_protected_qids()
        before = QueueSnapshot(batches=batch_plan is not None)
        restored_batch = False
        retried_ids = set()
        retried_qids = []
        for item in failed_list:
            _, is_trans = _failed_item_category(item)
            if only_transient and not is_trans:
                continue
            qid = item.get("queue_id")
            if batch_ids is not None and qid not in batch_ids:
                continue
            if is_source_access_blocked(item):
                unretryable += 1
                continue
            entry = item.get("job_entry")
            if qid is not None and isinstance(entry, (list, tuple)) and len(entry) >= 3:
                qmeta = item.get("queue_meta")
                uid = str(qmeta.get("file_unique_id") or "").strip() if isinstance(qmeta, dict) else ""
                is_force_dup = isinstance(qmeta, dict) and qmeta.get("force_dup") is True
                if qid in queue or qid in protected_qids or (uid and uid in seen_uids and not is_force_dup):
                    already += 1
                elif retry_needs_batch_selection(qid, entry) and not (batch_plan and batch_plan[0] == qid):
                    unretryable += 1
                else:
                    if batch_plan and batch_plan[0] == qid:
                        _, torrent, selections = batch_plan
                        _bot.batch_queue[qid] = [torrent, dict.fromkeys(selections, 1)]
                        restored_batch = True
                    pri_val = 1
                    if isinstance(qmeta, dict) and qmeta:
                        from bot.utils.web_subs import retry_metadata
                        meta_copy = copy.deepcopy(qmeta)
                        meta = (
                            await asyncio.to_thread(retry_metadata, meta_copy)
                            if meta_copy.get("web_subtitle")
                            else retry_metadata(meta_copy)
                        )
                        for stale_key in ("retry", "skip", "retry_crf", "target_size", "target_size_bytes"):
                            meta.pop(stale_key, None)
                        if meta:
                            _bot.queue_meta[qid] = meta
                            pri_val = _get_item_priority(_bot.queue_meta, qid)
                    _insert_queue_item_with_priority(
                        queue,
                        qid,
                        [entry[0], entry[1], copy.deepcopy(entry[2])],
                        pri_val,
                        _bot.queue_meta,
                    )
                    if uid:
                        seen_uids.add(uid)
                    requeued += 1
                    retried_ids.add(id(item))
                    retried_qids.append(qid)
            else:
                unretryable += 1
        if requeued:
            save = save2db_queue_and_batches if restored_batch else save2db
            try:
                saved = await before.persist_retry(save, retried_ids)
            except RetrySettlementUnconfirmed as exc:
                raise QueueRetryError(str(exc)) from exc
            if not saved:
                raise QueueRetryError(QUEUE_SAVE_ERROR)
            from bot.workers.auto import transcode as _tc_retry

            for rqid in retried_qids:
                _tc_retry._job_attempts.pop(rqid, None)
            sync_active_queue_uids()
            bump_queue_version()

    return requeued, already, unretryable


class FailedClearConflict(RuntimeError):
    """The reviewed failure records have changed, so nothing may be cleared."""


_FAILED_CLEAR_CONFIRMATIONS = {}
_FAILED_CLEAR_TTL = 90.0
_FAILED_CLEAR_MAX = 16


def _failed_clear_snapshot(only_permanent):
    """Compact, process-local identity of the exact selected failure records."""
    jobs = getattr(_bot, "failed_jobs", None)
    digest = hashlib.sha256(str(id(jobs)).encode("ascii"))
    count = 0
    for item in jobs or ():
        if only_permanent and _failed_item_category(item)[1]:
            continue
        count += 1
        # Object identity detects replacement; the bounded scalar witness also
        # distinguishes a newly recorded failure if an allocator reuses an ID.
        witness = [id(item)]
        if isinstance(item, dict):
            witness.extend([
                id(item.get("job_entry")), item.get("queue_id"),
                item.get("timestamp"), item.get("err_type"), item.get("reason"),
            ])
        digest.update(repr(witness).encode("utf-8", "backslashreplace"))
        digest.update(b"\0")
    return count, digest.hexdigest()


def _issue_failed_clear_confirmation(identity, only_permanent):
    now = time.monotonic()
    for key, row in list(_FAILED_CLEAR_CONFIRMATIONS.items()):
        if row[0] == identity or row[3] <= now:
            _FAILED_CLEAR_CONFIRMATIONS.pop(key, None)
    snapshot = _failed_clear_snapshot(only_permanent)
    if not snapshot[0]:
        return None, 0
    while len(_FAILED_CLEAR_CONFIRMATIONS) >= _FAILED_CLEAR_MAX:
        _FAILED_CLEAR_CONFIRMATIONS.pop(next(iter(_FAILED_CLEAR_CONFIRMATIONS)))
    token = secrets.token_hex(8)
    _FAILED_CLEAR_CONFIRMATIONS[token] = (identity, only_permanent, snapshot, now + _FAILED_CLEAR_TTL)
    return token, snapshot[0]


def _take_failed_clear_confirmation(identity, token):
    row = _FAILED_CLEAR_CONFIRMATIONS.get(token)
    if row is None or row[0] != identity:
        return None
    _FAILED_CLEAR_CONFIRMATIONS.pop(token, None)
    if row[3] <= time.monotonic():
        return None
    return row[1], row[2]


async def _clear_failed_jobs(*, only_permanent: bool = False, expected_snapshot=None) -> int:
    from bot import config_lock
    from bot.utils.backup_utils import change_config_locked

    async with config_lock:
        if expected_snapshot is not None and _failed_clear_snapshot(only_permanent) != expected_snapshot:
            raise FailedClearConflict("Failure records changed. Nothing was cleared.")
        jobs = _bot.failed_jobs
        previous = list(jobs or [])
        try:
            return await change_config_locked("failed_jobs", _clear_failed_locked, only_permanent)
        except BaseException:
            if isinstance(jobs, list):
                jobs[:] = previous
            raise


def _clear_failed_locked(only_permanent):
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
    if cleared > 0 and persist_failed_jobs() is False:
        raise RuntimeError("Failed job persistence failed")
    return cleared


def _build_failed_view(note: str | None = None) -> tuple[str, list[list[Any]]]:
    """Format recorded failed jobs in HTML with category tags and smart Retry/Clear actions."""
    from bot.utils.batch_utils import retry_needs_batch_selection
    from bot.workers.auto.transcode_retry import is_source_access_blocked

    jobs = list(getattr(_bot, "failed_jobs", []) or [])
    total = len(jobs)
    retryable_all = 0
    retryable_trans = 0
    transient_cnt = 0
    permanent_cnt = 0
    blocked_source_cnt = 0
    missing_source_cnt = 0
    for item in jobs:
        cat, is_trans = _failed_item_category(item)
        source_blocked = is_source_access_blocked(item)
        if source_blocked:
            blocked_source_cnt += 1
        elif cat == "PERMANENT_SOURCE_GONE":
            missing_source_cnt += 1
        is_ret = (
            not source_blocked
            and item.get("queue_id") is not None
            and isinstance(item.get("job_entry"), (list, tuple))
            and len(item.get("job_entry")) >= 3
            and not retry_needs_batch_selection(item["queue_id"], item["job_entry"])
        )
        if is_ret:
            retryable_all += 1
            if is_trans:
                retryable_trans += 1
        if is_trans:
            transient_cnt += 1
        else:
            permanent_cnt += 1

    lines = [
        f"<b>🚨 Failed Jobs</b> (<code>{total}</code> recorded · "
        f"transient: <code>{transient_cnt}</code> · permanent: <code>{permanent_cnt}</code>)"
    ]
    retry_status = ""
    if retryable_trans != transient_cnt:
        retry_status = (
            f"Transient eligible to retry: {retryable_trans} of {transient_cnt}. "
            "Other transient records remain stored."
        )
        lines.append(f"<i>{retry_status}</i>")
    if blocked_source_cnt:
        lines.append(
            f"<i>Source access/policy blocked: {blocked_source_cnt}. "
            "Snapshots kept; add an authorized public replacement or local file.</i>"
        )
    if missing_source_cnt:
        lines.append(f"<i>Unavailable source: {missing_source_cnt}. Restore the source before manual retry.</i>")
    if not jobs:
        lines.append("\n<i>No failed jobs recorded.</i>")
    else:
        shown = list(reversed(jobs[-10:]))
        budget = 3500 - (len(note) + 8 if note else 0)
        used_plain = len(f"🚨 Failed Jobs ({total} recorded)") + 96 + (128 if blocked_source_cnt else 0) + (104 if missing_source_cnt else 0) + (len(retry_status) + 1 if retry_status else 0)
        entry_blocks: list[list[str]] = []
        for idx, item in enumerate(shown, 1):
            raw_name = str(item.get("name") or "unknown").strip() or "unknown"
            if len(raw_name) > 72:
                raw_name = raw_name[:71] + "…"
            cat, is_trans = _failed_item_category(item)
            cat_icon = _FAIL_CAT_ICONS.get(cat, "⚠️")
            raw_ts = _format_failed_ts(item.get("timestamp"))
            entry = item.get("job_entry")
            if item.get("queue_id") is None or not isinstance(entry, (list, tuple)) or len(entry) < 3:
                retry_tag = "⚠️ No snapshot"
            elif is_source_access_blocked(item):
                retry_tag = "🔒 Source access blocked; record kept"
            elif retry_needs_batch_selection(item.get("queue_id"), entry):
                retry_tag = "⚠️ Re-add torrent to select files"
            elif cat == "AUTH_OR_POLICY":
                retry_tag = "🔒 Check access/policy before manual retry"
            elif cat == "PERMANENT_SOURCE_GONE":
                retry_tag = "⛔ Source unavailable; snapshot kept"
            elif is_trans:
                retry_tag = "🔁 Retryable"
            else:
                retry_tag = "⚠️ Manual retry"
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
        label = "🔁 Retry Eligible (manual)" if blocked_source_cnt else ("🔁 Retry All (manual)" if missing_source_cnt else "🔁 Retry All")
        retry_row.append(ui_button(label, data="fail_all", style="primary"))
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
        cleared = await _clear_failed_jobs(only_permanent=only_perm)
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
        try:
            requeued, already, unretryable = await _requeue_failed_jobs(only_transient=only_trans)
        except QueueRetryError as exc:
            return await reply_message(event, str(exc), quote=True)
        scope_lbl = "transient " if only_trans else ""
        note = (
            f"🔁 Re-queued <code>{requeued}</code> {scope_lbl}job(s)"
            f" (already queued: <code>{already}</code>, not retryable: <code>{unretryable}</code>)."
        )

    text, buttons = _build_failed_view(note=note)
    return await reply_message(
        event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
    )


async def failed_callback(client, query):
    """Handle `fail_*` callbacks for failed-job listing, retry, and clearing."""
    user_id, chat_id, message_id, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    if data == "fail_x":
        await safe_callback_answer(query, "Closed.")
        await try_delete(getattr(query, "message", None) or query)
        return

    note = None
    if data in ("fail_all", "fail_retry_trans") or data.startswith("fail_batch_"):
        if not user_is_owner(user_id):
            return await safe_callback_answer(
                query, "Only the owner can retry failed jobs!", show_alert=True
            )
        only_trans = data == "fail_retry_trans"
        batch_ids = batch_plan = None
        if data.startswith("fail_batch_"):
            from bot.utils import batch_digest

            batch_token = data.removeprefix("fail_batch_")
            batch_ids, batch_plan = batch_digest.retry_payload(batch_token)
            if batch_ids is None:
                return await safe_callback_answer(query, "Batch retry expired. Open /failed.", show_alert=True)
        try:
            requeued, already, unretryable = await _requeue_failed_jobs(
                only_transient=only_trans, batch_ids=batch_ids, batch_plan=batch_plan,
            )
        except QueueRetryError as exc:
            return await safe_callback_answer(query, str(exc), show_alert=True)
        if batch_ids is not None and requeued:
            batch_digest.mark_retried(batch_token)
        scope_lbl = "transient " if only_trans else ""
        note = (
            f"🔁 Re-queued <code>{requeued}</code> {scope_lbl}job(s)"
            f" (already queued: <code>{already}</code>, not retryable: <code>{unretryable}</code>)."
        )
        await safe_callback_answer(query, f"Re-queued {requeued} {scope_lbl}job(s).")
    elif data in ("fail_clr", "fail_clr_perm"):
        if not user_is_owner(user_id):
            return await safe_callback_answer(
                query, "Only the owner can clear failed jobs!", show_alert=True
            )
        if chat_id is None or message_id is None:
            return await safe_callback_answer(query, "Open /failed to review the records.", show_alert=True)
        only_perm = data == "fail_clr_perm"
        token, count = _issue_failed_clear_confirmation((user_id, chat_id, message_id), only_perm)
        if token is None:
            return await safe_callback_answer(query, "No matching records to clear.", show_alert=True)
        scope = "permanent " if only_perm else ""
        text = (
            f"<b>Clear {count} {scope}failed job record(s)?</b>\n"
            "These records may be needed for recovery. Confirm only if they are no longer needed.\n"
            "This confirmation expires in 90 seconds and applies to the reviewed records only."
        )
        buttons = [[
            ui_button("Confirm Clear", data=f"fail_confirm_clear_{token}", style="danger"),
            ui_button("Cancel", data=f"fail_cancel_clear_{token}", style="default"),
        ]]
        await safe_callback_answer(query, "Review confirmation.")
        await edit_message(query, text, buttons=buttons, force=True, min_interval=0.0, parse_mode="html")
        return
    elif data.startswith(("fail_confirm_clear_", "fail_cancel_clear_")):
        if not user_is_owner(user_id):
            return await safe_callback_answer(query, "Only the owner can clear failed jobs!", show_alert=True)
        cancel = data.startswith("fail_cancel_clear_")
        prefix = "fail_cancel_clear_" if cancel else "fail_confirm_clear_"
        reviewed = _take_failed_clear_confirmation((user_id, chat_id, message_id), data.removeprefix(prefix))
        if reviewed is None:
            return await safe_callback_answer(query, "Confirmation expired or belongs to another message. Open /failed.", show_alert=True)
        only_perm, snapshot = reviewed
        if cancel:
            note = "Clear cancelled. Records retained."
            await safe_callback_answer(query, note)
        else:
            try:
                cleared = await _clear_failed_jobs(only_permanent=only_perm, expected_snapshot=snapshot)
            except FailedClearConflict:
                note = "Failure records changed. Nothing was cleared."
                await safe_callback_answer(query, note, show_alert=True)
            else:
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

    disabling = low in ("off", "disable", "clear", "reset")
    try:
        if disabling:
            disable_encode_window()
        else:
            win = configure_encode_window(raw)
    except OSError:
        return await reply_message(event, "Could not save the encode window. Schedule not changed.", quote=True)
    except ValueError as exc:
        return await reply_message(
            event,
            f"<b>🚨 Invalid window specification:</b> <code>{html_escape(str(exc))}</code>",
            quote=True,
            parse_mode="html",
        )

    if disabling:
        return await reply_message(
            event,
            _format_window_status_html("<b>🛑 Encode window disabled.</b> 24/7 encoding restored."),
            quote=True,
            parse_mode="html",
            disable_preview=True,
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


async def digest_cmd(event, args, client=None):
    """Configure or trigger the Cairo daily 24h compression & health digest (`/digest [HH:MM|off|now]`)."""
    from bot.workers.auto.schedule import (
        DigestScheduleSaveError,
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

    disabling = low in ("off", "disable", "none", "stop")
    try:
        if disabling:
            disable_daily_digest(persist=True)
        else:
            st = configure_daily_digest(tok, persist=True)
    except DigestScheduleSaveError:
        return await reply_message(event, "Could not save the daily digest. Schedule not changed.", quote=True)
    except ValueError as exc:
        return await reply_message(
            event,
            f"<b>⚠️ Invalid time:</b> <code>{html_escape(str(exc))}</code>\n"
            "<i>Example: <code>/digest 09:00</code> or <code>/digest 22:30</code></i>",
            quote=True,
            parse_mode="html",
        )
    if disabling:
        return await reply_message(
            event,
            "<b>🗞 Daily Cairo Digest disabled.</b>",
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


_ab_choices = OrderedDict()


__all__ = [
    "Any",
    "OrderedDict",
    "Path",
    "_ESTIMATOR_SESSIONS",
    "_FAIL_CAT_ICONS",
    "_MAX_ESTIMATOR_SESSIONS",
    "_ab_choices",
    "_acquire_media_source",
    "_bot",
    "_build_disk_view",
    "_build_failed_view",
    "_clear_failed_jobs",
    "_dir_size_bytes",
    "_download_compare_media",
    "_download_pyro_doc_to_path",
    "_failed_item_category",
    "_format_failed_ts",
    "_format_window_status_html",
    "_get_active_ffmpeg_template",
    "_get_pyro_reply_target",
    "_get_sender_id",
    "_handle_tracks_rule_subcmd",
    "_has_active_encode",
    "_msg_to_compare_spec",
    "_register_estimator_session",
    "_render_quiet_status",
    "_requeue_failed_jobs",
    "_resolve_pyro_message",
    "_send_chart_photo",
    "_send_studio_document",
    "_tokenize_cli",
    "abtest_cmd",
    "annotations",
    "apply_crftest_callback",
    "async_rmtree",
    "asyncio",
    "atomic_write_text",
    "build_crf_updated_template",
    "build_map_args_from_selection",
    "build_remux_selected_argv",
    "build_tracks_keyboard",
    "build_tracks_text",
    "clean_inactive_workspace_dirs",
    "cleanup_safe_temp_files",
    "cleanup_track_session_async",
    "clear_encode_history",
    "compare_cmd",
    "comparison_buttons",
    "compute_split_ranges",
    "conf",
    "configure_encode_window",
    "copy",
    "create_track_session",
    "crftest_cmd",
    "datetime",
    "diff_cmd",
    "digest_cmd",
    "disable_encode_window",
    "disk_callback",
    "disk_cmd",
    "dismiss_crftest_callback",
    "downloader",
    "edit_message",
    "ejob",
    "enmoji",
    "estimator_action_callback",
    "expandable_quote",
    "extract_callback_identity",
    "extract_chat_id",
    "extract_picker_streams",
    "failed_callback",
    "failed_cmd",
    "ffmpeg_file",
    "file_exists",
    "flex_callback",
    "format_crftest_report",
    "format_estimator_report",
    "format_history_records_report",
    "format_history_report",
    "format_history_stats_report",
    "format_hms",
    "format_sheet_caption",
    "generate_contact_sheet",
    "generate_sample_montage",
    "get_disk_guard_status",
    "get_display_tz",
    "get_effective_auto_sample_min_duration",
    "get_encode_window_status",
    "get_filename",
    "get_media_tool_semaphore",
    "get_queue",
    "get_track_session",
    "handle_history_stats_callback",
    "hardsub_cmd",
    "hbs",
    "history_cmd",
    "html_escape",
    "is_http_url",
    "is_url",
    "logger",
    "norm_cmd",
    "normalize_stats_window",
    "os",
    "parse_abtest",
    "parse_crftest_args",
    "parse_crftest_est_args",
    "parse_sample_args",
    "parse_sheet_args",
    "parse_split_args",
    "parse_trim_args",
    "pop_track_session",
    "probe_cmd",
    "probe_media_details",
    "pyro",
    "qplan_cmd",
    "queue_lock",
    "quiet_cmd",
    "render_history_chart",
    "render_progress_bar",
    "reply_message",
    "report_failed_download",
    "run_compression_estimator",
    "run_crftest",
    "run_subprocess_exec",
    "run_trim_clip",
    "safe_callback_answer",
    "safe_join_under",
    "safe_resolve_under",
    "sample_cmd",
    "sanitize_filename",
    "save2db",
    "save2db2",
    "set_pending_next_map",
    "sheet_cmd",
    "split_cmd",
    "sync_to_async",
    "tele",
    "tg_gate",
    "tracks_callback",
    "tracks_cmd",
    "trim_cmd",
    "try_delete",
    "ui_button",
    "upload_contact_sheet",
    "uploader",
    "user_is_allowed",
    "user_is_owner",
    "uuid",
    "video_mimetype",
    "window_cmd",
]
