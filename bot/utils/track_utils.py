"""Interactive stream/track inspection, selection, remuxing, and -map override utilities."""

from __future__ import annotations

from bot.utils.file_io import await_worker_completion, file_io
import asyncio
import re
import shlex
import shutil
import time
from collections import OrderedDict
from typing import Any

from bot import LOGS
from bot.config import _bot
from bot.utils.sample_utils import is_http_url

TRACK_SESSION_TTL_S = 1800.0
MAX_TRACK_SESSIONS = 25

_TRACK_SESSIONS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_SESSION_SEQ = 0
_REAPER_TASK: asyncio.Task | None = None


def _schedule_clean_download(dl_obj: Any) -> None:
    if not dl_obj or not hasattr(dl_obj, "clean_download"):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _do_clean():
        try:
            await dl_obj.clean_download()
        except Exception:
            pass

    from bot.utils.bot_utils import track_background_task

    track_background_task(_do_clean(), name="track_cleanup")


async def cleanup_track_session_async(sess: dict[str, Any] | None, *, cleanup_dir: bool = True) -> None:
    """Await downloader cleanup and wipe temp directory for a popped track session."""
    if not sess:
        return
    dl_obj = sess.pop("download_obj", None)
    work_dir = sess.get("work_dir") if cleanup_dir else None

    async def finish_cleanup():
        try:
            if dl_obj and hasattr(dl_obj, "clean_download"):
                try:
                    await dl_obj.clean_download()
                except Exception as exc:
                    LOGS.debug("[track_utils] download cleanup warning: %s", exc)
        finally:
            if work_dir:
                await file_io(shutil.rmtree, work_dir, ignore_errors=True)

    # The session has already been retired: no other owner can retry a
    # cancelled cleanup. Settle both steps before propagating cancellation.
    await await_worker_completion(finish_cleanup())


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


def prune_track_sessions(now: float | None = None) -> None:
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
    _trim_track_sessions()
    _cancel_reaper_if_idle()


def _trim_track_sessions() -> None:
    while len(_TRACK_SESSIONS) > MAX_TRACK_SESSIONS:
        _, sess = _TRACK_SESSIONS.popitem(last=False)
        if sess:
            _schedule_clean_download(sess.get("download_obj"))
            if sess.get("work_dir"):
                shutil.rmtree(sess["work_dir"], ignore_errors=True)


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
    reply_msg_info: tuple[Any, Any] | None = None,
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
    _trim_track_sessions()
    _ensure_reaper_running()
    return token


def get_track_session(token: str) -> dict[str, Any] | None:
    prune_track_sessions()
    return _TRACK_SESSIONS.get(str(token or "").strip())


def pop_track_session(token: str, *, cleanup_dir: bool = True) -> dict[str, Any] | None:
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


TRACK_PICKER_PAGE_SIZE = 12


def _track_picker_page(sess: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    streams = sess.get("streams") or []
    pages = max(1, (len(streams) + TRACK_PICKER_PAGE_SIZE - 1) // TRACK_PICKER_PAGE_SIZE)
    page = max(0, min(int(sess.get("page") or 0), pages - 1))
    start = page * TRACK_PICKER_PAGE_SIZE
    return streams[start : start + TRACK_PICKER_PAGE_SIZE], page, pages


def build_tracks_text(sess: dict[str, Any]) -> str:
    from bot.utils.ui_utils import expandable_quote, html_escape

    streams = sess.get("streams") or []
    visible, page, pages = _track_picker_page(sess)
    header = f"<b>🎛 Track Inspector —</b> <code>{html_escape(sess.get('display_name', 'video'))}</code>\n"
    icons = {"video": "🎬", "audio": "🔊", "subtitle": "💬"}
    lines: list[str] = []
    for st in visible:
        mark = "✅" if st.get("selected") else "⬜"
        icon = icons.get(st["type"], "•")
        short_t = st["type"][0].upper()
        extra = f" ({st['extra']})" if st.get("extra") else ""
        lines.append(
            f"{mark} {icon} {short_t}{st['rel_index']} (#{st['index']}): {st['lang']} {st['codec']}{extra}"
        )
    if pages > 1:
        start = page * TRACK_PICKER_PAGE_SIZE
        lines.append(f"Showing streams {start + 1}–{start + len(visible)} of {len(streams)}.")

    if len(visible) > 8:
        body = expandable_quote("\n".join(lines))
    else:
        body = "\n".join(
            f"{html_escape(line.split(':')[0])}: <code>{html_escape(line.split(':', 1)[1].strip())}</code>"
            if ":" in line
            else html_escape(line)
            for line in lines
        )
    map_args = build_map_args_from_selection(streams)
    max_preview_args = 2 * TRACK_PICKER_PAGE_SIZE
    map_preview = " ".join(map_args[:max_preview_args]) if map_args else "(none selected!)"
    if len(map_args) > max_preview_args:
        map_preview += f" (+{(len(map_args) - max_preview_args) // 2} more selected)"
    return f"{header}\n{body}\n\n<b>Active Map:</b> <code>{html_escape(map_preview)}</code>"


def build_tracks_keyboard(token: str, sess: dict[str, Any]) -> list[list[Any]]:
    from bot.utils.ui_utils import ui_button

    visible, page, pages = _track_picker_page(sess)
    rows: list[list[Any]] = []
    row: list[Any] = []
    icons = {"video": "V", "audio": "A", "subtitle": "S"}
    for st in visible:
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

    navigation = []
    if page > 0:
        navigation.append(ui_button("‹ Previous", data=f"trk_p_{token}_{page - 1}"))
    if page + 1 < pages:
        navigation.append(ui_button("Next ›", data=f"trk_p_{token}_{page + 1}"))
    if navigation:
        rows.append(navigation)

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


def build_remux_selected_argv(
    src: str, out_path: str, map_args: list[str], *, keep_subtitle_attachments: bool = False
) -> list[str]:
    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if is_http_url(src):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend(["-i", str(src), *map_args])
    if keep_subtitle_attachments and str(out_path).lower().endswith(".mkv"):
        argv.extend(["-map", "0:t?"])
    argv.extend(["-c", "copy"])
    if str(out_path).lower().endswith(".mp4"):
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(out_path))
    return argv


def _strip_existing_map_and_disp(
    tokens: list[str],
    *,
    strip_disp_a: bool = False,
    strip_disp_s: bool = False,
) -> list[str]:
    cleaned: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        low = tok.lower()
        if low == "-map" and i + 1 < n:
            i += 2
            continue
        if low.startswith("-map="):
            i += 1
            continue
        if strip_disp_a and (low == "-disposition:a" or low.startswith("-disposition:a:")) and i + 1 < n:
            i += 2
            continue
        if strip_disp_s and (low == "-disposition:s" or low.startswith("-disposition:s:")) and i + 1 < n:
            i += 2
            continue
        cleaned.append(tok)
        i += 1
    return cleaned


def _insert_map_tokens(cleaned: list[str], map_args: list[str]) -> list[str]:
    from bot.workers.encoders.encode import (
        _find_ffmpeg_output_pos,
        _find_ffmpeg_token_index,
    )

    if _find_ffmpeg_token_index(cleaned) is not None:
        out_pos = _find_ffmpeg_output_pos(cleaned)
    else:
        out_pos = len(cleaned) - 1
        if out_pos > 0 and cleaned[out_pos] in ("-y", "-n"):
            out_pos -= 1
    if out_pos <= 0:
        return [*cleaned, *map_args]
    return [*cleaned[:out_pos], *map_args, *cleaned[out_pos:]]


def _one_source_index(
    spec: str, streams: list[dict[str, Any]], *, graph_input: bool = False
) -> int | None:
    spec = spec.removesuffix("?")
    if (absolute := re.fullmatch(r"0:(\d+)", spec)) is not None:
        return int(absolute[1])
    typed = re.fullmatch(r"0:([vVas])(?::(\d+))?", spec)
    if not typed:
        return None
    stream_type = {"v": "video", "a": "audio", "s": "subtitle"}[typed[1].lower()]
    matches = [
        int(stream["index"]) for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == stream_type
        and str(stream.get("index")).isdigit()
        and not (typed[1] == "V" and (stream.get("disposition") or {}).get("attached_pic"))
    ]
    if typed[2] is not None:
        position = int(typed[2])
        return matches[position] if position < len(matches) else None
    return matches[0] if matches and (graph_input or len(matches) == 1) else None


def _keep_simple_filtered_output(
    tokens: list[str], map_args: list[str], source_streams: list[dict[str, Any]]
) -> list[str]:
    """Use the filtered output when the override selects its exact input stream.

    Only handle a single, explicitly linked filter chain. A graph with splits,
    several inputs, or ambiguous stream selections needs its own mapping plan.
    """
    graph_args = [
        tokens[i + 1] for i, value in enumerate(tokens[:-1])
        if value.lower() in ("-filter_complex", "-lavfi")
    ]
    if len(graph_args) != 1:
        return map_args
    graph = re.fullmatch(
        r"\s*\[(0:[^\[\];]+)\]\s*[^\[\];]+\[([\w.-]+)\]\s*", graph_args[0]
    )
    if graph is None:
        return map_args
    label = f"[{graph[2]}]"
    if not any(
        (option.lower() == "-map" and tokens[i + 1] == label)
        or option.lower().startswith("-map=") and option[5:] == label
        for i, option in enumerate(tokens[:-1])
    ):
        return map_args
    graph_index = _one_source_index(graph[1], source_streams, graph_input=True)
    if graph_index is None:
        return map_args
    matches = [
        i + 1 for i, option in enumerate(map_args[:-1])
        if option.lower() == "-map"
        and _one_source_index(map_args[i + 1], source_streams) == graph_index
    ]
    if len(matches) != 1:
        return map_args
    mapped = list(map_args)
    mapped[matches[0]] = label
    return mapped


def apply_map_override(
    cmd: Any, map_args: list[str], *, source_streams: list[dict[str, Any]] | None = None
) -> Any:
    """Replace existing `-map <spec>` pairs in `cmd` with user-chosen `map_args` cleanly."""
    if not map_args:
        return cmd

    strip_disp_a = any(str(t).lower().startswith("-disposition:a") for t in map_args)
    strip_disp_s = any(str(t).lower().startswith("-disposition:s") for t in map_args)

    if isinstance(cmd, (list, tuple)):
        tokens = [str(x) for x in cmd]
        cleaned = _strip_existing_map_and_disp(
            tokens, strip_disp_a=strip_disp_a, strip_disp_s=strip_disp_s
        )
        mapped = _keep_simple_filtered_output(tokens, map_args, source_streams or [])
        return _insert_map_tokens(cleaned, mapped)

    # String shell command path: tokenize via shlex instead of fragile substring search
    from bot.workers.encoders.encode import (
        _has_unquoted_shell_ops,
        sanitize_ffmpeg_template,
    )

    cmd_str = sanitize_ffmpeg_template(cmd)
    if _has_unquoted_shell_ops(cmd_str):
        return cmd
    try:
        tokens = shlex.split(cmd_str, posix=True)
        cleaned = _strip_existing_map_and_disp(
            tokens, strip_disp_a=strip_disp_a, strip_disp_s=strip_disp_s
        )
        mapped = _keep_simple_filtered_output(tokens, map_args, source_streams or [])
        res_tokens = _insert_map_tokens(cleaned, mapped)
        return " ".join(shlex.quote(t) if t != "{}" else '"{}"' for t in res_tokens)
    except ValueError:
        stripped = re.sub(r"(?:^|\s)-map(?:\s+\S+|=\S+)", "", cmd_str).strip()
        map_str = " ".join(shlex.quote(m) for m in map_args)
        return f"{stripped} {map_str}".strip()


def set_pending_next_map(map_args: list[str] | None) -> None:
    _bot.pending_next_map = list(map_args) if map_args else None


def peek_effective_job_map(queue_id: Any = None, *, consume_pending: bool = True) -> list[str] | None:
    """Return effective `-map` override for `queue_id` without clearing it across passes/retries."""
    overrides = getattr(_bot, "job_map_overrides", None)
    if isinstance(overrides, dict) and queue_id is not None and queue_id in overrides:
        val = overrides.get(queue_id)
        return list(val) if val else None
    saved = (_bot.queue_meta.get(queue_id) or {}).get("map_args")
    if saved:
        return list(saved)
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


def pop_effective_job_map(queue_id: Any = None) -> list[str] | None:
    overrides = getattr(_bot, "job_map_overrides", None)
    if isinstance(overrides, dict) and queue_id is not None and queue_id in overrides:
        val = overrides.pop(queue_id, None)
        return list(val) if val else None
    saved = (_bot.queue_meta.get(queue_id) or {}).get("map_args")
    if saved:
        return list(saved)
    pending = getattr(_bot, "pending_next_map", None)
    if pending:
        _bot.pending_next_map = None
        return list(pending)
    return None


# ======================================================================
# P11: Declarative `/tracks rule` Auto-Selector Policy
# ======================================================================

_LANG_ALIASES = {
    "ja": "jpn", "jp": "jpn", "jap": "jpn", "japanese": "jpn", "jpn": "jpn",
    "en": "eng", "english": "eng", "eng": "eng",
    "ar": "ara", "arabic": "ara", "ara": "ara",
    "es": "spa", "spanish": "spa", "spa": "spa",
    "fr": "fre", "fra": "fre", "french": "fre", "fre": "fre",
    "de": "ger", "deu": "ger", "german": "ger", "ger": "ger",
    "it": "ita", "italian": "ita", "ita": "ita",
    "pt": "por", "portuguese": "por", "por": "por",
    "ru": "rus", "russian": "rus", "rus": "rus",
    "zh": "chi", "zho": "chi", "chinese": "chi", "chi": "chi",
    "ko": "kor", "korean": "kor", "kor": "kor",
    "hi": "hin", "hindi": "hin", "hin": "hin",
    "tr": "tur", "turkish": "tur", "tur": "tur",
    "none": "none", "off": "none",
}

_BITMAP_SUB_CODECS = frozenset({
    "hdmv_pgs_subtitle",
    "pgssub",
    "dvd_subtitle",
    "dvdsub",
    "dvb_subtitle",
    "dvbsub",
    "xsub",
})

_MP4_INCOMPAT_TEXT_SUB_CODECS = frozenset({
    "ass",
    "ssa",
    "subrip",
    "srt",
    "webvtt",
    "vtt",
    "text",
    "sami",
    "realtext",
    "microdvd",
    "mpl2",
    "jacosub",
    "subviewer",
    "subviewer1",
})

_COMMENTARY_KEYWORDS = ("commentary", "director", "cast", "audio description", "descriptive")


def default_track_policy() -> dict[str, Any]:
    return {
        "enabled": False,
        "audio_langs": [],
        "drop_commentary": False,
        "max_audio_tracks": 0,
        "sub_langs": [],
        "drop_pgs_on_mp4": True,
        "default_audio_lang": "",
        "default_sub_lang": "",
        "preferred_audio_order": False,
        "preferred_subtitle_order": False,
        "keep_only_preferred": False,
        "auto_default_subtitle": False,
    }


def normalize_lang_code(code: Any, *, preserve_unknown: bool = False) -> str:
    raw = str(code or "").strip().lower()
    if not raw:
        return ""
    if raw in _LANG_ALIASES:
        return _LANG_ALIASES[raw]
    primary = re.split(r"[-_]", raw, maxsplit=1)[0].strip()
    if primary in _LANG_ALIASES:
        return _LANG_ALIASES[primary]
    if primary:
        from pycountry import languages

        if len(primary) == 2:
            # An exact code wins over a language with the same name (ga, for example).
            lang = languages.get(alpha_2=primary)
        elif len(primary) == 3:
            lang = languages.get(alpha_3=primary) or languages.get(bibliographic=primary)
        else:
            try:
                lang = languages.lookup(primary)
            except LookupError:
                lang = None
        if lang is not None:
            return getattr(lang, "bibliographic", lang.alpha_3)
    return (primary or raw) if preserve_unknown else (primary or raw)[:3]


def normalize_track_policy(raw: Any) -> dict[str, Any]:
    base = default_track_policy()
    if not isinstance(raw, dict):
        return base
    base["enabled"] = bool(raw.get("enabled", False))
    for key in ("preferred_audio_order", "preferred_subtitle_order", "keep_only_preferred", "auto_default_subtitle"):
        base[key] = bool(raw.get(key))
    base["drop_commentary"] = bool(raw.get("drop_commentary", False))
    base["drop_pgs_on_mp4"] = bool(raw.get("drop_pgs_on_mp4", True))
    try:
        base["max_audio_tracks"] = max(0, min(16, int(raw.get("max_audio_tracks") or 0)))
    except (ValueError, TypeError):
        base["max_audio_tracks"] = 0

    for list_key in ("audio_langs", "sub_langs"):
        val = raw.get(list_key)
        if isinstance(val, str):
            items = [x.strip() for x in re.split(r"[,;\s]+", val) if x.strip()]
        elif isinstance(val, (list, tuple)):
            items = [str(x).strip() for x in val if str(x).strip()]
        else:
            items = []
        normed: list[str] = []
        for it in items:
            c = "orig" if it.lower() == "orig" else normalize_lang_code(it)
            if c and c not in normed:
                normed.append(c)
        base[list_key] = normed

    base["default_audio_lang"] = normalize_lang_code(raw.get("default_audio_lang"))
    base["default_sub_lang"] = normalize_lang_code(raw.get("default_sub_lang"))
    return base


def get_track_policy() -> dict[str, Any]:
    pol = normalize_track_policy(getattr(_bot, "track_policy", None))
    _bot.track_policy = pol
    return dict(pol)


def set_track_policy(policy: dict[str, Any]) -> dict[str, Any]:
    norm = normalize_track_policy(policy)
    _bot.track_policy = norm
    return dict(norm)


def _is_commentary_stream(st: dict[str, Any]) -> bool:
    disp = st.get("disposition") or {}
    if isinstance(disp, dict) and (disp.get("comment") or disp.get("visual_impaired")):
        return True
    title = str(st.get("title") or "").lower()
    return any(kw in title for kw in _COMMENTARY_KEYWORDS)


def _subtitle_codec_switches(cmd: Any) -> list[tuple[int | None, str]]:
    if not cmd:
        return []
    from bot.workers.encoders.encode import _cmd_tokens

    tokens = _cmd_tokens(cmd)
    last_input = max((i for i, tok in enumerate(tokens) if tok == "-i"), default=-2)
    tokens = tokens[last_input + 2 :]
    switches = []
    for tok, value in zip(tokens, tokens[1:]):
        low = tok.lower()
        if low in ("-c", "-codec", "-c:s", "-codec:s", "-scodec"):
            switches.append((None, value.lower()))
        elif match := re.fullmatch(r"-(?:c|codec):s:([0-9]+)", low):
            number = match[1].lstrip("0") or "0"
            if len(number) <= 9:
                switches.append((int(number), value.lower()))
    return switches


def _subtitle_codec_at(switches: list[tuple[int | None, str]], output_index: int) -> str:
    return next(
        (codec for idx, codec in reversed(switches) if idx is None or idx == output_index),
        "",
    )


def preferred_track_policy(policy, settings):
    audio = settings.get("preferred_audio_languages")
    subs = settings.get("preferred_subtitle_languages")
    auto_default = bool(settings.get("preferred_default_subtitle"))
    if not (audio or subs or auto_default):
        return policy
    return {
        **policy,
        "enabled": True,
        "audio_langs": audio or policy["audio_langs"],
        "sub_langs": subs or policy["sub_langs"],
        "preferred_audio_order": bool(audio),
        "preferred_subtitle_order": bool(subs),
        "keep_only_preferred": bool(settings.get("preferred_keep_only")),
        "auto_default_subtitle": auto_default,
    }


def _preferred_streams(streams, languages, keep_only):
    if not streams or not languages:
        return streams
    originals = [stream for stream in streams if stream["disposition"].get("original")]
    if not originals:
        originals = [next((stream for stream in streams if stream["disposition"].get("default")), streams[0])]
    original_indices = {stream["index"] for stream in originals}
    priorities = {lang: rank for rank, lang in enumerate(languages)}
    last = len(languages)

    def rank(stream):
        lang_rank = priorities.get(normalize_lang_code(stream["lang"]), last)
        if stream["index"] in original_indices:
            return min(lang_rank, priorities.get("orig", last))
        return lang_rank

    chosen = [
        stream for stream in streams
        if not keep_only or rank(stream) < last or stream["index"] in original_indices
    ]
    return sorted(chosen, key=rank)


def build_map_from_track_policy(
    profile: dict[str, Any] | None,
    policy: dict[str, Any] | None = None,
    *,
    out_ext: str = ".mkv",
    sub_codec: str | None = None,
    cmd: Any = None,
) -> tuple[list[str], str]:
    """Compute FFmpeg `-map` (+ optional `-disposition`) args from declarative TrackPolicy.

    Safely falls back to keeping primary video & first audio stream when language filters match 0 tracks
    (e.g., `und`-tagged files) so videos are never accidentally muted.
    """
    pol = normalize_track_policy(policy if policy is not None else get_track_policy())
    if not pol.get("enabled") or not isinstance(profile, dict):
        return [], ""

    streams = extract_picker_streams(profile)
    if not streams:
        return [], ""

    v_streams = [s for s in streams if s["type"] == "video"]
    a_streams = [s for s in streams if s["type"] == "audio"]
    s_streams = [s for s in streams if s["type"] == "subtitle"]
    if not v_streams:
        return [], ""

    # 1. Video: keep primary video stream
    chosen_v = [v_streams[0]]

    # 2. Audio filtering with safe non-empty fallback
    chosen_a = list(a_streams)
    if pol["drop_commentary"] and len(chosen_a) > 1:
        non_comm = [s for s in chosen_a if not _is_commentary_stream(s)]
        if non_comm:
            chosen_a = non_comm

    a_langs = pol["audio_langs"]
    if pol["preferred_audio_order"] and a_langs != ["none"]:
        chosen_a = _preferred_streams(chosen_a, a_langs, pol["keep_only_preferred"])
    elif a_langs and a_streams:
        if a_langs == ["none"]:
            chosen_a = []
        else:
            lang_rank = {lang: i for i, lang in enumerate(a_langs)}
            matched = [s for s in chosen_a if normalize_lang_code(s.get("lang")) in lang_rank]
            if matched:
                matched.sort(key=lambda s: (lang_rank[normalize_lang_code(s.get("lang"))], s["rel_index"]))
                chosen_a = matched
            else:
                # Safe fallback: never silently mute an `und`/unmatched file
                chosen_a = [chosen_a[0]] if chosen_a else [a_streams[0]]

    if pol["max_audio_tracks"] > 0 and len(chosen_a) > pol["max_audio_tracks"]:
        chosen_a = chosen_a[: pol["max_audio_tracks"]]

    # Reorder default_audio_lang first if present
    def_a = pol["default_audio_lang"]
    if def_a and len(chosen_a) > 1:
        for idx, s in enumerate(chosen_a):
            if normalize_lang_code(s.get("lang")) == def_a:
                chosen_a.insert(0, chosen_a.pop(idx))
                break

    # 3. Subtitle filtering
    chosen_s = list(s_streams)
    is_mp4_like = str(out_ext or "").lower() in (".mp4", ".m4v", ".mov")
    indexed_sub_codecs = []
    if is_mp4_like:
        if pol["drop_pgs_on_mp4"]:
            chosen_s = [
                s for s in chosen_s
                if str(s.get("codec") or "").lower() not in _BITMAP_SUB_CODECS
            ]
        eff_sub_codec = (sub_codec or "").strip().lower()
        if not eff_sub_codec:
            switches = _subtitle_codec_switches(cmd)
            if any(idx is not None for idx, _ in switches):
                indexed_sub_codecs = switches
            else:
                eff_sub_codec = _subtitle_codec_at(switches, 0)
        if not indexed_sub_codecs and eff_sub_codec not in ("mov_text", "tx3g"):
            chosen_s = [
                s for s in chosen_s
                if str(s.get("codec") or "").lower() not in _MP4_INCOMPAT_TEXT_SUB_CODECS
            ]

    s_langs = pol["sub_langs"]
    if pol["preferred_subtitle_order"] and s_langs != ["none"]:
        chosen_s = _preferred_streams(chosen_s, s_langs, pol["keep_only_preferred"])
    elif s_langs and chosen_s:
        if s_langs == ["none"]:
            chosen_s = []
        else:
            s_rank = {lang: i for i, lang in enumerate(s_langs)}
            matched_s = [s for s in chosen_s if normalize_lang_code(s.get("lang")) in s_rank]
            if matched_s:
                matched_s.sort(key=lambda s: (s_rank[normalize_lang_code(s.get("lang"))], s["rel_index"]))
                chosen_s = matched_s
            else:
                # Only drop unmatched subs if source actually has explicit non-und language tags
                has_tagged = any(normalize_lang_code(s.get("lang")) not in ("", "und") for s in chosen_s)
                if has_tagged:
                    chosen_s = []

    def_s = "" if pol["auto_default_subtitle"] else pol["default_sub_lang"]
    if def_s and len(chosen_s) > 1:
        for idx, s in enumerate(chosen_s):
            if normalize_lang_code(s.get("lang")) == def_s:
                chosen_s.insert(0, chosen_s.pop(idx))
                break

    if indexed_sub_codecs:
        # Output indexes follow the policy order and do not include skipped tracks.
        compatible = []
        for sub in chosen_s:
            codec = _subtitle_codec_at(indexed_sub_codecs, len(compatible))
            if (
                str(sub.get("codec") or "").lower() not in _MP4_INCOMPAT_TEXT_SUB_CODECS
                or codec in ("mov_text", "tx3g")
            ):
                compatible.append(sub)
        chosen_s = compatible

    args: list[str] = []
    for s in chosen_v + chosen_a + chosen_s:
        args.extend(["-map", f"0:{int(s['index'])}"])

    if def_a and chosen_a and normalize_lang_code(chosen_a[0].get("lang")) == def_a:
        args.extend(["-disposition:a", "-default", "-disposition:a:0", "+default"])
    if chosen_s and (
        pol["auto_default_subtitle"] or (def_s and normalize_lang_code(chosen_s[0].get("lang")) == def_s)
    ):
        args.extend(["-disposition:s", "-default", "-disposition:s:0", "+default"])

    a_lbl = ",".join(str(s.get("lang", "UND")).lower() for s in chosen_a) or "none"
    s_lbl = ",".join(str(s.get("lang", "UND")).lower() for s in chosen_s) or "none"
    note = f"{len(chosen_a)}A({a_lbl}) + {len(chosen_s)}S({s_lbl})"
    return args, note


def format_track_policy_html(policy: dict[str, Any] | None = None) -> str:
    from bot.utils.ui_utils import html_escape

    pol = normalize_track_policy(policy if policy is not None else get_track_policy())
    state = "🟢 ON" if pol["enabled"] else "🔴 OFF"
    a_langs = ", ".join(pol["audio_langs"]) if pol["audio_langs"] else "All"
    s_langs = ", ".join(pol["sub_langs"]) if pol["sub_langs"] else "All"
    max_a = str(pol["max_audio_tracks"]) if pol["max_audio_tracks"] > 0 else "Unlimited"
    def_a = pol["default_audio_lang"] or "-"
    def_s = "" if pol["auto_default_subtitle"] else pol["default_sub_lang"] or "-"
    return (
        "<b>🎛 Declarative Track Auto-Selector (<code>/tracks rule</code>)</b>\n\n"
        f"• <b>Status:</b> <code>{state}</code>\n"
        f"• <b>Audio Languages:</b> <code>{html_escape(a_langs)}</code> (Max: <code>{max_a}</code>, Default: <code>{html_escape(def_a)}</code>)\n"
        f"• <b>Drop Commentary:</b> <code>{'ON' if pol['drop_commentary'] else 'OFF'}</code>\n"
        f"• <b>Subtitle Languages:</b> <code>{html_escape(s_langs)}</code> (Default: <code>{html_escape(def_s)}</code>)\n"
        f"• <b>Drop PGS/Bitmap Subs on MP4:</b> <code>{'ON' if pol['drop_pgs_on_mp4'] else 'OFF'}</code>\n\n"
        "<i>Examples:</i>\n"
        "<code>/tracks rule on audio=jpn,eng sub=eng,ara max_audio=2 drop_commentary=on</code>\n"
        "<code>/tracks rule default_audio=jpn default_sub=eng</code> | <code>/tracks rule off</code> | <code>/tracks rule reset</code>"
    )
