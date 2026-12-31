"""Smart FFmpeg video filter helpers: Auto HDR10/HLG -> SDR tonemapping (P7) & consensus -autocrop (P8)."""

from __future__ import annotations

from bot.utils.file_io import file_io
from bot.utils.process_lifecycle import reap_child, spawn_child
import asyncio
import math
import os
import re
import shlex
from typing import Any

from bot import LOGS

VALID_HDR_MODES = ("auto", "hable", "mobius", "preserve", "off")
_HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67", "pq", "hlg"})
_EIGHT_BIT_PIX_FMTS = frozenset({"yuv420p", "yuv422p", "yuv444p", "yuvj420p", "nv12", "nv21", "rgb24", "bgr24"})
_CROPDETECT_RE = re.compile(r"\bcrop=(\d+):(\d+):(\d+):(\d+)\b")
_FC_VIDEO_IN_PAD_RE = re.compile(r"\[0:(?:v(?::0)?|0)\]", re.IGNORECASE)
_UNKNOWN_COLOR_VALS = frozenset({"", "unknown", "unspecified", "reserved", "none", "n/a", "na"})
_PIN_ALIASES = {
    "bt2020": "bt2020",
    "bt709": "bt709",
    "smpte170m": "smpte170m",
    "smpte240m": "smpte240m",
    "smpte431": "smpte431",
    "smpte432": "smpte432",
}
_MIN_ALIASES = {
    "bt2020nc": "bt2020nc",
    "bt2020_ncl": "bt2020nc",
    "bt2020c": "bt2020c",
    "bt2020_cl": "bt2020c",
    "bt709": "bt709",
    "smpte170m": "smpte170m",
    "smpte240m": "smpte240m",
}
_TIN_ALIASES = {
    "smpte2084": "smpte2084",
    "pq": "smpte2084",
    "arib-std-b67": "arib-std-b67",
    "hlg": "arib-std-b67",
    "bt2020-10": "bt2020-10",
    "bt2020-12": "bt2020-12",
    "bt709": "bt709",
}


def _split_top_level_commas(expr: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False
    for ch in str(expr or ""):
        if quote:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\":
            cur.append(ch)
            escaped = True
        elif ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            seg = "".join(cur).strip()
            if seg:
                parts.append(seg)
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _insert_into_vf_chain(vf_str: str, filter_expr: str, *, before_scale: bool = False) -> str:
    parts = _split_top_level_commas(vf_str)
    if not parts:
        return filter_expr
    if before_scale:
        for idx, seg in enumerate(parts):
            low = seg.strip().lower()
            if low.startswith(("scale=", "scale:", "scale_")) or low == "scale":
                parts.insert(idx, filter_expr)
                return ",".join(parts)
        # Keep the existing crop before tonemapping when no scale filter is present.
        if str(filter_expr).strip().lower().startswith(("zscale=", "crop=trunc(iw/2)*2:trunc(ih/2)*2:exact=1,zscale=")):
            last_crop = -1
            for idx, seg in enumerate(parts):
                if seg.strip().lower().startswith(("crop=", "crop:")):
                    last_crop = idx
            if last_crop >= 0:
                parts.insert(last_crop + 1, filter_expr)
                return ",".join(parts)
        parts.insert(0, filter_expr)
        return ",".join(parts)
    parts.append(filter_expr)
    return ",".join(parts)


def _insert_into_filter_complex(
    fc_str: str,
    filter_expr: str,
    *,
    before_scale: bool = False,
    video_stream_indices: Any | None = None,
) -> str:
    """Safely splice `filter_expr` into `-filter_complex`.

    - `before_scale=True`: prepends onto the primary `[0:v]` / `[0:v:0]` / probed video input pad.
    - `before_scale=False`: inserts right before `[vbase]` / `[vout]` / `[vsub]` output pads
      so post-crop/scale filters (such as `subtitles=` or `drawtext=`) are not clipped,
      falling back to the primary video input pad when absent.
    """
    raw = str(fc_str or "").strip()
    n = 1
    while f"[vpre{n}]" in raw:
        n += 1
    pad = f"[vpre{n}]"
    if not raw:
        return f"[0:v]{filter_expr}{pad}"

    # Preserve offsets while hiding filter arguments that only look like pads.
    pads_only = re.sub(r"\\[\s\S]|'[^']*'", lambda match: " " * len(match[0]), raw)
    if not before_scale:
        for out_pad in ("[vbase]", "[vout]", "[vsub]"):
            idx = pads_only.find(out_pad)
            if idx > 0:
                return f"{raw[:idx]}{pad};{pad}{filter_expr}{out_pad}{raw[idx + len(out_pad):]}"

    if video_stream_indices is not None:
        vid_set = sorted({int(v) for v in video_stream_indices if not isinstance(v, bool)})
        extra = "".join(f"|{v}" for v in vid_set)
        pad_re = re.compile(rf"\[0:(?:v(?::0)?{extra})\]", re.IGNORECASE)
    else:
        pad_re = _FC_VIDEO_IN_PAD_RE
    m = pad_re.search(pads_only)
    if m:
        matched_pad = m.group(0)
        updated = raw[:m.start()] + pad + raw[m.end():]
        return f"{matched_pad}{filter_expr}{pad};{updated}"

    if not raw.startswith("["):
        return f"{filter_expr},{raw}"
    return raw


def inject_vf_filter(
    cmd: Any,
    filter_expr: str,
    *,
    before_scale: bool = False,
    video_stream_indices: Any | None = None,
) -> Any:
    """Inject a video filter string into `-vf` or `-filter_complex` cleanly before output path."""
    expr = str(filter_expr or "").strip()
    if not cmd or not expr:
        return cmd

    from bot.workers.encoders.encode import (
        _cmd_tokens,
        _find_ffmpeg_output_pos,
        _find_ffmpeg_token_index,
        _has_unquoted_shell_ops,
    )

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd

    tokens = _cmd_tokens(cmd)
    if not tokens or _find_ffmpeg_token_index(tokens) is None:
        return cmd

    rewritten = list(tokens)
    vf_idx: int | None = None
    fc_idx: int | None = None
    for idx, tok in enumerate(rewritten):
        low = tok.lower()
        name, separator, _ = low.partition("=")
        if name in ("-vf", "-filter:v") and (separator or idx + 1 < len(rewritten)):
            vf_idx = idx
        elif name in ("-filter_complex", "-lavfi") and idx + 1 < len(rewritten):
            fc_idx = idx

    if vf_idx is not None:
        option, separator, value = rewritten[vf_idx].partition("=")
        if separator:
            rewritten[vf_idx] = f"{option}={_insert_into_vf_chain(value, expr, before_scale=before_scale)}"
        else:
            rewritten[vf_idx + 1] = _insert_into_vf_chain(rewritten[vf_idx + 1], expr, before_scale=before_scale)
    elif fc_idx is not None:
        rewritten[fc_idx + 1] = _insert_into_filter_complex(
            rewritten[fc_idx + 1],
            expr,
            before_scale=before_scale,
            video_stream_indices=video_stream_indices,
        )
    else:
        out_pos = _find_ffmpeg_output_pos(rewritten)
        rewritten = rewritten[:out_pos] + ["-vf", expr] + rewritten[out_pos:]

    if is_list:
        return rewritten
    return " ".join(shlex.quote(t) for t in rewritten)


# ======================================================================
# P7: Auto HDR10 / HLG -> SDR Tonemapping Guard
# ======================================================================


def normalize_hdr_mode(mode: Any) -> str:
    low = str(mode or "auto").strip().lower()
    if low in VALID_HDR_MODES:
        return low
    if low in ("on", "true", "1", "yes"):
        return "auto"
    if low in ("false", "0", "no", "none"):
        return "off"
    return "auto"


def is_hdr_profile(profile: dict[str, Any] | None) -> bool:
    """Return True if MediaProfile indicates HDR10 (smpte2084/PQ) or HLG (arib-std-b67)."""
    if not isinstance(profile, dict):
        return False
    trc = str(profile.get("color_transfer") or "").strip().lower()
    if trc in _HDR_TRANSFERS:
        return True
    prim = str(profile.get("color_primaries") or "").strip().lower()
    if prim == "bt2020" and trc in _HDR_TRANSFERS:
        return True
    return False


def _detect_cmd_video_target(cmd: Any) -> tuple[str, str, str]:
    """Return `(vcodec, pix_fmt, existing_filter_text)` from FFmpeg command."""
    from bot.workers.encoders.encode import _cmd_tokens

    tokens = _cmd_tokens(cmd)
    last_in_end = 0
    for idx, tok in enumerate(tokens):
        if tok.lower() == "-i" and idx + 1 < len(tokens):
            last_in_end = idx + 2

    vcodec = ""
    pix_fmt = ""
    filters: list[str] = []
    simple_filter = ""
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        nxt = tokens[idx + 1].strip().lower() if idx + 1 < len(tokens) else ""
        if idx >= last_in_end:
            # FFmpeg uses the last matching codec option for this stream.
            if low in ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") and nxt:
                vcodec = nxt
            elif any(low.startswith(p) for p in ("-c:v=", "-codec:v=", "-vcodec=", "-c:v:0=", "-codec:v:0=")):
                vcodec = low.split("=", 1)[1].strip()
            elif low in ("-c", "-codec") and nxt:
                vcodec = nxt
            elif low in ("-c=", "-codec=") or low.startswith(("-c=", "-codec=")):
                vcodec = low.split("=", 1)[1].strip()
            elif low in ("-pix_fmt", "-pix_fmt:v", "-pix_fmt:v:0") and nxt:
                pix_fmt = nxt
            elif any(low.startswith(p) for p in ("-pix_fmt=", "-pix_fmt:v=", "-pix_fmt:v:0=")):
                pix_fmt = low.split("=", 1)[1].strip()
        name, separator, value = low.partition("=")
        if idx >= last_in_end and name in ("-vf", "-filter:v", "-filter_complex", "-lavfi"):
            expression = value if separator else nxt
            filters.append(expression)
            if name in ("-vf", "-filter:v"):
                simple_filter = expression
    if not pix_fmt and (parts := _split_top_level_commas(simple_filter)):
        if match := re.fullmatch(r"format\s*=\s*(?:pix_fmts=)?(yuv420p(?:10le)?)", parts[-1].strip()):
            pix_fmt = match[1]
    return vcodec, pix_fmt, " ".join(filters)


def is_8bit_target_cmd(cmd: Any, src_profile=None) -> bool:
    """Return True when the FFmpeg command targets an 8-bit SDR output format."""
    vcodec, pix_fmt, filters = _detect_cmd_video_target(cmd)
    if vcodec == "copy":
        return False
    if pix_fmt:
        if any(tag in pix_fmt for tag in ("10le", "10be", "12le", "12be", "p010", "p016")):
            return False
        if pix_fmt in _EIGHT_BIT_PIX_FMTS or pix_fmt.endswith("p"):
            return True
        return False
    if vcodec == "libx264" and src_profile:
        from bot.workers.encoders.encode import _cmd_tokens

        tokens = list(_cmd_tokens(cmd))
        profile = ""
        for index, token in enumerate(tokens):
            option, _, value = token.partition("=")
            if option in ("-profile", "-profile:v", "-profile:v:0"):
                profile = value or (tokens[index + 1] if index + 1 < len(tokens) else "")
        if profile in ("high10", "high422", "high444"):
            return False
        if profile not in ("baseline", "main", "high", "constrained_baseline"):
            # Overlay and explicit format filters may negotiate a different depth.
            if re.search(r"\b(?:overlay|format)=", filters):
                return True
            return not (
                int(src_profile.get("bit_depth") or 0) > 8
                or bool(re.search(r"10|12|16", str(src_profile.get("pix_fmt") or "")))
            )
    return vcodec in ("libx264", "h264", "mpeg4") or vcodec.startswith("h264_")


def _resolve_hdr_zscale_input_params(src_profile: dict[str, Any] | None) -> str:
    """Return explicit `:pin=...:min=...:tin=...` zscale input overrides when VUI tags are missing/unknown."""
    if not isinstance(src_profile, dict):
        return ""
    raw_pin = str(src_profile.get("color_primaries") or "").strip().lower()
    raw_min = str(src_profile.get("color_space") or "").strip().lower()
    raw_tin = str(src_profile.get("color_transfer") or "").strip().lower()

    def _safe_val(raw: str, aliases: dict[str, str], default: str) -> str:
        if raw in _UNKNOWN_COLOR_VALS:
            return default
        if raw in aliases:
            return aliases[raw]
        return raw if re.fullmatch(r"[a-z0-9_-]+", raw) else default

    pin_val = _safe_val(raw_pin, _PIN_ALIASES, "bt2020")
    min_val = _safe_val(raw_min, _MIN_ALIASES, "bt2020nc")
    tin_val = _safe_val(raw_tin, _TIN_ALIASES, "smpte2084")
    return f":pin={pin_val}:min={min_val}:tin={tin_val}:p={pin_val}:m={min_val}"


def build_hdr_tonemap_filter(
    algo: str = "hable",
    *,
    src_profile: dict[str, Any] | None = None,
) -> str:
    alg = "mobius" if str(algo or "").strip().lower() == "mobius" else "hable"
    in_params = _resolve_hdr_zscale_input_params(src_profile)
    profile = src_profile or {}
    odd_dimensions = any(
        str(profile.get(axis, "")).isdigit() and int(profile[axis]) % 2
        for axis in ("width", "height")
    )
    crop = "crop=trunc(iw/2)*2:trunc(ih/2)*2:exact=1," if odd_dimensions else ""
    return (
        f"{crop}zscale=t=linear:npl=100{in_params},format=gbrpf32le,zscale=p=bt709,"
        f"tonemap={alg}:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
    )


def maybe_apply_hdr_tonemap(
    cmd: Any,
    src_profile: dict[str, Any] | None,
    *,
    hdr_mode: str = "auto",
) -> tuple[Any, str | None]:
    """Apply HDR10/HLG -> SDR zscale+tonemap filter when needed to prevent washed-out 8-bit encodes."""
    mode = normalize_hdr_mode(hdr_mode)
    if mode in ("off", "preserve"):
        return cmd, None
    if not is_hdr_profile(src_profile):
        return cmd, None

    vcodec, _, existing_flt = _detect_cmd_video_target(cmd)
    if vcodec == "copy" or "tonemap=" in existing_flt:
        return cmd, None

    if mode == "auto":
        if not is_8bit_target_cmd(cmd, src_profile):
            return cmd, None
        algo = "hable"
    else:
        algo = "mobius" if mode == "mobius" else "hable"

    flt = build_hdr_tonemap_filter(algo, src_profile=src_profile)
    new_cmd = inject_vf_filter(cmd, flt, before_scale=True)
    trc = str((src_profile or {}).get("color_transfer") or "hdr").upper()
    return new_cmd, f"HDR({trc})→SDR ({algo})"


# ======================================================================
# P8: Multi-Point Consensus -autocrop (Black-Bar Removal)
# ======================================================================


def _crop_votes(stderr_text):
    for m in _CROPDETECT_RE.finditer(stderr_text):
        w, h, x, y = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        if w > 0 and h > 0 and x >= 0 and y >= 0:
            yield w, h, x, y


def _best_crop_vote(counts, last_seen):
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: (kv[1], kv[0] == last_seen))[0]


def parse_cropdetect_stderr(stderr_text: str) -> tuple[int, int, int, int] | None:
    """Extract the most frequent valid `(w, h, x, y)` tuple from FFmpeg `cropdetect` stderr."""
    counts: dict[tuple[int, int, int, int], int] = {}
    last_seen: tuple[int, int, int, int] | None = None
    for tup in _crop_votes(str(stderr_text or "")):
        counts[tup] = counts.get(tup, 0) + 1
        last_seen = tup
    return _best_crop_vote(counts, last_seen)


_CROP_DIAGNOSTIC_LINE_MAX = 256 * 1024
_CROP_DISTINCT_VOTE_MAX = 4096
_CROP_READ_SIZE = 64 * 1024


async def _read_crop_probe(proc):
    """Count every complete vote without retaining the full diagnostic stream.

    Preserve first-seen order and the final vote for ties. If a malformed
    stream exceeds either budget, abstain rather than choosing a crop from
    incomplete evidence. Continue draining even then so the child can exit.
    """
    counts = {}
    last_seen = None
    pending = bytearray()
    invalid = False

    def count_votes(block):
        nonlocal last_seen
        for tup in _crop_votes(block.decode("utf-8", errors="replace")):
            # FFmpeg crop coordinates are C ints; reject implausible values
            # before storing them, and limit distinct entries independently.
            if max(tup) > 2**31 - 1 or (
                tup not in counts and len(counts) >= _CROP_DISTINCT_VOTE_MAX
            ):
                raise ValueError("Crop diagnostic vote budget exceeded")
            counts[tup] = counts.get(tup, 0) + 1
            last_seen = tup

    while chunk := await proc.stderr.read(_CROP_READ_SIZE):
        if invalid:
            continue
        first = chunk.find(b"\n")
        try:
            if len(pending) + (first if first >= 0 else len(chunk)) > _CROP_DIAGNOSTIC_LINE_MAX:
                raise ValueError("Crop diagnostic line budget exceeded")
            if first < 0:
                pending.extend(chunk)
                continue
            last = chunk.rfind(b"\n")
            pending.extend(chunk[:last + 1])
            count_votes(pending)
            pending.clear()
            pending.extend(chunk[last + 1:])
        except ValueError:
            invalid = True
            counts.clear()
            pending.clear()

    await proc.wait()
    if invalid:
        return None
    try:
        count_votes(pending)
    except ValueError:
        return None
    return _best_crop_vote(counts, last_seen)


_CROP_MAX_JITTER_PX = 4
_CROP_MIN_AREA_REDUCTION = 0.04


def _crop_samples_agree(samples, max_jitter_px):
    return all(max(values) - min(values) <= max_jitter_px for values in zip(*samples))


def _align_crop(w, h, x, y, src_width, src_height):
    x = max(0, (x // 2) * 2)
    y = max(0, (y // 2) * 2)
    w = (min(src_width - x, w) // 2) * 2
    h = (min(src_height - y, h) // 2) * 2
    return w, h, x, y


def _crop_cannot_reach_minimum(first, src_width, src_height):
    # Every agreeing sample, and thus the median, lies within this jitter
    # interval of the first. Use the smallest dimensions and largest offsets
    # to bound the largest possible reduction after the usual alignment.
    w, h, x, y = first
    jitter = _CROP_MAX_JITTER_PX
    w, h, _, _ = _align_crop(w - jitter, h - jitter, x + jitter, y + jitter,
                             src_width, src_height)
    if w < 64 or h < 64:
        return False
    reduction = 1.0 - float(w * h) / float(src_width * src_height)
    return reduction < _CROP_MIN_AREA_REDUCTION


def compute_consensus_crop(
    samples: list[tuple[int, int, int, int]],
    *,
    src_width: int,
    src_height: int,
    max_jitter_px: int = _CROP_MAX_JITTER_PX,
    min_area_reduction: float = _CROP_MIN_AREA_REDUCTION,
    max_area_reduction: float = 0.45,
) -> str | None:
    """Validate 3-point cropdetect consensus (skips variable-AR IMAX, negligible <4%, or bogus >45% crops)."""
    if len(samples) < 3 or src_width < 128 or src_height < 128:
        return None

    ws = [s[0] for s in samples]
    hs = [s[1] for s in samples]
    xs = [s[2] for s in samples]
    ys = [s[3] for s in samples]

    if not _crop_samples_agree(samples, max_jitter_px):
        return None

    def _median(vals: list[int]) -> int:
        s_vals = sorted(vals)
        return s_vals[len(s_vals) // 2]

    w = _median(ws)
    h = _median(hs)
    x = _median(xs)
    y = _median(ys)

    # Align even coordinates (mod-2) and clamp safely inside source dimensions
    w, h, x, y = _align_crop(w, h, x, y, src_width, src_height)
    if w < 64 or h < 64:
        return None

    src_area = float(src_width * src_height)
    crop_area = float(w * h)
    reduction = 1.0 - (crop_area / src_area)
    if reduction < min_area_reduction or reduction > max_area_reduction:
        return None

    return f"crop={w}:{h}:{x}:{y}"


async def _probe_crop_at_timestamp(filepath: str, ts_sec: float, timeout: float = 15.0) -> tuple[int, int, int, int] | None:
    from bot.utils.os_utils import _helper_ffmpeg_threads, _wrap_helper_ffmpeg_priority

    argv = _wrap_helper_ffmpeg_priority([
        "ffmpeg",
        "-hide_banner",
        "-threads",
        str(_helper_ffmpeg_threads()),
        "-ss",
        f"{max(0.0, float(ts_sec)):.2f}",
        "-i",
        str(filepath),
        "-t",
        "1.5",
        "-map",
        "0:V:0",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        "cropdetect=24:16:0",
        "-f",
        "null",
        "-",
    ])
    proc = None
    reader = None
    try:
        proc = await spawn_child(asyncio.create_subprocess_exec,
            *argv,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        # Keep every vote, not the full diagnostic stream, and shield the
        # reader when the caller times out or cancels the probe.
        reader = asyncio.create_task(_read_crop_probe(proc))
        return await asyncio.wait_for(asyncio.shield(reader), timeout=timeout)
    except Exception as exc:
        LOGS.debug(f"[autocrop] Probe at {ts_sec:.1f}s failed: {exc}")
        return None
    finally:
        if proc is not None and (proc.returncode is None or (reader is not None and not reader.done())):
            await reap_child(proc, readers=(reader,))


async def detect_consensus_crop(
    filepath: str,
    duration: float,
    *,
    width: int,
    height: int,
    timeout: float = 15.0,
    meta: dict[str, Any] | None = None,
) -> str | None:
    """Run 3-point keyframe-seek `cropdetect` (20%/50%/80%) and return consensus `crop=W:H:X:Y` or None."""
    if not filepath or not await file_io(os.path.isfile, filepath):
        return None
    dur = float(duration or 0.0)
    if dur <= 10.0 or int(width or 0) < 128 or int(height or 0) < 128:
        return None

    from bot.utils.media_profile import cached_media_profile, visual_track_duration, visual_track_start_offset

    profile = meta or await cached_media_profile(filepath)
    start = visual_track_start_offset(profile) if profile else 0.0
    if profile:
        available = dur - start
        dur = min(available, visual_track_duration(profile) or available)
        if dur <= 10.0:
            return None
    timestamps = [start + dur * fraction for fraction in (0.20, 0.50, 0.80)]
    samples: list[tuple[int, int, int, int]] = []
    for ts in timestamps:
        res = await _probe_crop_at_timestamp(filepath, ts, timeout=timeout)
        if res is None:
            return None
        samples.append(res)
        # Do not launch another FFmpeg process when the final three-point
        # decision is already mathematically forced to reject this crop.
        if len(samples) < len(timestamps):
            if not _crop_samples_agree(samples, _CROP_MAX_JITTER_PX):
                return None
            if len(samples) == 1 and _crop_cannot_reach_minimum(res, int(width), int(height)):
                return None

    return compute_consensus_crop(samples, src_width=int(width), src_height=int(height))


# ======================================================================
# G1 / G3: Corrupt VFR OOM Guard & Output Container Compatibility Guard
# ======================================================================

INCOMPATIBLE_OPUS_SUB_EXTS = frozenset({".m4v", ".mov", ".avi", ".flv", ".wmv", ".3gp"})


def _parse_fps_value(raw: Any) -> float:
    """Parse an ffprobe FPS fraction string (e.g. '90000/7', '24000/1001') or float into float."""
    if raw is None or isinstance(raw, bool):
        return 0.0
    numerator, slash, denominator = str(raw).strip().partition("/")
    try:
        fps = float(numerator)
        if slash:
            divisor = float(denominator)
            if divisor <= 0 or not math.isfinite(divisor):
                return 0.0
            fps /= divisor
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return fps if fps > 0 and math.isfinite(fps) else 0.0



def detect_corrupt_vfr_fps(probe_info: dict[str, Any] | None) -> tuple[bool, float, float]:
    """Detect corrupt VFR headers or absurd timebase frame rates (>120fps or r_fps/avg_fps >= 4x).

    Returns `(triggered, r_fps, avg_fps)`.
    """
    if not isinstance(probe_info, dict):
        return False, 0.0, 0.0

    primary_v: dict[str, Any] | None = None
    for coll_key in ("video_streams", "streams"):
        coll = probe_info.get(coll_key)
        if isinstance(coll, list):
            for st in coll:
                if not isinstance(st, dict):
                    continue
                if coll_key == "streams" and str(st.get("codec_type") or "").lower() != "video":
                    continue
                disp = st.get("disposition") if isinstance(st.get("disposition"), dict) else {}
                if disp.get("attached_pic") == 1:
                    continue
                primary_v = st
                break
        if primary_v is not None:
            break

    if primary_v is not None:
        r_fps = _parse_fps_value(primary_v.get("r_frame_rate"))
        avg_fps = _parse_fps_value(primary_v.get("avg_frame_rate"))
    else:
        r_fps = _parse_fps_value(probe_info.get("r_frame_rate"))
        if "avg_frame_rate" in probe_info and probe_info.get("avg_frame_rate") is not None:
            avg_fps = _parse_fps_value(probe_info.get("avg_frame_rate"))
        else:
            avg_fps = _parse_fps_value(probe_info.get("fps"))

    if avg_fps <= 0.0 and r_fps <= 120.0:
        # Missing/zero avg_frame_rate with normal <=120 r_frame_rate (e.g. still/clean stream)
        return False, r_fps, avg_fps

    triggered = (
        r_fps > 120.0
        or avg_fps > 120.0
        or (r_fps > 60.0 and avg_fps > 0.0 and (r_fps / max(avg_fps, 0.1)) >= 4.0)
    )
    return bool(triggered), r_fps, avg_fps


def apply_vfr_oom_guard(cmd: Any, probe_info: dict[str, Any] | None) -> tuple[Any, str | None]:
    """Inject `-fps_mode vfr` (and safe `fps=fps=60` cap when avg_fps is missing/>120) for corrupt VFR clips."""
    if not cmd:
        return cmd, None
    triggered, r_fps, avg_fps = detect_corrupt_vfr_fps(probe_info)
    if not triggered:
        return cmd, None

    from bot.workers.encoders.encode import (
        _cmd_tokens,
        _find_ffmpeg_output_pos,
        _find_ffmpeg_token_index,
        _has_unquoted_shell_ops,
    )

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, None

    tokens = _cmd_tokens(cmd)
    ff_idx = _find_ffmpeg_token_index(tokens)
    if not tokens or ff_idx is None:
        return cmd, None

    vcodec, _, existing_flt = _detect_cmd_video_target(cmd)
    if vcodec == "copy":
        return cmd, None

    out_pos = _find_ffmpeg_output_pos(tokens)
    last_input_end = max(
        (idx + 2 for idx in range(ff_idx + 1, out_pos) if tokens[idx].lower() == "-i"),
        default=ff_idx + 1,
    )
    for idx in range(ff_idx + 1, out_pos):
        option = tokens[idx].lower().split("=", 1)[0]
        if option == "-vsync" or (
            idx >= last_input_end
            and (option in ("-fps_mode", "-r") or option.startswith(("-fps_mode:", "-r:")))
        ):
            return cmd, None

    working_cmd = tokens
    if (avg_fps <= 0.0 or avg_fps > 120.0) and "fps=" not in existing_flt:
        working_cmd = inject_vf_filter(tokens, "fps=fps=60", before_scale=True)
    capped = working_cmd != tokens

    rewritten = _cmd_tokens(working_cmd)
    out_pos = _find_ffmpeg_output_pos(rewritten)
    rewritten = rewritten[:out_pos] + ["-fps_mode", "vfr"] + rewritten[out_pos:]

    mode_detail = "fps_mode=vfr + fps=60" if capped else "fps_mode=vfr"
    LOGS.warning(
        f"[vfr_guard] Detected anomalous FPS (r_fps={r_fps:.3f}, avg_fps={avg_fps:.3f}); "
        f"applied VFR OOM guard ({mode_detail})"
    )
    out_cmd = rewritten if is_list else " ".join(shlex.quote(t) for t in rewritten)
    note = f"VFR guard ({r_fps:.1f}fps→vfr{' + 60fps cap' if capped else ''})"
    return out_cmd, note


def _replace_ffmpeg_output_path(cmd: Any, old_out: str, new_out: str) -> Any:
    """Replace the FFmpeg output file path token cleanly, preserving flags such as `-y`."""
    if not cmd or not new_out or old_out == new_out:
        return cmd

    from bot.workers.encoders.encode import (
        _cmd_tokens,
        _find_ffmpeg_output_pos,
        _has_unquoted_shell_ops,
    )

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        cmd_str = str(cmd)
        head, sep, tail = cmd_str.rpartition(old_out)
        if sep:
            return f"{head}{new_out}{tail}"
        return cmd_str

    tokens = list(_cmd_tokens(cmd))
    if not tokens:
        return cmd

    out_pos = _find_ffmpeg_output_pos(tokens)
    replaced = False
    if 0 <= out_pos < len(tokens):
        cur = str(tokens[out_pos])
        if cur == old_out or os.path.normpath(cur) == os.path.normpath(old_out) or (
            old_out and os.path.splitext(cur)[1].lower() == os.path.splitext(old_out)[1].lower()
        ):
            tokens[out_pos] = new_out
            replaced = True
    if not replaced:
        for idx in range(len(tokens) - 1, -1, -1):
            cur = str(tokens[idx])
            if cur == old_out or os.path.normpath(cur) == os.path.normpath(old_out):
                tokens[idx] = new_out
                replaced = True
                break

    if not replaced:
        return cmd
    return tokens if is_list else " ".join(shlex.quote(t) for t in tokens)


def ensure_compatible_output_container(
    cmd: Any,
    out_path: str,
    *,
    src_meta: dict[str, Any] | None = None,
) -> tuple[Any, str, str | None]:
    """Switch incompatible containers (.mov/.avi/.flv/.wmv/.3gp, or .mp4 w/ copied opus) to .mkv."""
    if not cmd or not out_path:
        return cmd, out_path, None

    stem, raw_ext = os.path.splitext(str(out_path))
    ext_low = raw_ext.lower()
    if ext_low not in INCOMPATIBLE_OPUS_SUB_EXTS and ext_low != ".mp4":
        return cmd, out_path, None

    from bot.workers.encoders.encode import _cmd_tokens

    tokens = _cmd_tokens(cmd)
    if not tokens:
        return cmd, out_path, None

    last_in_end = 0
    for idx, tok in enumerate(tokens):
        if str(tok).lower() == "-i" and idx + 1 < len(tokens):
            last_in_end = idx + 2

    scan = tokens[last_in_end:] if last_in_end < len(tokens) else tokens
    uses_libopus = False
    uses_sub_copy = False
    global_acodec_copy = False
    global_scodec_copy = False
    explicit_scodec_noncopy = False
    per_acodec_overrides: dict[int, str] = {}

    for idx, tok in enumerate(scan):
        low = str(tok).strip().lower()
        nxt = str(scan[idx + 1]).strip().lower() if idx + 1 < len(scan) else ""
        if low in ("libopus", "opus") and idx > 0 and str(scan[idx - 1]).lower().startswith(("-c:a", "-codec:a", "-acodec")):
            uses_libopus = True
        if (low in ("-c:a", "-codec:a", "-acodec") or low.startswith(("-c:a:", "-codec:a:"))) and nxt in ("libopus", "opus") or any(low.startswith(p) and low.split("=", 1)[-1] in ("libopus", "opus") for p in ("-c:a=", "-codec:a=", "-acodec=")):
            uses_libopus = True

        if low in ("-c:a", "-codec:a", "-acodec") and nxt:
            global_acodec_copy = nxt == "copy"
        elif low in ("-c", "-codec") and nxt == "copy":
            global_acodec_copy = True
            global_scodec_copy = True
        elif any(low.startswith(p) and low.split("=", 1)[-1] == "copy" for p in ("-c=", "-codec=")):
            global_acodec_copy = True
            global_scodec_copy = True
        elif (low.startswith("-c:a:") or low.startswith("-codec:a:")) and nxt:
            try:
                per_acodec_overrides[int(low.rsplit(":", 1)[-1])] = nxt
            except ValueError:
                pass
        elif any(low.startswith(p) and low.split("=", 1)[-1] == "copy" for p in ("-c:a=", "-codec:a=", "-acodec=")):
            global_acodec_copy = True

        if low in ("-c:s", "-codec:s", "-scodec") and nxt:
            if nxt == "copy":
                uses_sub_copy = True
            else:
                explicit_scodec_noncopy = True
        elif low.startswith(("-c:s:", "-codec:s:")) and nxt == "copy":
            uses_sub_copy = True
        elif any(low.startswith(p) for p in ("-c:s=", "-codec:s=", "-scodec=", "-c:s:0=", "-codec:s:0=")):
            if low.split("=", 1)[-1] == "copy":
                uses_sub_copy = True
            else:
                explicit_scodec_noncopy = True

    if (
        global_scodec_copy
        and not explicit_scodec_noncopy
        and "-sn" not in [str(t).lower() for t in scan]
        and isinstance(src_meta, dict)
        and (src_meta.get("subtitle_streams") or src_meta.get("subtitle_tracks"))
    ):
        uses_sub_copy = True

    uses_opus_or_lossless_copy = False
    _MP4_INCOMPAT_AUDIO = ("opus", "flac", "truehd", "dts", "dca")
    if isinstance(src_meta, dict) and (global_acodec_copy or any(v == "copy" for v in per_acodec_overrides.values())):
        from bot.utils.audio_utils import (
            _norm_audio_codec_name,
            _resolve_mapped_audio_streams,
        )

        mapped = _resolve_mapped_audio_streams(tokens, src_meta)
        for rel_i, st in enumerate(mapped):
            src_c = _norm_audio_codec_name(st.get("codec") or st.get("codec_name") or "")
            if src_c not in _MP4_INCOMPAT_AUDIO and not src_c.startswith("pcm_"):
                continue
            eff_c = per_acodec_overrides.get(rel_i)
            if eff_c == "copy" or (eff_c is None and global_acodec_copy):
                uses_opus_or_lossless_copy = True
                break

    if ext_low == ".m4v":
        codec = _detect_cmd_video_target(cmd)[0]
        if (
            codec in ("libx265", "hevc", "libsvtav1", "libaom-av1", "av1")
            or codec.startswith(("hevc_", "av1_"))
            or (codec == "copy" and (src_meta or {}).get("vcodec") in ("hevc", "av1"))
        ):
            new_out = f"{stem}.mkv"
            return _replace_ffmpeg_output_path(cmd, out_path, new_out), new_out, ".m4v→.mkv"

    incompatible = (
        (ext_low in INCOMPATIBLE_OPUS_SUB_EXTS and (uses_libopus or uses_sub_copy or uses_opus_or_lossless_copy))
        or (ext_low == ".mp4" and (uses_opus_or_lossless_copy or (uses_sub_copy and "-sn" not in [str(t).lower() for t in scan])))
    )
    if not incompatible:
        return cmd, out_path, None

    new_out = f"{stem}.mkv"
    new_cmd = _replace_ffmpeg_output_path(cmd, out_path, new_out)
    LOGS.warning(
        f"[container_guard] Switched incompatible container {ext_low} -> .mkv for libopus/subtitle safety"
    )
    return new_cmd, new_out, f"{ext_low}→.mkv"


def apply_clean_metadata_flags(
    cmd: Any,
    clean_title: str = "",
    *,
    src_meta: dict[str, Any] | None = None,
) -> tuple[Any, str | None]:
    """Strip container spam tags (`-map_metadata -1`) while preserving chapters & stream languages."""
    if not cmd:
        return cmd, None

    from bot.workers.encoders.encode import (
        _cmd_tokens,
        _find_ffmpeg_output_pos,
        _has_unquoted_shell_ops,
    )

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, None

    tokens = list(_cmd_tokens(cmd))
    if not tokens:
        return cmd, None

    last_in_end = 0
    for idx, tok in enumerate(tokens):
        if str(tok).lower() == "-i" and idx + 1 < len(tokens):
            last_in_end = idx + 2

    out_pos = _find_ffmpeg_output_pos(tokens)
    if out_pos < 0 or out_pos < last_in_end:
        out_pos = len(tokens)

    scan = tokens[last_in_end:out_pos]
    low_scan = [str(t).strip().lower() for t in scan]

    has_map_meta = any(t == "-map_metadata" or t.startswith("-map_metadata=") for t in low_scan)
    has_map_chapters = any(t == "-map_chapters" or t.startswith("-map_chapters=") for t in low_scan)
    has_title_meta = False
    explicit_language: set[str] = set()
    for i, t in enumerate(low_scan):
        nxt = str(scan[i + 1]).strip() if i + 1 < len(scan) else ""
        if t == "-metadata" and nxt.lower().startswith("title="):
            has_title_meta = True
        elif (t == "-metadata:s" or t.startswith("-metadata:s:")) and nxt.lower().startswith("language="):
            explicit_language.add(t)

    insert_args: list[str] = []
    if not has_map_meta:
        insert_args.extend(["-map_metadata", "-1"])
    if not has_map_chapters:
        insert_args.extend(["-map_chapters", "0"])

    safe_title = re.sub(r"[\x00-\x1f\x7f]+", " ", str(clean_title or "")).strip()
    if safe_title and not has_title_meta:
        insert_args.extend(["-metadata", f"title={safe_title}"])

    # Preserve audio/subtitle stream language tags when stripping container metadata
    if isinstance(src_meta, dict) and not has_map_meta:
        from bot.utils.audio_utils import _resolve_mapped_audio_streams

        mapped_audio = _resolve_mapped_audio_streams(tokens[:out_pos], src_meta)
        for rel_i, st in enumerate(mapped_audio):
            spec = f"-metadata:s:a:{rel_i}"
            if explicit_language.intersection((spec, "-metadata:s:a", "-metadata:s")):
                continue
            lang = str(st.get("language") or (st.get("tags") or {}).get("language") or "").strip().lower()
            if lang and lang != "und":
                insert_args.extend([spec, f"language={lang}"])

        has_sn = "-sn" in low_scan
        sub_streams = [
            s for s in (src_meta.get("subtitle_streams") or [])
            if isinstance(s, dict)
        ]
        if sub_streams and not has_sn:
            sub_map_specs = [
                str(scan[i + 1]).strip().lower()
                for i, t in enumerate(low_scan)
                if t == "-map" and i + 1 < len(scan)
            ]
            if not sub_map_specs:
                mapped_subs = sub_streams
            else:
                mapped_subs = []
                by_idx = {str(st["index"]): st for st in sub_streams if "index" in st}
                for spec in sub_map_specs:
                    key = spec.lstrip("-").rstrip("?")
                    if key in ("0", "0:s"):
                        selected = sub_streams
                    elif re.fullmatch(r"0:s:\d+", key):
                        idx = int(key.split(":")[-1])
                        selected = sub_streams[idx:idx + 1]
                    elif key.startswith("0:") and key[2:] in by_idx:
                        selected = [by_idx[key[2:]]]
                    else:
                        continue
                    if spec.startswith("-"):
                        mapped_subs = [st for st in mapped_subs if st not in selected]
                    else:
                        mapped_subs.extend(selected)
            for rel_i, st in enumerate(mapped_subs):
                spec = f"-metadata:s:s:{rel_i}"
                if explicit_language.intersection((spec, "-metadata:s:s", "-metadata:s")):
                    continue
                lang = str(st.get("language") or (st.get("tags") or {}).get("language") or "").strip().lower()
                if lang and lang != "und":
                    insert_args.extend([spec, f"language={lang}"])

    if not insert_args:
        return cmd, None

    rewritten = tokens[:out_pos] + insert_args + tokens[out_pos:]
    out_cmd = rewritten if is_list else " ".join(shlex.quote(t) for t in rewritten)
    note = "Clean metadata (chapters & stream langs kept)"
    LOGS.info(f"[clean_metadata] Injected -map_metadata -1 / -map_chapters 0 (title={safe_title or 'none'})")
    return out_cmd, note


VALID_VISUAL_RESTORE_MODES = ("off", "auto", "anime_deband", "denoise")
_VISUAL_RESTORE_EXISTING_RE = re.compile(r"\b(?:gradfun|deband|hqdn3d)\b", re.IGNORECASE)


def build_visual_restore_filter(mode: Any, category: Any = None) -> str | None:
    """Return lightweight visual restoration FFmpeg filter for `visual_restore` mode & category."""
    norm_mode = str(mode or "off").strip().lower()
    if norm_mode == "off" or norm_mode not in VALID_VISUAL_RESTORE_MODES:
        return None
    if norm_mode == "anime_deband":
        return "gradfun=strength=1.2:radius=8"
    if norm_mode == "denoise":
        return "hqdn3d=1.5:1.5:6:6"
    # mode == "auto"
    cat = str(category or "").strip().lower()
    if cat == "anime":
        return "gradfun=strength=1.2:radius=8"
    if cat in ("live_action", "film", "movie"):
        return "hqdn3d=1.5:1.5:6:6"
    return None


def preserve_source_depth(cmd, profile, tonemapped):
    from bot.workers.encoders.encode import _cmd_tokens

    tokens = list(_cmd_tokens(cmd))
    if tonemapped or "-pix_fmt" in tokens:
        return False
    return (int(profile.get("bit_depth") or 0) > 8
            or bool(re.search(r"10|12|16", str(profile.get("pix_fmt") or "")))
            or profile.get("color_transfer") in ("smpte2084", "arib-std-b67"))


def apply_visual_restore_to_cmd(
    cmd: Any,
    mode: Any = "off",
    category: Any = None,
    *,
    hdr_passthrough: bool = False,
) -> tuple[Any, str | None]:
    """Inject visual restore filter into `-vf` / `-filter_complex` without duplicating existing filters."""
    flt = build_visual_restore_filter(mode, category=category)
    if not flt or not cmd:
        return cmd, None

    from bot.workers.encoders.encode import _cmd_tokens, _has_unquoted_shell_ops

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, None

    if _detect_cmd_video_target(cmd)[0] == "copy":
        return cmd, None

    tokens = list(_cmd_tokens(cmd))
    # Avoid crushing 10-bit/12-bit or HDR precision through 8-bit `gradfun`
    if flt.startswith("gradfun"):
        if hdr_passthrough:
            return cmd, None
        for idx, tok in enumerate(tokens):
            if str(tok).strip().lower() == "-pix_fmt" and idx + 1 < len(tokens):
                pf = str(tokens[idx + 1]).strip().lower()
                if any(m in pf for m in ("10le", "10be", "p010", "p012", "12le", "12be", "16")):
                    return cmd, None

    for idx, tok in enumerate(tokens):
        low = str(tok).strip().lower()
        if low in ("-vf", "-filter:v", "-filter_complex", "-lavfi") and idx + 1 < len(tokens):
            if _VISUAL_RESTORE_EXISTING_RE.search(str(tokens[idx + 1])):
                return cmd, None

    updated = inject_vf_filter(cmd, flt, before_scale=False)
    label = "deband" if flt.startswith("gradfun") else "denoise"
    return updated, f"{label} ({flt})"


# ======================================================================
# P12: Subtitle Burn-In Re-exports (`sub_utils`)
# ======================================================================

from bot.utils.sub_utils import (  # noqa: F401
    BITMAP_SUB_CODECS,
    TEXT_SUB_CODECS,
    build_text_sub_filter,
    escape_ffmpeg_sub_path,
    extract_subtitle_and_fonts,
    inject_hardsub_into_ffmpeg_cmd,
    select_subtitle_stream,
    strip_subtitle_maps_and_codecs,
)
