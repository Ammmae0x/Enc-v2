"""Unified single-probe MediaProfile cache eliminating redundant ffprobe spawns across the pipeline."""

from __future__ import annotations

from bot.utils.file_io import file_io
import asyncio
import json
import math
import os
from collections import OrderedDict
from pathlib import Path
from typing import Any

from bot import LOGS

_CACHE_MAX = 64
_MediaCacheKey = tuple[str, int, int, int, int, int, int]
_PROFILE_CACHE: OrderedDict[_MediaCacheKey, dict[str, Any]] = OrderedDict()


class _ProbeSlot:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


_PROFILE_PROBE_SLOTS: dict[tuple[asyncio.AbstractEventLoop, _MediaCacheKey], _ProbeSlot] = {}


def _parse_pos_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if (math.isfinite(parsed) and parsed > 0.0) else 0.0


def source_trim_offset(decisions: Any) -> float:
    """Resolve a valid source seek offset from optional legacy trim metadata."""
    if not hasattr(decisions, "get"):
        return 0.0
    value = decisions.get("source_offset")
    if value is None:
        trim = decisions.get("trim")
        value = trim[0] if isinstance(trim, (list, tuple)) and trim else 0
    return 0.0 if isinstance(value, bool) else _parse_pos_float(value)


def _parse_duration_any(val: Any) -> float:
    direct = _parse_pos_float(val)
    if direct > 0.0:
        return direct
    if not isinstance(val, str):
        return 0.0
    parts = val.strip().split(":")
    if len(parts) == 3:
        try:
            total = float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
            return total if (math.isfinite(total) and total > 0.0) else 0.0
        except (ValueError, TypeError):
            return 0.0
    return 0.0


def _tagged_duration(tags: Any) -> float:
    if not isinstance(tags, dict):
        return 0.0
    fallback = 0.0
    for key, value in tags.items():
        name = str(key).upper()
        if name == "DURATION":
            duration = _parse_duration_any(value)
            if duration:
                return duration
        elif not fallback and name.startswith("DURATION"):
            fallback = _parse_duration_any(value)
    return fallback


def container_format_duration(fmt: dict[str, Any]) -> float:
    """Duration actually present in the container metadata, not a track fallback."""
    return _parse_duration_any(fmt.get("duration")) or _tagged_duration(fmt.get("tags"))


def stream_timeline_extent(stream: dict[str, Any], fmt: dict[str, Any]) -> float:
    """Best known stream end relative to the container's start, when explicit."""
    duration = _parse_duration_any(stream.get("duration"))
    if not duration:
        # Matroska-style tags may already describe the stream's end timestamp.
        # Do not add a start offset to them without an explicit duration.
        return _tagged_duration(stream.get("tags"))
    try:
        offset = float(stream.get("start_time")) - float(fmt.get("start_time"))
    except (TypeError, ValueError, OverflowError):
        return duration
    end = duration + offset
    return end if math.isfinite(offset) and offset > 0 and math.isfinite(end) else duration


def visual_track_duration(meta: dict[str, Any]) -> float:
    """Prefer the primary video stream length to a longer audio-only tail."""
    container = _parse_duration_any(meta.get("duration"))
    for stream in meta.get("video_streams") or []:
        if not isinstance(stream, dict) or (stream.get("disposition") or {}).get("attached_pic"):
            continue
        duration = _parse_duration_any(stream.get("duration")) or _tagged_duration(stream.get("tags"))
        if duration:
            return min(duration, container) if container else duration
        break
    return container


def visual_track_start_offset(meta: dict[str, Any]) -> float:
    """FFmpeg input-seek offset of a primary video with explicit start and duration."""
    fmt = meta.get("format")
    if not isinstance(fmt, dict):
        return 0.0
    for track in meta.get("video_streams") or ():
        if not isinstance(track, dict) or (track.get("disposition") or {}).get("attached_pic"):
            continue
        # A duration tag alone may contain a track ending timestamp rather than a length.
        if not _parse_pos_float(track.get("duration")):
            break
        try:
            delta = float(track.get("start_time")) - float(fmt.get("start_time"))
        except (TypeError, ValueError, OverflowError):
            break
        return delta if math.isfinite(delta) and delta > 0 else 0.0
    return 0.0


def visual_track_seek_window(meta: dict[str, Any]) -> tuple[float, float]:
    """Return input seek start and picture length without subtracting delay twice."""
    start = visual_track_start_offset(meta)
    length = visual_track_duration(meta)
    fmt = meta.get("format")
    if isinstance(meta.get("raw"), dict) and isinstance(fmt, dict):
        # parse_ffprobe_payload may derive its top-level duration from track
        # lengths when the container has no duration. These are lengths, not
        # absolute end timestamps, so subtracting a delayed video's start
        # from that fallback would incorrectly remove valid picture time.
        container = container_format_duration(fmt)
    else:
        # Older/manual callers can provide only an explicit total duration.
        container = _parse_duration_any(meta.get("duration"))
    if container:
        length = min(length, max(0.0, container - start))
    return start, length


def _cache_key(path: str, probe_tag: int = 0) -> _MediaCacheKey | None:
    try:
        st = os.stat(path)
        return (
            os.path.realpath(path), st.st_dev, st.st_ino,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns, int(probe_tag),
        )
    except OSError:
        return None


def invalidate_media_profile(path: str | None) -> None:
    if not path:
        return
    try:
        rp = os.path.realpath(path)
    except OSError:
        rp = str(path)
    for k in [key for key in _PROFILE_CACHE.keys() if key[0] == rp]:
        _PROFILE_CACHE.pop(k, None)


def clear_media_profile_cache() -> None:
    _PROFILE_CACHE.clear()


def parse_ffprobe_payload(payload: dict[str, Any], path: str) -> dict[str, Any]:
    """Normalize raw ffprobe JSON (`format`, `streams`, `chapters`) into a unified MediaProfile dict."""
    fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
    streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
    raw_chapters = payload.get("chapters") if isinstance(payload.get("chapters"), list) else []

    duration = container_format_duration(fmt)

    width = 0
    height = 0
    vcodec: str | None = None
    pix_fmt: str | None = None
    color_primaries: str | None = None
    color_space: str | None = None
    color_transfer: str | None = None
    bit_depth: int = 0
    r_frame_rate: str | None = None
    avg_frame_rate: str | None = None
    fps: float = 0.0
    vbitrate_bps: float = 0.0
    video_streams: list[dict[str, Any]] = []
    audio_streams: list[dict[str, Any]] = []
    subtitle_streams: list[dict[str, Any]] = []

    primary_video: dict[str, Any] | None = None
    fallback_video: dict[str, Any] | None = None
    media_duration = fallback_duration = 0.0
    for s in streams:
        if not isinstance(s, dict):
            continue
        stype = str(s.get("codec_type") or "").lower()
        disp = s.get("disposition") if isinstance(s.get("disposition"), dict) else {}
        is_attached_pic = stype == "video" and disp.get("attached_pic") == 1
        if duration <= 0.0:
            if stype in ("video", "audio") and not is_attached_pic:
                media_duration = max(media_duration, stream_timeline_extent(s, fmt))
            elif fallback_duration <= 0.0:
                fallback_duration = _parse_duration_any(s.get("duration")) or _tagged_duration(s.get("tags"))

        if stype == "video":
            if not is_attached_pic:
                video_streams.append(s)
                if primary_video is None:
                    primary_video = s
            elif fallback_video is None:
                fallback_video = s
        elif stype == "audio":
            audio_streams.append(s)
        elif stype == "subtitle":
            subtitle_streams.append(s)

    # Without a container duration, a shorter first track (or a subtitle)
    # must not determine the length of the actual audio/video.
    if duration <= 0.0:
        duration = media_duration or fallback_duration

    if primary_video is None and fallback_video is not None:
        primary_video = fallback_video

    def _parse_fps_fraction(val: Any) -> float:
        raw = str(val or "").strip()
        if not raw or raw in ("0/0", "N/A"):
            return 0.0
        if "/" in raw:
            try:
                num, den = raw.split("/", 1)
                n_f, d_f = float(num), float(den)
                if d_f > 0 and n_f > 0:
                    res = n_f / d_f
                    return round(res, 3) if math.isfinite(res) else 0.0
            except (TypeError, ValueError):
                return 0.0
        return round(_parse_pos_float(raw), 3)

    def _infer_bit_depth(vstream: dict[str, Any]) -> int:
        try:
            bprs = int(vstream.get("bits_per_raw_sample") or 0)
            if bprs > 0:
                return bprs
        except (TypeError, ValueError):
            pass
        pf = str(vstream.get("pix_fmt") or "").lower()
        import re as _re

        if _re.search(r"(?:p12|12le|12be)", pf):
            return 12
        if _re.search(r"(?:p10|10le|10be)", pf):
            return 10
        if pf:
            return 8
        return 0

    rotation = 0
    if primary_video is not None:
        vcodec = primary_video.get("codec_name")
        pix_fmt = primary_video.get("pix_fmt")
        color_primaries = primary_video.get("color_primaries")
        color_space = primary_video.get("color_space")
        color_transfer = primary_video.get("color_transfer")
        bit_depth = _infer_bit_depth(primary_video)
        r_frame_rate = primary_video.get("r_frame_rate") or primary_video.get("avg_frame_rate")
        avg_frame_rate = primary_video.get("avg_frame_rate")
        fps = _parse_fps_fraction(primary_video.get("avg_frame_rate")) or _parse_fps_fraction(
            primary_video.get("r_frame_rate")
        )
        vbitrate_bps = _parse_pos_float(primary_video.get("bit_rate"))
        try:
            w = int(primary_video.get("width") or 0)
            h = int(primary_video.get("height") or 0)
            if w > 0 and h > 0:
                width, height = w, h
        except (TypeError, ValueError):
            pass
        v_tags = primary_video.get("tags") if isinstance(primary_video.get("tags"), dict) else {}
        if "rotate" in v_tags:
            try:
                rotation = int(float(v_tags["rotate"]))
            except (TypeError, ValueError):
                rotation = 0
        if not rotation:
            for sd in primary_video.get("side_data_list") or []:
                if isinstance(sd, dict) and "rotation" in sd:
                    try:
                        rotation = int(float(sd["rotation"]))
                        break
                    except (TypeError, ValueError):
                        rotation = 0
        if width > 0 and height > 0 and (abs(rotation) % 180) == 90:
            width, height = height, width

    def _norm_track_list(raw_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out_tracks: list[dict[str, Any]] = []
        for rel_i, st in enumerate(raw_list):
            tags = st.get("tags") if isinstance(st.get("tags"), dict) else {}
            disp = st.get("disposition") if isinstance(st.get("disposition"), dict) else {}
            lang = str(tags.get("language") or tags.get("LANGUAGE") or "und").strip().lower() or "und"
            title = str(tags.get("title") or tags.get("TITLE") or "").strip()
            raw_ch = st.get("channels")
            try:
                ch_val = int(float(raw_ch)) if raw_ch not in (None, "", "N/A") and not isinstance(raw_ch, bool) else 0
            except (TypeError, ValueError):
                ch_val = 0
            out_tracks.append({
                "index": int(st.get("index") if st.get("index") is not None else rel_i),
                "rel_index": rel_i,
                "codec_name": str(st.get("codec_name") or "").lower(),
                "language": lang,
                "title": title,
                "channels": ch_val,
                "bit_rate": _parse_pos_float(st.get("bit_rate")),
                "disposition": {
                    "default": bool(disp.get("default")),
                    "forced": bool(disp.get("forced")),
                    "comment": bool(disp.get("comment")),
                    "hearing_impaired": bool(disp.get("hearing_impaired")),
                    "visual_impaired": bool(disp.get("visual_impaired")),
                },
            })
        return out_tracks

    audio_tracks = _norm_track_list(audio_streams)
    subtitle_tracks = _norm_track_list(subtitle_streams)

    chapters: list[dict[str, Any]] = []
    for idx, ch in enumerate(raw_chapters, start=1):
        if not isinstance(ch, dict):
            continue
        st = _parse_pos_float(ch.get("start_time"))
        en = _parse_pos_float(ch.get("end_time"))
        tags = ch.get("tags") if isinstance(ch.get("tags"), dict) else {}
        title = str(tags.get("title") or f"Chapter {idx}").strip()
        chapters.append({"index": idx, "start": st, "end": en, "title": title})

    try:
        size_bytes = int(fmt.get("size") or (os.path.getsize(path) if os.path.isfile(path) else 0))
    except (OSError, TypeError, ValueError):
        size_bytes = 0

    bitrate_bps = _parse_pos_float(fmt.get("bit_rate"))
    if bitrate_bps <= 0.0 and size_bytes > 0 and duration > 0.0:
        bitrate_bps = (size_bytes * 8.0) / duration

    return {
        "path": str(path),
        "duration": float(duration),
        "width": int(width),
        "height": int(height),
        "rotation": int(rotation),
        "vcodec": vcodec,
        "pix_fmt": pix_fmt,
        "bit_depth": int(bit_depth),
        "color_primaries": color_primaries,
        "color_space": color_space,
        "color_transfer": color_transfer,
        "r_frame_rate": r_frame_rate,
        "avg_frame_rate": avg_frame_rate,
        "fps": float(fps),
        "vbitrate_bps": float(vbitrate_bps),
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "audio_tracks": audio_tracks,
        "subtitle_tracks": subtitle_tracks,
        "chapters": chapters,
        "size_bytes": int(size_bytes),
        "bitrate_bps": float(bitrate_bps),
        "format": fmt,
        "streams": streams,
        "raw": payload,
    }


async def cached_media_profile(path: str) -> dict[str, Any] | None:
    """Read an existing local profile without starting a new FFprobe."""
    raw_path = str(path or "").strip()
    if not raw_path or raw_path.lower().startswith(("http://", "https://")):
        return None
    from bot.utils import os_utils as _os_utils

    runner = getattr(_os_utils, "enshell", None)
    tag = 0 if getattr(runner, "__module__", None) == _os_utils.__name__ else id(runner)
    key = await file_io(_cache_key, raw_path, tag)
    return _PROFILE_CACHE.get(key) if key is not None else None


async def probe_media_profile(
    path: str,
    *,
    timeout: float = 20.0,
    use_cache: bool = True,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Run a single comprehensive ffprobe and cache local files by identity, size, and change timestamps."""
    raw_path = str(path or "").strip()
    is_url = raw_path.lower().startswith(("http://", "https://"))
    if is_url:
        from bot.web.intake import resolve_and_validate_public_http_url

        try:
            raw_path = await resolve_and_validate_public_http_url(
                raw_path, fail_closed_on_dns_error=True
            )
        except Exception as exc:
            if raise_on_error:
                raise
            LOGS.debug(f"[media_profile] Blocked probe URL {raw_path}: {exc}")
            return parse_ffprobe_payload({}, raw_path)
    elif not raw_path or not await file_io(Path(raw_path).is_file):
        return parse_ffprobe_payload({}, raw_path)

    from bot.utils import os_utils as _os_utils

    _enshell = getattr(_os_utils, "enshell", None)
    _probe_tag = 0 if getattr(_enshell, "__module__", None) == _os_utils.__name__ else id(_enshell)
    key = await file_io(_cache_key, raw_path, _probe_tag) if (use_cache and not is_url) else None
    if key is not None and key in _PROFILE_CACHE:
        _PROFILE_CACHE.move_to_end(key)
        return _PROFILE_CACHE[key]

    if key is None:
        return await _probe_media_uncached(raw_path, _enshell, timeout, raise_on_error)

    # A dashboard inspection and the pipeline can miss the same file cache
    # concurrently. Serialize that identity only, without sharing URLs or
    # uncached requests and without making one caller's cancellation global.
    loop = asyncio.get_running_loop()
    slot_key = (loop, key)
    slot = _PROFILE_PROBE_SLOTS.get(slot_key)
    if slot is None:
        slot = _PROFILE_PROBE_SLOTS[slot_key] = _ProbeSlot()
    slot.users += 1
    started = loop.time()
    try:
        try:
            async with asyncio.timeout(timeout):
                await slot.lock.acquire()
        except TimeoutError:
            if raise_on_error:
                raise
            LOGS.debug(f"[media_profile] Waiting for existing ffprobe timed out for {raw_path}")
            return parse_ffprobe_payload({}, raw_path)
        try:
            # The path may now belong to a different file, especially when
            # a prefetched item is promoted while this request waits.
            current_key = await file_io(_cache_key, raw_path, _probe_tag)
            if current_key is None:
                return parse_ffprobe_payload({}, raw_path)
            if current_key in _PROFILE_CACHE:
                _PROFILE_CACHE.move_to_end(current_key)
                return _PROFILE_CACHE[current_key]
            remaining = None if timeout is None else max(0.0, timeout - (loop.time() - started))
            profile = await _probe_media_uncached(raw_path, _enshell, remaining, raise_on_error)
            if (
                (profile["duration"] > 0.0 or profile["streams"])
                and await file_io(_cache_key, raw_path, _probe_tag) == current_key
            ):
                _PROFILE_CACHE[current_key] = profile
                _PROFILE_CACHE.move_to_end(current_key)
                while len(_PROFILE_CACHE) > _CACHE_MAX:
                    _PROFILE_CACHE.popitem(last=False)
            return profile
        finally:
            slot.lock.release()
    finally:
        slot.users -= 1
        if not slot.users and _PROFILE_PROBE_SLOTS.get(slot_key) is slot:
            _PROFILE_PROBE_SLOTS.pop(slot_key, None)


async def _probe_media_uncached(
    raw_path: str, enshell, timeout: float | None, raise_on_error: bool,
) -> dict[str, Any]:
    probe_arg = f"./{raw_path}" if str(raw_path).startswith("-") else raw_path
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-hide_banner",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        probe_arg,
    ]
    try:
        res = await asyncio.wait_for(enshell(cmd), timeout=timeout)
        raw_out = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else ""
        payload = json.loads(raw_out) if raw_out else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception as exc:
        if raise_on_error:
            raise
        LOGS.debug(f"[media_profile] ffprobe failed for {raw_path}: {exc}")
        return parse_ffprobe_payload({}, raw_path)
    return parse_ffprobe_payload(payload, raw_path)


def _recommend_preset_for_inspection(
    category: str,
    *,
    height: int,
    is_hdr: bool,
) -> dict[str, Any]:
    from bot.utils import preset_utils
    from bot.utils.target_size import _extract_numeric_crf

    loaded = preset_utils.load_presets()
    cat = str(category or "general").strip().lower()
    candidates: list[str]
    if cat == "anime":
        candidates = ["anime10", "hevc720_10bit", "hevc720_railway", "fast720"]
    elif is_hdr or height >= 1080:
        candidates = ["hevc720_10bit", "hevc720_railway", "fast720"]
    else:
        candidates = ["hevc720_railway", "fast720", "hevc720_10bit"]

    from bot.utils.analytics_utils import recommend
    best = recommend(cat, height, is_hdr, loaded)
    chosen_name = best["name"] if best else next((c for c in candidates if c in loaded), None)
    if chosen_name is None and loaded:
        chosen_name = next(iter(loaded))

    if chosen_name and chosen_name in loaded:
        entry = loaded[chosen_name]
        cmd = entry.get("command") or ""
        crf_hit = _extract_numeric_crf(cmd)
        raw_crf = crf_hit[1] if crf_hit else (26 if cat == "anime" else 28)
        crf_val = int(raw_crf) if float(raw_crf).is_integer() else round(float(raw_crf), 1)
        summary = entry.get("summary") or preset_utils.summarize_preset_command(cmd)
    else:
        chosen_name = "default"
        crf_val = 26 if cat == "anime" else 28
        summary = "Active FFmpeg template"

    reasons = [f"category={cat}"]
    if best:
        reasons.append(f"Best preset across {best['completed']} similar encodes ({best['efficiency']:.1f}/100)")
    if is_hdr:
        reasons.append("HDR source")
    if height >= 1080:
        reasons.append(f"{height}p source")
    return {
        "preset": chosen_name,
        "crf": crf_val,
        "summary": summary,
        "reason": ", ".join(reasons),
    }


def _format_inspection_html(report: dict[str, Any]) -> str:
    from bot.utils.bot_utils import hbs
    from bot.utils.ui_utils import html_escape

    v = report["video"]
    ch = report["chapters"]
    cls = report["classification"]
    rec = report["recommendation"]
    dur = float(report.get("duration") or 0.0)
    dur_s = (
        f"{int(dur // 3600):02d}:{int((dur % 3600) // 60):02d}:{int(dur % 60):02d}"
        if dur >= 3600
        else f"{int(dur // 60):02d}:{int(dur % 60):02d}"
    )

    lines = [
        f"<b>🔍 Media Inspector</b> · <code>{html_escape(report['filename'])}</code>",
        "",
        "<b>🎞 Video:</b> "
        f"<code>{html_escape(v['codec'] or 'unknown')}</code> · "
        f"<code>{html_escape(v['resolution'])}</code>"
        + (f" · <code>{v['fps']} fps</code>" if v.get("fps") else "")
        + (f" · <code>{v['bit_depth']}-bit</code>" if v.get("bit_depth") else "")
        + f" · <code>{html_escape(v['hdr_label'])}</code>"
        + (f" · <code>{v['bitrate_kbps']} kbps</code>" if v.get("bitrate_kbps") else "")
        + (" · <i>Interlaced</i>" if v.get("interlaced_hint") else ""),
        f"<b>⏱ Duration:</b> <code>{dur_s}</code>"
        + (f" · <b>Size:</b> <code>{html_escape(hbs(report['size_bytes']))}</code>" if report.get("size_bytes") else ""),
    ]

    if report["audio"]:
        aud_parts = []
        for a in report["audio"][:6]:
            ch_lbl = (
                "7.1"
                if a["channels"] >= 8
                else ("5.1" if a["channels"] >= 6 else ("2.0" if a["channels"] == 2 else f"{a['channels']}ch"))
            )
            br = f" {a['bitrate_kbps']}k" if a.get("bitrate_kbps") else ""
            aud_parts.append(f"{a['codec']}/{ch_lbl}/{a['language']}{br}")
        lines.append(f"<b>🔊 Audio ({len(report['audio'])}):</b> <code>{html_escape(', '.join(aud_parts))}</code>")
    else:
        lines.append("<b>🔊 Audio:</b> <code>none</code>")

    if report["subtitles"]:
        sub_parts = [f"{s['codec']}/{s['language']}" for s in report["subtitles"][:8]]
        lines.append(f"<b>💬 Subtitles ({len(report['subtitles'])}):</b> <code>{html_escape(', '.join(sub_parts))}</code>")
    else:
        lines.append("<b>💬 Subtitles:</b> <code>none</code>")

    ch_note = f"{ch['count']}"
    if ch["op_ed_count"]:
        ch_note += f" ({ch['op_ed_count']} OP/ED/Intro/Outro)"
    lines.append(f"<b>📑 Chapters:</b> <code>{html_escape(ch_note)}</code>")

    lines.append(
        f"<b>🏷 Category:</b> <code>{html_escape(cls['category'])}</code> · "
        f"<b>Recommended:</b> <code>{html_escape(rec['preset'])}</code> (CRF <code>{rec['crf']}</code>)"
    )
    if rec.get("summary"):
        lines.append(f"<i>{html_escape(rec['summary'])}</i>")
    return "\n".join(lines)


async def build_media_inspection(
    filepath: str,
    *,
    filename: str | None = None,
    profile: dict[str, Any] | None = None,
    chapters: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build structured JSON + formatted HTML pre-encode inspection report for a media file."""
    from bot.config import _bot
    from bot.utils.content_classifier import classify
    from bot.utils.frame_selection import _EXCLUDED_CHAPTER_RE, extract_video_chapters
    from bot.utils.video_filters import is_hdr_profile

    prof = (
        profile
        if isinstance(profile, dict)
        else await probe_media_profile(filepath, raise_on_error=True)
    )
    disp_name = str(filename or os.path.basename(str(filepath or "")) or "media")

    vstreams = prof.get("video_streams") or []
    pv = vstreams[0] if vstreams and isinstance(vstreams[0], dict) else {}
    field_order = str(pv.get("field_order") or "").strip().lower()
    interlaced_hint = field_order in ("tt", "bb", "tb", "bt")

    width = int(prof.get("width") or 0)
    height = int(prof.get("height") or 0)
    resolution = f"{width}x{height}" if (width > 0 and height > 0) else "unknown"
    is_hdr = bool(is_hdr_profile(prof))
    trc = str(prof.get("color_transfer") or "").strip().lower()
    hdr_label = "HLG" if trc in ("arib-std-b67", "hlg") else ("HDR10" if is_hdr else "SDR")

    v_bps = float(prof.get("vbitrate_bps") or prof.get("bitrate_bps") or 0.0)
    bitrate_kbps = int(round(v_bps / 1000.0)) if v_bps > 0 else 0

    audio_list = []
    for a in prof.get("audio_tracks") or []:
        if not isinstance(a, dict):
            continue
        abps = float(a.get("bit_rate") or 0.0)
        audio_list.append(
            {
                "index": int(a.get("index", 0)),
                "codec": str(a.get("codec_name") or "unknown"),
                "channels": int(a.get("channels") or 0),
                "language": str(a.get("language") or "und"),
                "bitrate_kbps": int(round(abps / 1000.0)) if abps > 0 else 0,
            }
        )

    sub_list = []
    for s in prof.get("subtitle_tracks") or []:
        if not isinstance(s, dict):
            continue
        sub_list.append(
            {
                "index": int(s.get("index", 0)),
                "codec": str(s.get("codec_name") or "unknown"),
                "language": str(s.get("language") or "und"),
                "title": str(s.get("title") or ""),
            }
        )

    ch_list = (
        list(chapters)
        if chapters is not None
        else (
            list(prof.get("chapters") or [])
            if "chapters" in prof
            else (await extract_video_chapters(filepath) if await asyncio.to_thread(os.path.isfile, str(filepath or "")) else [])
        )
    )
    op_ed = [
        {"start": c.get("start", 0.0), "end": c.get("end", 0.0), "title": c.get("title", "")}
        for c in ch_list
        if isinstance(c, dict) and _EXCLUDED_CHAPTER_RE.search(str(c.get("title") or ""))
    ]

    cat, conf_score = classify(
        disp_name, prof, overrides=getattr(_bot, "classifier_overrides", None)
    )
    rec = await asyncio.to_thread(_recommend_preset_for_inspection, cat, height=height, is_hdr=is_hdr)

    report: dict[str, Any] = {
        "filename": disp_name,
        "duration": round(float(prof.get("duration") or 0.0), 2),
        "size_bytes": int(prof.get("size_bytes") or 0),
        "video": {
            "codec": str(prof.get("vcodec") or ""),
            "width": width,
            "height": height,
            "resolution": resolution,
            "fps": float(prof.get("fps") or 0.0),
            "bit_depth": int(prof.get("bit_depth") or 0),
            "is_hdr": is_hdr,
            "hdr_label": hdr_label,
            "bitrate_kbps": bitrate_kbps,
            "interlaced_hint": interlaced_hint,
        },
        "audio": audio_list,
        "subtitles": sub_list,
        "chapters": {
            "count": len(ch_list),
            "op_ed_count": len(op_ed),
            "op_ed_titles": [c["title"] for c in op_ed],
            "items": ch_list[:16],
        },
        "classification": {
            "category": str(cat),
            "confidence": round(float(conf_score), 2),
        },
        "recommendation": rec,
    }
    report["html"] = _format_inspection_html(report)
    return report


def build_queue_meta_inspection(
    name: str,
    meta: dict[str, Any] | None,
    *,
    preset_name: str | None = None,
    preset_summary: str = "",
) -> dict[str, Any]:
    """Build an inspection payload from queued metadata when the file is not yet downloaded locally."""
    from bot.config import _bot
    from bot.utils.content_classifier import classify
    from bot.utils.history_utils import _coerce_nonneg_int

    m = dict(meta or {})
    height = _coerce_nonneg_int(m.get("height"))
    width = _coerce_nonneg_int(m.get("width"))
    resolution = f"{width}x{height}" if (width > 0 and height > 0) else (f"{height}p" if height > 0 else "pending probe")
    cat = str(m.get("category") or "").strip().lower()
    conf_score = 1.0 if cat else 0.0
    if not cat:
        cat, conf_score = classify(
            str(name or ""),
            {"width": width, "height": height, "fps": _parse_pos_float(m.get("fps")), "format": {}},
            overrides=getattr(_bot, "classifier_overrides", None),
        )
    rec = _recommend_preset_for_inspection(cat, height=height, is_hdr=bool(m.get("is_hdr")))
    if preset_name:
        rec["assigned_preset"] = preset_name
        if preset_summary:
            rec["assigned_summary"] = preset_summary

    report: dict[str, Any] = {
        "filename": str(name or "queued_media"),
        "duration": round(_parse_pos_float(m.get("media_seconds")), 2),
        "size_bytes": _coerce_nonneg_int(m.get("size_bytes")),
        "video": {
            "codec": str(m.get("vcodec") or m.get("codec") or "pending"),
            "width": width,
            "height": height,
            "resolution": resolution,
            "fps": _parse_pos_float(m.get("fps")),
            "bit_depth": _coerce_nonneg_int(m.get("bit_depth")),
            "is_hdr": bool(m.get("is_hdr")),
            "hdr_label": "HDR" if m.get("is_hdr") else "Pending",
            "bitrate_kbps": _coerce_nonneg_int(m.get("bitrate_kbps")),
            "interlaced_hint": False,
        },
        "audio": [],
        "subtitles": [],
        "chapters": {"count": 0, "op_ed_count": 0, "op_ed_titles": [], "items": []},
        "classification": {"category": cat, "confidence": round(float(conf_score), 2)},
        "recommendation": rec,
    }
    report["html"] = _format_inspection_html(report)
    return report


async def inspect_local_media(path):
    """Probe bounded metadata from a local file without following playlists or remote URLs."""
    probe_arg = str(path)
    if probe_arg.startswith("-"):
        probe_arg = f"./{probe_arg}"
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mpegts,mpeg,avi,flv,asf,ogg,mp3,aac,flac,wav",
        "-show_format", "-show_streams", "-show_chapters", "-of", "json", probe_arg,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    completed = False
    try:
        async with asyncio.timeout(15):
            try:
                await proc.stdout.readexactly(2 << 20)
            except asyncio.IncompleteReadError as exc:
                raw = exc.partial
            else:
                raise ValueError("Probe metadata too large")
            await proc.wait()
            completed = True
    finally:
        if not completed:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

            async def drain():
                # Drain in chunks, including if the child exited but still
                # has buffered output following an over-limit response.
                while await proc.stdout.read(65536):
                    pass
                await proc.wait()

            cleanup = asyncio.create_task(drain())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                # Do not leave a local probe operating after its temporary
                # source or media admission owner is released.
                completion = asyncio.gather(cleanup, return_exceptions=True)
                while not completion.done():
                    try:
                        await asyncio.shield(completion)
                    except asyncio.CancelledError:
                        continue
                raise

    def parse():
        return parse_ffprobe_payload(json.loads(raw), str(path))

    profile = await asyncio.to_thread(parse)
    if not profile.get("streams"):
        raise ValueError("No readable streams in sampled media")
    return profile
