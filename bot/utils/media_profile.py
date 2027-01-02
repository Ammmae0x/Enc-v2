"""Unified single-probe MediaProfile cache eliminating redundant ffprobe spawns across the pipeline."""

from __future__ import annotations

from bot.utils.file_io import file_io
from bot.utils.process_lifecycle import reap_child, spawn_child
import asyncio
import json
import math
import os
import stat
import sys
from itertools import chain
from collections import OrderedDict
from pathlib import Path
from typing import Any

from bot import LOGS
from bot.utils.media_timing import (
    _parse_pos_float as _parse_pos_float,
    _parse_duration_any as _parse_duration_any,
    _tagged_duration as _tagged_duration,
    container_format_duration as container_format_duration,
    stream_timeline_extent as stream_timeline_extent,
    visual_track_duration as visual_track_duration,
    visual_track_start_offset as visual_track_start_offset,
    visual_track_seek_window as visual_track_seek_window,
)

_CACHE_MAX = 64
# Probe output is individually bounded, but parsed JSON and derived objects
# can accumulate across 64 unrelated files. Limit estimated cache-owned
# data on top of entry count without truncating results returned to callers.
_CACHE_BYTES_MAX = 16 * 1024 * 1024
_MediaCacheKey = tuple[str, int, int, int, int, int, int]
_PROFILE_CACHE: OrderedDict[_MediaCacheKey, dict[str, Any]] = OrderedDict()
_PROFILE_CACHE_WEIGHTS: dict[_MediaCacheKey, int] = {}


def _cache_weight(key: _MediaCacheKey, profile: dict[str, Any]) -> int:
    # The normalized profile shares containers with its raw JSON. Count
    # each container once, while conservatively counting scalar references
    # separately. Iterators avoid building another list of large metadata.
    seen = set()
    stack = [iter((key, profile))]
    total = 0
    while stack:
        try:
            value = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if isinstance(value, (dict, list, tuple)):
            ident = id(value)
            if ident in seen:
                continue
            seen.add(ident)
            stack.append(iter(chain.from_iterable(value.items())) if isinstance(value, dict) else iter(value))
        total += sys.getsizeof(value)
        if total > _CACHE_BYTES_MAX:
            break
    return total


def _drop_cached_profile(key: _MediaCacheKey) -> None:
    _PROFILE_CACHE.pop(key, None)
    _PROFILE_CACHE_WEIGHTS.pop(key, None)


def _remember_profile(key: _MediaCacheKey, profile: dict[str, Any], weight: int) -> None:
    # Any prior identity of the same path is obsolete, even when the new
    # result is too large to cache. Preserve unrelated entries in that case.
    for stale in tuple(_PROFILE_CACHE):
        if stale[0] == key[0] and stale[1:-1] != key[1:-1]:
            _drop_cached_profile(stale)
    if weight > _CACHE_BYTES_MAX:
        return
    _PROFILE_CACHE[key] = profile
    _PROFILE_CACHE_WEIGHTS[key] = weight
    _PROFILE_CACHE.move_to_end(key)
    retained = sum(_PROFILE_CACHE_WEIGHTS.values())
    while len(_PROFILE_CACHE) > _CACHE_MAX or retained > _CACHE_BYTES_MAX:
        oldest, _ = _PROFILE_CACHE.popitem(last=False)
        retained -= _PROFILE_CACHE_WEIGHTS.pop(oldest)


class _ProbeSlot:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


_PROFILE_PROBE_SLOTS: dict[tuple[asyncio.AbstractEventLoop, _MediaCacheKey], _ProbeSlot] = {}


def source_trim_offset(decisions: Any) -> float:
    """Resolve a valid source seek offset from optional legacy trim metadata."""
    if not hasattr(decisions, "get"):
        return 0.0
    value = decisions.get("source_offset")
    if value is None:
        trim = decisions.get("trim")
        value = trim[0] if isinstance(trim, (list, tuple)) and trim else 0
    return 0.0 if isinstance(value, bool) else _parse_pos_float(value)


def _cache_key(path: str, probe_tag: int = 0) -> _MediaCacheKey | None:
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (
            os.path.realpath(path), st.st_dev, st.st_ino,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns, int(probe_tag),
        )
    except OSError:
        return None


def _weigh_current_profile(path: str, probe_tag: int, key: _MediaCacheKey, profile: dict[str, Any]):
    weight = _cache_weight(key, profile)
    return _cache_key(path, probe_tag), weight


def invalidate_media_profile(path: str | None) -> None:
    if not path:
        return
    try:
        rp = os.path.realpath(path)
    except OSError:
        rp = str(path)
    for k in [key for key in _PROFILE_CACHE.keys() if key[0] == rp]:
        _drop_cached_profile(k)


def clear_media_profile_cache() -> None:
    _PROFILE_CACHE.clear()
    _PROFILE_CACHE_WEIGHTS.clear()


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
        except (TypeError, ValueError, OverflowError):
            pass
        pf = str(vstream.get("pix_fmt") or "").lower()
        if not pf:
            return 0
        import re as _re

        # FFmpeg pixel format names encode component depth, not always
        # total bits per pixel. Planar/semi-planar formats use depth
        # suffixes; packed RGB/YUV exceptions use aggregate-width names.
        # Bayer16 names describe packed samples rather than 16-bit RGB
        # components, so preserve their previous ordinary classification.
        if pf.startswith("bayer_"):
            return 8
        packed = {
            "nv20": 10, "xv30": 10, "v30x": 10, "xv36": 12,
            "rgb48": 16, "bgr48": 16, "rgba64": 16, "bgra64": 16,
            "ayuv64": 16, "xv48": 16, "rgb96": 32, "rgba128": 32,
        }
        match = _re.fullmatch(r"([a-z0-9]+)(?:le|be)", pf)
        if match and match[1] in packed:
            return packed[match[1]]
        match = _re.search(
            r"(?:p(9|10|12|14|16|32)(?:msb)?(?:le|be)?|(9|10|12|14|16|32)(?:msb)?(?:le|be))$",
            pf,
        )
        return int(match[1] or match[2]) if match else 8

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
            except (TypeError, ValueError, OverflowError):
                rotation = 0
        if not rotation:
            for sd in primary_video.get("side_data_list") or []:
                if isinstance(sd, dict) and "rotation" in sd:
                    try:
                        rotation = int(float(sd["rotation"]))
                        break
                    except (TypeError, ValueError, OverflowError):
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
            if not title and st.get("codec_type") == "subtitle" and st.get("codec_name") in ("mov_text", "text"):
                # MP4 text subtitles carry user-visible titles in the handler
                # name; leave generic muxer defaults and unrelated tracks alone.
                handler = tags.get("handler_name") or tags.get("HANDLER_NAME")
                if isinstance(handler, str):
                    handler = handler.strip()
                    if handler.casefold().replace(" ", "") not in ("subtitlehandler", "texthandler", "timedtexthandler"):
                        title = handler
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
    if key is None:
        return None
    # A cache-only consumer is still a real access. Keep the hot profile
    # recent just as probe_media_profile does, without starting any probe.
    try:
        profile = _PROFILE_CACHE[key]
        _PROFILE_CACHE.move_to_end(key)
    except KeyError:
        return None
    return profile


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
    elif not raw_path or (not use_cache and not await file_io(Path(raw_path).is_file)):
        return parse_ffprobe_payload({}, raw_path)

    from bot.utils import os_utils as _os_utils

    _enshell = getattr(_os_utils, "enshell", None)
    _probe_tag = 0 if getattr(_enshell, "__module__", None) == _os_utils.__name__ else id(_enshell)
    key = await file_io(_cache_key, raw_path, _probe_tag) if (use_cache and not is_url) else None
    # In the ordinary local cache path the identity stat already confirms
    # a regular file. Do not dispatch another is_file stat/thread hop first.
    if use_cache and not is_url and key is None:
        return parse_ffprobe_payload({}, raw_path)
    if key is not None and key in _PROFILE_CACHE:
        _PROFILE_CACHE.move_to_end(key)
        return _PROFILE_CACHE[key]

    if key is None:
        return await _probe_media_uncached(raw_path, _enshell, timeout, raise_on_error)

    # A dashboard inspection and the pipeline can miss the same file cache
    # concurrently. Serialize that identity only, without sharing URLs or
    # uncached requests and without making one caller's cancellation global.
    loop = asyncio.get_running_loop()
    started = loop.time()
    while True:
        slot_key = (loop, key)
        slot = _PROFILE_PROBE_SLOTS.get(slot_key)
        if slot is None:
            slot = _PROFILE_PROBE_SLOTS[slot_key] = _ProbeSlot()
        slot.users += 1
        try:
            try:
                remaining = None if timeout is None else max(0.0, timeout - (loop.time() - started))
                if remaining == 0.0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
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
                if current_key != key:
                    # Release the obsolete slot before joining the current
                    # identity. Otherwise a waiter and a fresh request can
                    # both launch ffprobe for the same replacement file.
                    # The original deadline covers every identity transition.
                    key = current_key
                    continue
                remaining = None if timeout is None else max(0.0, timeout - (loop.time() - started))
                profile = await _probe_media_uncached(raw_path, _enshell, remaining, raise_on_error)
                if profile["duration"] > 0.0 or profile["streams"]:
                    # Size estimation only runs on a local cache miss, in
                    # the same worker hop as the last identity recheck.
                    verified, weight = await file_io(
                        _weigh_current_profile, raw_path, _probe_tag, current_key, profile,
                    )
                    if verified == current_key:
                        _remember_profile(current_key, profile, weight)
                return profile
            finally:
                slot.lock.release()
        finally:
            slot.users -= 1
            if not slot.users and _PROFILE_PROBE_SLOTS.get(slot_key) is slot:
                _PROFILE_PROBE_SLOTS.pop(slot_key, None)

def _av1_probe_decode_error(stderr):
    """Recognize definite AV1 bitstream errors without retaining stderr."""
    if not isinstance(stderr, str):
        return False
    markers = (
        "zero_bit out of range",
        "Invalid repeated frame header OBU",
        "Failed to parse temporal unit",
    )
    return any(
        line.startswith(("[libdav1d @", "[libaom-av1 @", "[av1 @"))
        and any(marker in line for marker in markers)
        for line in stderr.splitlines()
    )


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
        # A failed ffprobe can emit partial JSON before exiting. Do not
        # treat that metadata as proof of a valid encoded output or cache it.
        proc = res[0] if isinstance(res, (list, tuple)) and res else None
        returncode = proc if type(proc) is int else getattr(proc, "returncode", None)
        if type(returncode) is int and returncode != 0:
            raise RuntimeError(f"ffprobe exited with status {returncode}")
        raw_out = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else ""
        payload = json.loads(raw_out) if raw_out else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception as exc:
        if raise_on_error:
            raise
        LOGS.debug(f"[media_profile] ffprobe failed for {raw_path}: {exc}")
        return parse_ffprobe_payload({}, raw_path)
    profile = parse_ffprobe_payload(payload, raw_path)
    # ffprobe may exit successfully and return stream metadata despite an
    # AV1 decoder reporting invalid temporal units. Preserve only the
    # fixed diagnostic, not raw stderr, for output validation callers.
    if (profile.get("vcodec") == "av1" and isinstance(res, (list, tuple))
            and len(res) >= 3 and _av1_probe_decode_error(res[2])):
        profile["av1_decode_error"] = True
    fmt = profile["format"]
    if "matroska" in str(fmt.get("format_name", "")) and "://" not in raw_path:
        try:
            async with asyncio.timeout(4 if timeout is None else min(4, timeout)):
                await _probe_delayed_matroska_pictures(profile, probe_arg)
        except TimeoutError:
            pass
    return profile


async def _probe_delayed_matroska_pictures(profile, path):
    """Bound packet reads around delayed/nonzero-origin tracks without decoding."""
    from bot.utils.media_sampling import run
    from bot.utils.media_timing import matroska_nonzero_timestamp_origin, measured_picture_span

    async def packets(index, interval):
        try:
            output = await run(
                "-protocol_whitelist", "file", "-select_streams", str(index),
                "-read_intervals", interval, "-show_packets",
                "-show_entries", "packet=pts_time,duration_time", "-of", "json", path,
                probe=True, required=True, timeout=2,
            )
            return json.loads(output).get("packets", [])
        except (OSError, ValueError, RuntimeError, TimeoutError):
            return []

    for track in profile["video_streams"][:8]:
        start, length = measured_picture_span(profile, track)
        if length or type(track.get("index")) is not int:
            continue
        if not start and not matroska_nonzero_timestamp_origin(profile, track):
            continue
        origin = float(profile["format"]["start_time"])
        first_pts = origin + start
        hint = _tagged_duration(track.get("tags")) or profile["duration"]
        # A Matroska tag can be an absolute end or a relative duration.
        # Try the earliest plausible ending first, then the alternate.
        first = await packets(track["index"], "%+#64")
        head = [float(p["pts_time"]) for p in first if p.get("pts_time") not in (None, "N/A")]
        if head:
            first_pts = min(head)
        seek_points = sorted({max(first_pts, end_hint - 3)
                              for end_hint in (hint, first_pts + hint) if end_hint > first_pts})
        if first_pts not in seek_points:
            seek_points.append(first_pts)
        for seek in seek_points:
            tail = await packets(track["index"], f"{seek:.3f}%+#1024")
            if not tail or len(tail) >= 1024:
                continue
            track_end = max((
                float(p["pts_time"]) + _parse_pos_float(p.get("duration_time"))
                for p in tail if p.get("pts_time") not in (None, "N/A")
            ), default=0)
            if track_end > first_pts:
                track["picture_duration"] = track_end - first_pts
                break


def _measured_av1_alternative(profile, category, loaded, builtins):
    """Advisory choice only, for the measured neutral source geometries.

    Never switch a user's assigned preset, infer a local probe from pending
    queue metadata or recommend a customized command as a measured built-in.
    """
    if not isinstance(profile, dict):
        return None
    fps = profile.get("fps")
    if type(fps) not in (int, float) or not 23.9 <= fps <= 30:
        return None
    if profile.get("rotation") not in (None, 0) or profile.get("is_hdr"):
        return None
    if category in {"anime", "screencast"}:
        # Screen/content-specific compression behavior was different.
        return None
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        return None
    if str(streams[0].get("field_order") or "").lower() in {"tt", "bb", "tb", "bt"}:
        return None
    if streams[0].get("sample_aspect_ratio") not in (None, "1:1", "N/A"):
        return None
    from bot.utils.av1_admission import is_hd_hevc10_bt709_source

    geometry = (profile.get("width"), profile.get("height"))
    codec, pix, depth = profile.get("vcodec"), profile.get("pix_fmt"), profile.get("bit_depth")
    deep_hd = is_hd_hevc10_bt709_source(profile)

    def unchanged_stock(preset_name):
        entry, builtin = loaded.get(preset_name), builtins.get(preset_name)
        return (isinstance(entry, dict) and isinstance(builtin, dict) and not entry.get("custom")
                and entry.get("command") == builtin.get("command"))

    name = "av1_railway720_fast"
    crf = 38
    choices = []
    if geometry == (1920, 1080) and codec == "h264" and pix == "yuv420p" and depth in (None, 8):
        # An independent 24fps fixture lost mean and per-frame quality even
        # with P8/38. Cadence alone is not the cause, but the favorable
        # 30fps evidence does not justify an advisory for the wider range.
        # Keep every preset available for explicit selection and leave the
        # separately measured allocation thresholds unchanged.
        if fps < 29.9:
            return None
        reason = "Speed option for measured 1080p SDR; LP2 only with sufficient RAM, LP1 for tighter memory."
        comparison = (
            "30fps 180s neutral and 36s mixed tests: LP2 took 42–44% less time, "
            "14–16% smaller, higher mean VMAF; some sampled frames had lower VMAF. "
            "An independent 30fps 12s LP1 test had lower mean VMAF and 17/120 samples lost >2 points."
        )
        # Measured alternatives are advisory. Never show a deleted or
        # customized named command as the version we actually benchmarked.
        choices = [
            {
                "preset": "av1_railway720", "crf": 40, "label": "Compression",
                "comparison": (
                    "180s neutral: LP2 took 36% less time, 25% smaller. "
                    "36s mixed LP1: 23% smaller; two of 180 sampled frames lost >2 VMAF points."
                ),
            },
            {
                "preset": "av1_railway720_hq", "crf": 38, "label": "Fidelity",
                "comparison": (
                    "36s mixed LP1: 12% less time, 6% smaller, mean VMAF 95.41 vs 94.23; "
                    "no sampled frame lost >2 VMAF points. "
                    "An independent 30fps 12s LP1 test had higher mean VMAF but 10/120 samples lost >2 points."
                ),
            },
            {
                "preset": "av1_railway720_hq_lowmem", "crf": 38, "label": "HQ lower RAM",
                "comparison": (
                    "18s, 24s and 60s 30fps tests: mini-GOP16 LP2 saved 53–77 MiB "
                    "and 2–6% output size versus ordinary HQ LP2 with similar time. "
                    "No paired sample lost >2 VMAF points versus HQ, not a guarantee versus x265. "
                    "180s mixed LP1: 46% less time and 7% smaller than x265; "
                    "one of 900 paired samples lost >2 VMAF points. "
                    "LP1 used 158 MiB less peak RSS and 5% less time than LP2 "
                    "with equal size and sampled quality in that test."
                ),
            },
        ]
    elif deep_hd:
        if fps < 29.9:
            return None
        name = "av1_railway720_hq_lowmem"
        reason = (
            "Quality-oriented option for measured 1080p BT.709 HEVC10 near 30fps; "
            "LP1 uses less RAM. Compare size and fidelity on the actual source."
        )
        comparison = (
            "60s repeated neutral LP1: 42% less time, 2.8% smaller than x265, "
            "mean VMAF 95.76 vs 94.60; no sampled frame lost >2 VMAF points. "
            "30s independent test: 5.6% larger, 2/150 sampled frames lost >2 points."
        )
        choices = [{
            "preset": "av1_railway720_fast", "crf": 38, "label": "Speed",
            "comparison": (
                "60s repeated neutral LP1: 49% less time, 9.6% smaller, "
                "but 15/300 sampled frames lost >2 VMAF points. "
                "30s test: 9/150 such losses. LP2 uses more RAM."
            ),
        }]
    elif geometry == (3840, 2160) and codec == "hevc" and pix == "yuv420p10le" and depth in (None, 10):
        reason = "4K 10-bit SDR source; use bounded LP1 on 1 GiB to avoid unnecessary allocation."
        comparison = "60s neutral test: 18% less encode time, 34% smaller, higher mean VMAF at LP1."
    elif geometry == (3840, 2160) and codec == "hevc" and pix == "yuv420p" and depth in (None, 8):
        reason = "4K SDR source downscaled to 720p; keep the conservative memory budget."
        comparison = "60s neutral test: 4% less encode time, 34% smaller, higher mean VMAF at LP1; LP2 was slower."
        if unchanged_stock("av1_railway720_uhd8"):
            choices = [{
                "preset": name, "crf": crf, "label": "Fast",
                "comparison": comparison,
            }]
            name = "av1_railway720_uhd8"
            reason = (
                "Measured UHD HEVC 8-bit option: one decoder thread and LP1, "
                "same P9/38 output as the two-decoder Fast option."
            )
            comparison = (
                "60s 30fps: one decoder took 105s vs 131s; 24s 24fps: 36.5s vs 36.8s. "
                "Identical packets within each test, less CPU/RAM. 60s AV1 output 34% smaller "
                "than the x265 reference with higher mean VMAF."
            )
    elif geometry == (2160, 3840) and codec == "h264" and pix == "yuv420p" and depth in (None, 8):
        name, crf = "av1_railway720", 40
        reason = "Portrait 4K SDR source; balanced P8 preserves aspect ratio. LP1 saves RAM for similar speed."
        comparison = ("60s neutral 30fps test: LP1 took 11% less time, 45% smaller, "
                      "higher mean VMAF; no sampled frame lost >1 VMAF point.")
    else:
        return None
    if not unchanged_stock(name):
        return None
    result = {
        "preset": name, "crf": crf, "reason": reason, "comparison": comparison,
        "caveat": (
            "Local synthetic comparison against x265 fast CRF26 with the same 720p filter; "
            "not a production prediction or every-frame quality guarantee."
        ),
    }
    if geometry == (1920, 1080) and codec == "h264":
        result["caveat"] += (
            " An independent 24fps 1080p fixture had lower mean and per-frame VMAF "
            "at P8/40, P9/38 and P8/38; compare quality on the actual source before switching."
        )
    elif deep_hd:
        result["caveat"] += (
            " HEVC10 results are from two neutral near-30fps fixtures, including one repeated clip; "
            "compare quality and size on the actual source before switching."
        )
    other_presets = [item for item in choices if unchanged_stock(item["preset"])]
    if other_presets:
        result["other_presets"] = other_presets
    return result


def _recommend_preset_for_inspection(
    category: str,
    *,
    height: int,
    is_hdr: bool,
    source_profile=None,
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
    recommendation = {
        "preset": chosen_name,
        "crf": crf_val,
        "summary": summary,
        "reason": ", ".join(reasons),
    }
    if not is_hdr:
        alternative = _measured_av1_alternative(source_profile, cat, loaded, preset_utils.BUILTIN_PRESETS)
        if alternative is not None:
            recommendation["av1_alternative"] = alternative
    return recommendation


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
    av1 = rec.get("av1_alternative")
    if isinstance(av1, dict):
        lines.extend([
            f"<b>AV1 alternative (optional):</b> <code>{html_escape(av1['preset'])}</code> (CRF {av1['crf']})",
            html_escape(av1["reason"]),
            html_escape(av1["comparison"]),
            f"<i>{html_escape(av1['caveat'])}</i>",
        ])
        for choice in av1.get("other_presets", []):
            lines.extend([
                f"<b>AV1 {html_escape(choice['label'].lower())} option:</b> "
                f"<code>{html_escape(choice['preset'])}</code> (CRF {choice['crf']})",
                html_escape(choice["comparison"]),
            ])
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
    rec = await asyncio.to_thread(
        _recommend_preset_for_inspection, cat, height=height, is_hdr=is_hdr,
        source_profile=prof,
    )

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
    proc = await spawn_child(asyncio.create_subprocess_exec,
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
            await reap_child(proc, drain=True)

    def parse():
        return parse_ffprobe_payload(json.loads(raw), str(path))

    profile = await asyncio.to_thread(parse)
    if not profile.get("streams"):
        raise ValueError("No readable streams in sampled media")
    return profile

