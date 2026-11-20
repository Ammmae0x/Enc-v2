"""Interactive stream/track inspection, selection, remuxing, and -map override utilities."""

from __future__ import annotations

import asyncio
import re
import shlex
import shutil
import time
from collections import OrderedDict
from typing import Any, Optional

from bot import Button, LOGS
from bot.config import _bot
from bot.utils.sample_utils import is_http_url

TRACK_SESSION_TTL_S = 1800.0
MAX_TRACK_SESSIONS = 25

_TRACK_SESSIONS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_SESSION_SEQ = 0
_REAPER_TASK: Optional[asyncio.Task] = None


def _schedule_clean_download(dl_obj: Any) -> None:
    if not dl_obj or not hasattr(dl_obj, "clean_download"):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _do_clean():
        try:
            await dl_obj.clean_download()
        except Exception:
            pass

    loop.create_task(_do_clean())


async def cleanup_track_session_async(sess: Optional[dict[str, Any]], *, cleanup_dir: bool = True) -> None:
    """Await downloader cleanup and wipe temp directory for a popped track session."""
    if not sess:
        return
    dl_obj = sess.pop("download_obj", None)
    if dl_obj and hasattr(dl_obj, "clean_download"):
        try:
            await dl_obj.clean_download()
        except Exception as exc:
            LOGS.debug("[track_utils] download cleanup warning: %s", exc)
    if cleanup_dir and sess.get("work_dir"):
        shutil.rmtree(sess["work_dir"], ignore_errors=True)


def _cancel_reaper_if_idle() -> None:
    global _REAPER_TASK
    if _TRACK_SESSIONS or _REAPER_TASK is None:
        return
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    if _REAPER_TASK is not current and not _REAPER_TASK.done():
        _REAPER_TASK.cancel()
    _REAPER_TASK = None


async def _track_session_reaper() -> None:
    global _REAPER_TASK
    try:
        while _TRACK_SESSIONS:
            now = time.monotonic()
            oldest_ts = min(float(v.get("created_at", now)) for v in _TRACK_SESSIONS.values())
            wait_s = max(1.0, (oldest_ts + TRACK_SESSION_TTL_S) - now + 0.25)
            await asyncio.sleep(min(wait_s, TRACK_SESSION_TTL_S))
            prune_track_sessions()
    except asyncio.CancelledError:
        pass
    finally:
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if _REAPER_TASK is current:
            _REAPER_TASK = None


def _ensure_reaper_running() -> None:
    global _REAPER_TASK
    if not _TRACK_SESSIONS:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if _REAPER_TASK is None or _REAPER_TASK.done():
        from bot.utils.bot_utils import track_background_task

        _REAPER_TASK = track_background_task(_track_session_reaper(), name="track_session_reaper")


def prune_track_sessions(now: Optional[float] = None) -> None:
    cur = time.monotonic() if now is None else now
    expired = [
        k for k, v in _TRACK_SESSIONS.items()
        if (cur - float(v.get("created_at", 0.0))) > TRACK_SESSION_TTL_S
    ]
    for k in expired:
        sess = _TRACK_SESSIONS.pop(k, None)
        if sess:
            _schedule_clean_download(sess.get("download_obj"))
            if sess.get("work_dir"):
                shutil.rmtree(sess["work_dir"], ignore_errors=True)
    while len(_TRACK_SESSIONS) > MAX_TRACK_SESSIONS:
        _, sess = _TRACK_SESSIONS.popitem(last=False)
        if sess:
            _schedule_clean_download(sess.get("download_obj"))
            if sess.get("work_dir"):
                shutil.rmtree(sess["work_dir"], ignore_errors=True)
    _cancel_reaper_if_idle()


def extract_picker_streams(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Build normalized selectable stream descriptors from MediaProfile / probe_media_details() output."""
    streams = meta.get("streams") or []
    type_counts: dict[str, int] = {"video": 0, "audio": 0, "subtitle": 0}
    picked: list[dict[str, Any]] = []
    for st in streams:
        ctype = str(st.get("codec_type") or "").lower()
        if ctype not in ("video", "audio", "subtitle"):
            continue
        disp = st.get("disposition") or {}
        if ctype == "video" and disp.get("attached_pic"):
            continue
        rel_idx = type_counts[ctype]
        type_counts[ctype] += 1
        tags = st.get("tags") or {}
        lang = str(tags.get("language") or "und").upper()
        title = str(tags.get("title") or "").strip()
        codec = str(st.get("codec_name") or "?").upper()
        extra = ""
        if ctype == "video" and st.get("height"):
            extra = f"{st.get('height')}p"
        elif ctype == "audio" and st.get("channels"):
            extra = f"{st.get('channels')}ch"
        elif title:
            extra = title[:16]
        picked.append(
            {
                "index": int(st["index"]),
                "type": ctype,
                "rel_index": rel_idx,
                "codec": codec,
                "lang": lang,
                "title": title,
                "disposition": dict(disp) if isinstance(disp, dict) else {},
                "extra": extra,
                "selected": True,
            }
        )
    return picked


async def probe_streams(src: str) -> list[dict[str, Any]]:
    """Probe selectable video/audio/subtitle streams via unified MediaProfile cache (single ffprobe)."""
    if not src:
        return []
    if is_http_url(src):
        from bot.utils.sample_utils import probe_media_details

        meta = await probe_media_details(src)
    else:
        from bot.utils.media_profile import probe_media_profile

        meta = await probe_media_profile(str(src))
    return extract_picker_streams(meta or {})


def create_track_session(
    *,
    owner_id: Any,
    src: str,
    display_name: str,
    work_dir: str,
    streams: list[dict[str, Any]],
    reply_msg_info: Optional[tuple[Any, Any]] = None,
    has_telegram_media: bool = False,
    download_obj: Any = None,
) -> str:
    global _SESSION_SEQ
    prune_track_sessions()
    _SESSION_SEQ = (_SESSION_SEQ + 1) % 100000
    token = f"{_SESSION_SEQ:x}"
    _TRACK_SESSIONS[token] = {
        "owner_id": owner_id,
        "src": src,
        "display_name": display_name,
        "work_dir": work_dir,
        "streams": streams,
        "reply_msg_info": reply_msg_info,
        "has_telegram_media": has_telegram_media,
        "download_obj": download_obj,
        "created_at": time.monotonic(),
    }
    _TRACK_SESSIONS.move_to_end(token)
    _ensure_reaper_running()
    return token


def get_track_session(token: str) -> Optional[dict[str, Any]]:
    prune_track_sessions()
    return _TRACK_SESSIONS.get(str(token or "").strip())


def pop_track_session(token: str, *, cleanup_dir: bool = True) -> Optional[dict[str, Any]]:
    sess = _TRACK_SESSIONS.pop(str(token or "").strip(), None)
    if cleanup_dir and sess:
        _schedule_clean_download(sess.get("download_obj"))
        if sess.get("work_dir"):
            shutil.rmtree(sess["work_dir"], ignore_errors=True)
    _cancel_reaper_if_idle()
    return sess


def build_map_args_from_selection(streams: list[dict[str, Any]]) -> list[str]:
    """Convert selected stream entries into ordered ['-map', '0:<idx>', ...] argv tokens."""
    args: list[str] = []
    for st in streams:
        if st.get("selected"):
            args.extend(["-map", f"0:{int(st['index'])}"])
    return args


def build_tracks_text(sess: dict[str, Any]) -> str:
    from bot.utils.ui_utils import expandable_quote, html_escape

    streams = sess.get("streams") or []
    header = f"<b>🎛 Track Inspector —</b> <code>{html_escape(sess.get('display_name', 'video'))}</code>\n"
    icons = {"video": "🎬", "audio": "🔊", "subtitle": "💬"}
    lines: list[str] = []
    for st in streams[:18]:
        mark = "✅" if st.get("selected") else "⬜"
        icon = icons.get(st["type"], "•")
        short_t = st["type"][0].upper()
        extra = f" ({st['extra']})" if st.get("extra") else ""
        lines.append(
            f"{mark} {icon} {short_t}{st['rel_index']} (#{st['index']}): {st['lang']} {st['codec']}{extra}"
        )
    if len(streams) > 18:
        lines.append(f"Showing first 18 of {len(streams)} streams.")

    if len(streams) > 8:
        body = expandable_quote("\n".join(lines))
    else:
        body = "\n".join(
            f"{html_escape(line.split(':')[0])}: <code>{html_escape(line.split(':', 1)[1].strip())}</code>"
            if ":" in line
            else html_escape(line)
            for line in lines
        )
    map_args = build_map_args_from_selection(streams)
    map_preview = " ".join(map_args) if map_args else "(none selected!)"
    return f"{header}\n{body}\n\n<b>Active Map:</b> <code>{html_escape(map_preview)}</code>"


def build_tracks_keyboard(token: str, sess: dict[str, Any]) -> list[list[Any]]:
    from bot.utils.ui_utils import ui_button

    streams = sess.get("streams") or []
    rows: list[list[Any]] = []
    row: list[Any] = []
    icons = {"video": "V", "audio": "A", "subtitle": "S"}
    for st in streams[:12]:
        mark = "✅" if st.get("selected") else "⬜"
        tag = f"{icons.get(st['type'], 'T')}{st['rel_index']}"
        lbl = f"{mark} {tag}: {st['lang']} {st['codec']}"[:26]
        row.append(
            ui_button(
                lbl,
                data=f"trk_t_{token}_{st['index']}",
                style="primary" if st.get("selected") else None,
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    rows.append([
        ui_button("✂️ Remux Selected Now", data=f"trk_m_{token}", style="success"),
        ui_button("📌 Save Map Next", data=f"trk_s_{token}", style="primary"),
    ])
    bottom_row = []
    if sess.get("has_telegram_media"):
        bottom_row.append(ui_button("➕ Queue Encode Now", data=f"trk_q_{token}", style="primary"))
    elif is_http_url(sess.get("src")):
        bottom_row.append(ui_button("💾 Save Map for Next /l", data=f"trk_q_{token}", style="primary"))
    bottom_row.append(ui_button("❌ Close", data=f"trk_x_{token}", style="danger"))
    rows.append(bottom_row)
    return rows


def build_remux_selected_argv(src: str, out_path: str, map_args: list[str]) -> list[str]:
    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if is_http_url(src):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend(["-i", str(src), *map_args, "-c", "copy"])
    if str(out_path).lower().endswith(".mp4"):
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(out_path))
    return argv


def apply_map_override(cmd: Any, map_args: list[str]) -> Any:
    """Replace existing `-map <spec>` pairs in `cmd` with user-chosen `map_args` cleanly."""
    if not map_args:
        return cmd

    if isinstance(cmd, (list, tuple)):
        tokens = [str(x) for x in cmd]
        cleaned: list[str] = []
        i = 0
        out_pos = None
        while i < len(tokens):
            tok = tokens[i]
            if tok == "-map" and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith("-map="):
                i += 1
                continue
            cleaned.append(tok)
            i += 1
        # Insert explicit -map args right before the final output argument (or before trailing -y)
        out_pos = len(cleaned) - 1
        if out_pos > 0 and cleaned[out_pos] in ("-y", "-n"):
            out_pos -= 1
        if out_pos <= 0:
            return [*cleaned, *map_args]
        return [*cleaned[:out_pos], *map_args, *cleaned[out_pos:]]

    # String shell command path: tokenize via shlex instead of fragile substring search
    cmd_str = str(cmd or "")
    try:
        tokens = shlex.split(cmd_str, posix=True)
        cleaned: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "-map" and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith("-map="):
                i += 1
                continue
            cleaned.append(tok)
            i += 1
        out_pos = len(cleaned) - 1
        if out_pos > 0 and cleaned[out_pos] in ("-y", "-n"):
            out_pos -= 1
        if out_pos <= 0:
            res_tokens = [*cleaned, *map_args]
        else:
            res_tokens = [*cleaned[:out_pos], *map_args, *cleaned[out_pos:]]
        return " ".join(shlex.quote(t) if t != "{}" else '"{}"' for t in res_tokens)
    except ValueError:
        stripped = re.sub(r"(?:^|\s)-map(?:\s+\S+|=\S+)", "", cmd_str).strip()
        map_str = " ".join(shlex.quote(m) for m in map_args)
        return f"{stripped} {map_str}".strip()


def set_pending_next_map(map_args: Optional[list[str]]) -> None:
    _bot.pending_next_map = list(map_args) if map_args else None


def peek_effective_job_map(queue_id: Any = None, *, consume_pending: bool = True) -> Optional[list[str]]:
    """Return effective `-map` override for `queue_id` without clearing it across passes/retries."""
    overrides = getattr(_bot, "job_map_overrides", None)
    if isinstance(overrides, dict) and queue_id is not None and queue_id in overrides:
        val = overrides.get(queue_id)
        return list(val) if val else None
    pending = getattr(_bot, "pending_next_map", None)
    if pending:
        val = list(pending)
        if consume_pending:
            _bot.pending_next_map = None
            if isinstance(overrides, dict) and queue_id is not None:
                overrides[queue_id] = list(val)
        return val
    return None


def clear_job_map_override(queue_id: Any = None) -> None:
    """Discard a per-job `-map` override when the job finishes, fails permanently, or is cancelled."""
    overrides = getattr(_bot, "job_map_overrides", None)
    if isinstance(overrides, dict) and queue_id is not None:
        overrides.pop(queue_id, None)


def pop_effective_job_map(queue_id: Any = None) -> Optional[list[str]]:
    overrides = getattr(_bot, "job_map_overrides", None)
    if isinstance(overrides, dict) and queue_id is not None and queue_id in overrides:
        val = overrides.pop(queue_id, None)
        return list(val) if val else None
    pending = getattr(_bot, "pending_next_map", None)
    if pending:
        _bot.pending_next_map = None
        return list(pending)
    return None
