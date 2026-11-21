"""Smart FFmpeg video filter helpers: Auto HDR10/HLG -> SDR tonemapping (P7) & consensus -autocrop (P8)."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
from typing import Any, Optional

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
    quote: Optional[str] = None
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
        # Preserve canonical `crop -> tonemap` ordering when no scale filter is present
        if str(filter_expr).strip().lower().startswith("zscale="):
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


def _insert_into_filter_complex(fc_str: str, filter_expr: str, *, before_scale: bool = False) -> str:
    """Safely splice `filter_expr` into `-filter_complex`.

    - `before_scale=True`: prepends onto the primary `[0:v]` / `[0:v:0]` / `[0:0]` input pad.
    - `before_scale=False`: inserts right before `[vbase]` / `[vout]` / `[vsub]` output pads
      so post-crop/scale filters (such as `subtitles=` or `drawtext=`) are not clipped,
      falling back to the primary `[0:v]`/`[0:v:0]`/`[0:0]` input pad when absent.
    """
    raw = str(fc_str or "").strip()
    n = 1
    while f"[vpre{n}]" in raw:
        n += 1
    pad = f"[vpre{n}]"
    if not raw:
        return f"[0:v]{filter_expr}{pad}"

    if not before_scale:
        for out_pad in ("[vbase]", "[vout]", "[vsub]"):
            idx = raw.find(out_pad)
            if idx > 0:
                return f"{raw[:idx]}{pad};{pad}{filter_expr}{out_pad}{raw[idx + len(out_pad):]}"

    m = _FC_VIDEO_IN_PAD_RE.search(raw)
    if m:
        matched_pad = m.group(0)
        updated = raw[:m.start()] + pad + raw[m.end():]
        return f"{matched_pad}{filter_expr}{pad};{updated}"

    if not raw.startswith("["):
        return f"{filter_expr},{raw}"
    return raw


def inject_vf_filter(cmd: Any, filter_expr: str, *, before_scale: bool = False) -> Any:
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
    vf_idx: Optional[int] = None
    fc_idx: Optional[int] = None
    for idx, tok in enumerate(rewritten):
        low = tok.lower()
        if low in ("-vf", "-filter:v") and idx + 1 < len(rewritten):
            vf_idx = idx
        elif low in ("-filter_complex", "-lavfi") and idx + 1 < len(rewritten):
            fc_idx = idx

    if vf_idx is not None:
        rewritten[vf_idx + 1] = _insert_into_vf_chain(rewritten[vf_idx + 1], expr, before_scale=before_scale)
    elif fc_idx is not None:
        rewritten[fc_idx + 1] = _insert_into_filter_complex(
            rewritten[fc_idx + 1], expr, before_scale=before_scale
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


def is_hdr_profile(profile: Optional[dict[str, Any]]) -> bool:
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
    global_codec = ""
    pix_fmt = ""
    filters: list[str] = []
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        if idx >= last_in_end:
            if low in ("-c:v", "-codec:v", "-vcodec") and idx + 1 < len(tokens):
                vcodec = tokens[idx + 1].strip().lower()
            elif low in ("-c", "-codec") and idx + 1 < len(tokens):
                global_codec = tokens[idx + 1].strip().lower()
        if low == "-pix_fmt" and idx + 1 < len(tokens):
            pix_fmt = tokens[idx + 1].strip().lower()
        elif low in ("-vf", "-filter:v", "-filter_complex", "-lavfi") and idx + 1 < len(tokens):
            filters.append(tokens[idx + 1].lower())
    return (vcodec or global_codec), pix_fmt, " ".join(filters)


def is_8bit_target_cmd(cmd: Any) -> bool:
    """Return True when the FFmpeg command targets an 8-bit SDR output format."""
    vcodec, pix_fmt, _ = _detect_cmd_video_target(cmd)
    if vcodec == "copy":
        return False
    if pix_fmt:
        if any(tag in pix_fmt for tag in ("10le", "10be", "12le", "12be", "p010", "p016")):
            return False
        if pix_fmt in _EIGHT_BIT_PIX_FMTS or pix_fmt.endswith("p"):
            return True
        return False
    # No explicit -pix_fmt: libx264 / h264 hardware encoders default to 8-bit
    return vcodec in ("libx264", "h264", "mpeg4") or vcodec.startswith("h264_")


def _resolve_hdr_zscale_input_params(src_profile: Optional[dict[str, Any]]) -> str:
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
    src_profile: Optional[dict[str, Any]] = None,
) -> str:
    alg = "mobius" if str(algo or "").strip().lower() == "mobius" else "hable"
    in_params = _resolve_hdr_zscale_input_params(src_profile)
    return (
        f"zscale=t=linear:npl=100{in_params},format=gbrpf32le,zscale=p=bt709,"
        f"tonemap={alg}:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
    )


def maybe_apply_hdr_tonemap(
    cmd: Any,
    src_profile: Optional[dict[str, Any]],
    *,
    hdr_mode: str = "auto",
) -> tuple[Any, Optional[str]]:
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
        if not is_8bit_target_cmd(cmd):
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


def parse_cropdetect_stderr(stderr_text: str) -> Optional[tuple[int, int, int, int]]:
    """Extract the most frequent valid `(w, h, x, y)` tuple from FFmpeg `cropdetect` stderr."""
    counts: dict[tuple[int, int, int, int], int] = {}
    last_seen: Optional[tuple[int, int, int, int]] = None
    for m in _CROPDETECT_RE.finditer(str(stderr_text or "")):
        w, h, x, y = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
        if w > 0 and h > 0 and x >= 0 and y >= 0:
            tup = (w, h, x, y)
            counts[tup] = counts.get(tup, 0) + 1
            last_seen = tup
    if not counts:
        return None
    best = max(counts.items(), key=lambda kv: (kv[1], kv[0] == last_seen))[0]
    return best


def compute_consensus_crop(
    samples: list[tuple[int, int, int, int]],
    *,
    src_width: int,
    src_height: int,
    max_jitter_px: int = 4,
    min_area_reduction: float = 0.04,
    max_area_reduction: float = 0.45,
) -> Optional[str]:
    """Validate 3-point cropdetect consensus (skips variable-AR IMAX, negligible <4%, or bogus >45% crops)."""
    if len(samples) < 3 or src_width < 128 or src_height < 128:
        return None

    ws = [s[0] for s in samples]
    hs = [s[1] for s in samples]
    xs = [s[2] for s in samples]
    ys = [s[3] for s in samples]

    if (
        (max(ws) - min(ws)) > max_jitter_px
        or (max(hs) - min(hs)) > max_jitter_px
        or (max(xs) - min(xs)) > max_jitter_px
        or (max(ys) - min(ys)) > max_jitter_px
    ):
        return None

    def _median(vals: list[int]) -> int:
        s_vals = sorted(vals)
        return s_vals[len(s_vals) // 2]

    w = _median(ws)
    h = _median(hs)
    x = _median(xs)
    y = _median(ys)

    # Align even coordinates (mod-2) and clamp safely inside source dimensions
    x = max(0, (x // 2) * 2)
    y = max(0, (y // 2) * 2)
    w = min(src_width - x, w)
    h = min(src_height - y, h)
    w = (w // 2) * 2
    h = (h // 2) * 2
    if w < 64 or h < 64:
        return None

    src_area = float(src_width * src_height)
    crop_area = float(w * h)
    reduction = 1.0 - (crop_area / src_area)
    if reduction < min_area_reduction or reduction > max_area_reduction:
        return None

    return f"crop={w}:{h}:{x}:{y}"


async def _probe_crop_at_timestamp(filepath: str, ts_sec: float, timeout: float = 15.0) -> Optional[tuple[int, int, int, int]]:
    argv = [
        "ffmpeg",
        "-hide_banner",
        "-ss",
        f"{max(0.0, float(ts_sec)):.2f}",
        "-i",
        str(filepath),
        "-t",
        "1.5",
        "-an",
        "-sn",
        "-dn",
        "-vf",
        "cropdetect=24:16:0",
        "-f",
        "null",
        "-",
    ]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return parse_cropdetect_stderr(stderr_b.decode("utf-8", errors="replace"))
    except Exception as exc:
        LOGS.debug(f"[autocrop] Probe at {ts_sec:.1f}s failed: {exc}")
        return None
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass


async def detect_consensus_crop(
    filepath: str,
    duration: float,
    *,
    width: int,
    height: int,
    timeout: float = 15.0,
) -> Optional[str]:
    """Run 3-point keyframe-seek `cropdetect` (20%/50%/80%) and return consensus `crop=W:H:X:Y` or None."""
    if not filepath or not os.path.isfile(filepath):
        return None
    dur = float(duration or 0.0)
    if dur <= 10.0 or int(width or 0) < 128 or int(height or 0) < 128:
        return None

    timestamps = [dur * 0.20, dur * 0.50, dur * 0.80]
    samples: list[tuple[int, int, int, int]] = []
    for ts in timestamps:
        res = await _probe_crop_at_timestamp(filepath, ts, timeout=timeout)
        if res is None:
            return None
        samples.append(res)

    return compute_consensus_crop(samples, src_width=int(width), src_height=int(height))


# ======================================================================
# P12: Subtitle Burn-In Re-exports (`sub_utils`)
# ======================================================================

from bot.utils.sub_utils import (  # noqa: E402,F401
    BITMAP_SUB_CODECS,
    TEXT_SUB_CODECS,
    build_text_sub_filter,
    escape_ffmpeg_sub_path,
    extract_subtitle_and_fonts,
    inject_hardsub_into_ffmpeg_cmd,
    select_subtitle_stream,
    strip_subtitle_maps_and_codecs,
)
