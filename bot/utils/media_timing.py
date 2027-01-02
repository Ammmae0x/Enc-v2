"""Pure primary-track timing helpers shared by media probing and offline evaluation."""
import math
import re
from typing import Any


def _parse_pos_float(val: Any) -> float:
    if val is None:
        return 0.0
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if (math.isfinite(parsed) and parsed > 0.0) else 0.0


def _parse_duration_any(val: Any) -> float:
    # A legacy boolean flag cannot establish a measured duration.
    if isinstance(val, bool):
        return 0.0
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


def _primary_picture(meta):
    return next((track for track in meta.get("video_streams") or ()
                 if isinstance(track, dict) and not (track.get("disposition") or {}).get("attached_pic")), {})


def visual_track_duration(meta: dict[str, Any]) -> float:
    """Prefer the primary picture length to a longer audio-only tail."""
    track = _primary_picture(meta)
    start, duration = measured_picture_span(meta, track)
    if duration:
        return duration
    # On metadata-only profiles the track tag is an end-time hint.
    extent = _tagged_duration(track.get("tags")) or _parse_duration_any(meta.get("duration"))
    return max(0.0, extent - start)


def visual_track_start_offset(meta: dict[str, Any]) -> float:
    """FFmpeg seek offset of the primary picture, independent of its length."""
    return measured_picture_span(meta, _primary_picture(meta))[0]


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

def matroska_nonzero_timestamp_origin(meta: dict, track: dict) -> bool:
    """Matroska tags can describe absolute packet ends, not picture lengths."""
    fmt = meta.get("format") or {}
    if "matroska" not in str(fmt.get("format_name", "")):
        return False
    try:
        origin = float(fmt["start_time"])
        first = float(track["start_time"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(origin) and math.isfinite(first) and first != 0.0


def measured_picture_span(meta: dict, track: dict) -> tuple[float, float]:
    """Return the seek offset and measured length, or zero length if unprobed."""
    fmt = meta.get("format") or {}
    try:
        start = _parse_pos_float(float(track["start_time"]) - float(fmt["start_time"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        start = 0.0
    duration = _parse_duration_any(track.get("duration")) or _parse_duration_any(track.get("picture_duration"))
    if not duration and not start and not matroska_nonzero_timestamp_origin(meta, track):
        duration = _tagged_duration(track.get("tags"))
    return start, duration



def elapsed_container_duration(meta: dict[str, Any]) -> float:
    """Correct a verified absolute Matroska endpoint for a picture-only file.

    Never shorten mixed-stream media: another track may extend the timeline.
    Require the bounded packet witness, matching start and endpoint, rather
    than guessing from a nonzero timestamp or a duration tag alone.
    """
    duration = _parse_duration_any(meta.get("duration"))
    streams = meta.get("streams") or ()
    videos = meta.get("video_streams") or ()
    if len(streams) != 1 or len(videos) != 1 or streams[0] != videos[0]:
        return duration
    track = videos[0]
    if not isinstance(track, dict) or not matroska_nonzero_timestamp_origin(meta, track):
        return duration
    origin = _parse_pos_float((meta.get("format") or {}).get("start_time"))
    first = _parse_pos_float(track.get("start_time"))
    length = _parse_duration_any(track.get("picture_duration"))
    tag = _tagged_duration(track.get("tags"))
    if (origin and origin == first and length and tag
            and abs(duration - tag) <= .005
            and abs(duration - (origin + length)) <= .005):
        return length
    return duration


def expected_picture_duration(meta, cmd, source_offset, window):
    """Intersect the mapped source video with the intended output window."""
    if not isinstance(cmd, (list, tuple)) or "-vn" in cmd:
        return None
    videos = meta.get("video_streams") or []
    pictures = [s for s in videos if not (s.get("disposition") or {}).get("attached_pic")]
    if not pictures:
        return None
    specs = [str(cmd[i + 1]) if token == "-map" else token[5:]
             for i, token in enumerate(cmd[:-1])
             if token == "-map" or token.startswith("-map=")]
    selected = []
    for raw in specs:
        spec = raw.lstrip("-").rstrip("?")
        if spec in ("0", "0:v", "0:V"):
            matched = pictures
        elif match := re.fullmatch(r"0:([vV]):(\d+)", spec):
            tracks = videos if match[1] == "v" else pictures
            matched = [s for s in tracks[int(match[2]):int(match[2]) + 1] if s in pictures]
        elif match := re.fullmatch(r"0:(\d+)", spec):
            matched = [s for s in pictures if str(s.get("index")) == match[1]]
        elif spec.startswith("["):
            # A filter output may combine sources. Only infer a source when
            # there is a single picture input and a single media input.
            if len(pictures) != 1 or cmd.count("-i") != 1:
                return None
            matched = pictures
        else:
            matched = []
        if raw.startswith("-"):
            selected = [s for s in selected if s not in matched]
        else:
            selected.extend(matched)
    if specs and not selected:
        return None
    track = selected[0] if specs else max(
        pictures, key=lambda s: (s.get("width") or 0) * (s.get("height") or 0)
    )
    start, length = measured_picture_span(meta, track)
    if not length:
        return None
    end = min(start + length, source_offset + window) if window > 0 else start + length
    return max(0.0, end - max(start, source_offset))


def check_picture_duration(profile, expected, tolerance):
    if expected is None or expected <= 0:
        return None
    for track in profile.get("video_streams") or ():
        if (track.get("disposition") or {}).get("attached_pic"):
            continue
        _, actual = measured_picture_span(profile, track)
        if not actual:
            return "Could not establish output picture duration"
        if actual < expected * (1.0 - tolerance):
            return f"Video duration too short ({actual:.2f}s vs {expected:.2f}s expected)"
        return None
    return "Missing video stream"
