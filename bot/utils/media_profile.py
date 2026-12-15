"""Unified single-probe MediaProfile cache eliminating redundant ffprobe spawns across the pipeline."""

from __future__ import annotations

from collections import OrderedDict
import json
import math
import os
from pathlib import Path
from typing import Any, Optional

from bot import LOGS

_CACHE_MAX = 64
_PROFILE_CACHE: "OrderedDict[tuple[str, int, int, int], dict[str, Any]]" = OrderedDict()


def _parse_pos_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if (math.isfinite(parsed) and parsed > 0.0) else 0.0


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


def _cache_key(path: str, probe_tag: int = 0) -> Optional[tuple[str, int, int, int]]:
    try:
        st = os.stat(path)
        return (os.path.realpath(path), int(st.st_size), int(st.st_mtime_ns), int(probe_tag))
    except OSError:
        return None


def invalidate_media_profile(path: Optional[str]) -> None:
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

    duration = _parse_duration_any(fmt.get("duration"))
    if duration <= 0.0:
        fmt_tags = fmt.get("tags") if isinstance(fmt.get("tags"), dict) else {}
        for tk, tv in fmt_tags.items():
            if str(tk).upper().startswith("DURATION"):
                duration = _parse_duration_any(tv)
                if duration > 0.0:
                    break

    width = 0
    height = 0
    vcodec: Optional[str] = None
    pix_fmt: Optional[str] = None
    color_primaries: Optional[str] = None
    color_space: Optional[str] = None
    color_transfer: Optional[str] = None
    bit_depth: int = 0
    r_frame_rate: Optional[str] = None
    avg_frame_rate: Optional[str] = None
    fps: float = 0.0
    vbitrate_bps: float = 0.0
    video_streams: list[dict[str, Any]] = []
    audio_streams: list[dict[str, Any]] = []
    subtitle_streams: list[dict[str, Any]] = []

    primary_video: Optional[dict[str, Any]] = None
    fallback_video: Optional[dict[str, Any]] = None
    for s in streams:
        if not isinstance(s, dict):
            continue
        stype = str(s.get("codec_type") or "").lower()
        if duration <= 0.0:
            sdur = _parse_duration_any(s.get("duration"))
            if sdur <= 0.0:
                s_tags = s.get("tags") if isinstance(s.get("tags"), dict) else {}
                for tk, tv in s_tags.items():
                    if str(tk).upper().startswith("DURATION"):
                        sdur = _parse_duration_any(tv)
                        if sdur > 0.0:
                            break
            if sdur > 0.0:
                duration = sdur

        if stype == "video":
            disp = s.get("disposition") if isinstance(s.get("disposition"), dict) else {}
            is_attached_pic = bool(disp.get("attached_pic") == 1)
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

    if primary_video is None and fallback_video is not None:
        primary_video = fallback_video
        video_streams.append(fallback_video)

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
        if any(tok in pf for tok in ("12le", "12be", "p12", "12")):
            return 12
        if any(tok in pf for tok in ("10le", "10be", "p10", "10")):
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
            out_tracks.append({
                "index": int(st.get("index") if st.get("index") is not None else rel_i),
                "rel_index": rel_i,
                "codec_name": str(st.get("codec_name") or "").lower(),
                "language": lang,
                "title": title,
                "channels": int(st.get("channels") or 0),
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


async def probe_media_profile(
    path: str,
    *,
    timeout: float = 20.0,
    use_cache: bool = True,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Run a single comprehensive ffprobe and cache result by (realpath, size, mtime_ns)."""
    if not path or not Path(path).is_file():
        return parse_ffprobe_payload({}, str(path or ""))

    from bot.utils import os_utils as _os_utils

    _enshell = getattr(_os_utils, "enshell", None)
    _probe_tag = 0 if getattr(_enshell, "__module__", None) == _os_utils.__name__ else id(_enshell)
    key = _cache_key(path, _probe_tag) if use_cache else None
    if key is not None and key in _PROFILE_CACHE:
        _PROFILE_CACHE.move_to_end(key)
        return _PROFILE_CACHE[key]

    enshell = _enshell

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
        str(path),
    ]
    try:
        import asyncio

        res = await asyncio.wait_for(enshell(cmd), timeout=timeout)
        raw_out = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else ""
        payload = json.loads(raw_out) if raw_out else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception as exc:
        if raise_on_error:
            raise
        LOGS.debug(f"[media_profile] ffprobe failed for {path}: {exc}")
        return parse_ffprobe_payload({}, str(path))

    profile = parse_ffprobe_payload(payload, str(path))
    if key is not None and (profile["duration"] > 0.0 or profile["streams"]):
        _PROFILE_CACHE[key] = profile
        _PROFILE_CACHE.move_to_end(key)
        while len(_PROFILE_CACHE) > _CACHE_MAX:
            _PROFILE_CACHE.popitem(last=False)
    return profile
