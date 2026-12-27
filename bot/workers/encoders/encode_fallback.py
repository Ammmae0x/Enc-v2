"""FFmpeg stderr diagnostics, hardware-to-software fallback, smart remux, OOM, and bloat detection."""

from __future__ import annotations

import math
import os
import re
import shlex
from typing import Any, Optional

from bot.config import _bot, conf

from .encode_cmd import (
    _cmd_tokens,
    _find_ffmpeg_token_index,
    _has_unquoted_shell_ops,
)
from .encode_progress import FFmpegProgressState

# Max bytes to retain from FFmpeg stderr for diagnostics.
# Prevents unbounded memory growth on long/verbose encodes.
_MAX_STDERR_BYTES = 65536

# Max total runtime: 48 hours. Maximum runtime protection for hung processes.
# NOTE: We intentionally do NOT use stderr-based stall detection because
# legitimate HEVC/H.265 encodes can go 30+ minutes without writing to stderr
# while actively processing frames. A false positive here would destroy
# a legitimate long encode. The 48-hour limit is the only automated kill.
_MAX_RUNTIME_S = 48 * 60 * 60  # 172800 seconds = 48 hours

def _extract_stderr_tail(stderr_bytes, max_bytes=_MAX_STDERR_BYTES):
    """Extract the most useful diagnostic portion of FFmpeg stderr.

    Retention strategy when stderr exceeds max_bytes:
    - Keep the first ~4KB (startup/version/encoder detection)
    - Keep the last ~48KB (actual errors are near the end)
    - Extract any lines containing error keywords from the middle

    This ensures bounded RAM while preserving root-cause diagnostics.
    """
    if not stderr_bytes:
        return b''
    if len(stderr_bytes) <= max_bytes:
        return stderr_bytes

    head_budget = 4096
    tail_budget = max_bytes - head_budget - 4096  # reserve 4KB for error lines
    head = stderr_bytes[:head_budget]
    tail = stderr_bytes[-tail_budget:]

    # Extract error-relevant lines from the middle section
    middle = stderr_bytes[head_budget:-tail_budget]
    error_keywords = [
        b'error', b'invalid', b'failed', b'unable',
        b'could not', b'not found', b'no such',
        b'permission denied', b'disk full',
    ]
    error_lines = []
    for line in middle.split(b'\n'):
        line_lower = line.lower()
        if any(kw in line_lower for kw in error_keywords):
            error_lines.append(line)
    error_section = b'\n'.join(error_lines[:50])  # cap at 50 error lines

    # Combine: head + error lines + tail
    result = head
    if error_section:
        result += b'\n... [middle omitted, error lines preserved] ...\n' + error_section
    result += b'\n... [tail] ...\n' + tail
    return result

def _classify_stderr(
    stderr_text,
    returncode: int | None = None,
    *,
    is_cancelled: bool = False,
    killed_by_watchdog: bool = False,
    stall_action: str | None = None,
    shutting_down: bool = False,
):
    """Classify FFmpeg failure based on exit status and stderr keywords.
    Returns a tuple (error_type, detail_line).

    Classification is conservative: keywords that appear in normal FFmpeg
    informational output (e.g. 'Stream mapping:', stream codec descriptions)
    are NOT used as classifiers.  Only keywords that are unambiguously
    associated with a specific failure mode are matched.
    """
    if is_cancelled:
        detail = (
            f"Process cancelled (exit code {returncode})"
            if returncode is not None
            else "Process cancelled"
        )
        return ("CANCELLED", detail)

    if killed_by_watchdog or stall_action in ("retry", "skip"):
        detail = (
            f"Killed by watchdog/stall handler (exit code {returncode})"
            if returncode is not None
            else "Killed by watchdog/stall handler"
        )
        return ("STALL", detail)

    if shutting_down:
        detail = (
            f"Aborted during shutdown (exit code {returncode})"
            if returncode is not None
            else "Aborted during shutdown"
        )
        return ("SHUTDOWN", detail)

    if (
        (isinstance(returncode, int) and not isinstance(returncode, bool) and returncode in (-9, 137))
        or any(marker in str(stderr_text or "").lower() for marker in _STRONG_OOM_STDERR_MARKERS)
    ):
        oom_detail = ""
        for line in reversed(str(stderr_text or "").splitlines()):
            ll = line.lower().strip()
            if any(marker in ll for marker in _OOM_STDERR_MARKERS):
                oom_detail = line.strip()
                break
        if not oom_detail:
            oom_detail = (
                f"Process killed with exit code {returncode} (SIGKILL / OOM killer)"
                if returncode is not None
                else "Out of memory (OOM killer)"
            )
        return ("OOM_KILLED", oom_detail)

    if not stderr_text:
        return ("UNKNOWN", "No FFmpeg output captured")

    text_lower = stderr_text.lower()
    lines = stderr_text.splitlines()

    # Find the most informative error line (search backwards)
    detail_line = ""
    for line in reversed(lines):
        ll = line.lower().strip()
        if any(kw in ll for kw in ['error', 'invalid', 'failed', 'unable',
                                    'could not', 'not found', 'no such',
                                    'conversion failed', 'permission denied',
                                    'disk full']):
            detail_line = line.strip()
            break
    if not detail_line and lines:
        detail_line = lines[-1].strip()

    # --- INPUT errors: file/source problems ---
    if any(kw in text_lower for kw in ['no such file', 'no input file',
                                        'unable to open input']):
        return ("INPUT_ERROR", detail_line)

    # --- DECODER errors: codec/format decode failures ---
    # NOTE: 'codec' alone is NOT used — it appears in normal stream info.
    if any(kw in text_lower for kw in ['no decoder', 'decoder error',
                                        'pixel format', 'bit depth',
                                        'could not open codec']):
        return ("DECODER_ERROR", detail_line)

    # --- FILTER errors: filter graph failures ---
    # NOTE: 'format' alone is NOT used — it appears in stream info.
    if any(kw in text_lower for kw in ['buffersink', 'filter error',
                                        'setsar', 'setpts',
                                        'invalid filter', 'filtergraph']):
        return ("FILTER_ERROR", detail_line)

    # --- ENCODER errors: encoding failures ---
    if any(kw in text_lower for kw in ['encoder error', 'encoder not found',
                                        'error opening output codec',
                                        'error initializing output stream',
                                        'unknown encoder']):
        return ("ENCODER_ERROR", detail_line)

    # --- MUX errors: container/output format problems ---
    # NOTE: 'stream mapping' is NOT used — it's normal FFmpeg info output.
    if any(kw in text_lower for kw in ['muxer error', 'mux error',
                                        'invalid muxer',
                                        'could not find tag',
                                        'output format']):
        return ("MUX_ERROR", detail_line)

    # --- IO errors: filesystem/permission problems ---
    if any(kw in text_lower for kw in ['permission denied', 'read-only',
                                        'disk full', 'no space',
                                        'i/o error', 'input/output error']):
        return ("IO_ERROR", detail_line)

    # --- Generic FFmpeg errors (catch-all) ---
    if any(kw in text_lower for kw in ['conversion failed', 'error',
                                        'invalid', 'failed']):
        return ("FFMPEG_ERROR", detail_line)

    return ("UNKNOWN", detail_line)

_HW_TO_SW_CODEC = {
    "hevc_nvenc": "libx265",
    "hevc_vaapi": "libx265",
    "hevc_qsv": "libx265",
    "hevc_amf": "libx265",
    "hevc_videotoolbox": "libx265",
    "h264_nvenc": "libx264",
    "h264_vaapi": "libx264",
    "h264_qsv": "libx264",
    "h264_amf": "libx264",
    "h264_videotoolbox": "libx264",
    "av1_nvenc": "libsvtav1",
    "av1_vaapi": "libsvtav1",
    "av1_qsv": "libsvtav1",
    "av1_amf": "libsvtav1",
}

_HW_PRESET_TO_SW = {
    "p1": "veryfast",
    "p2": "veryfast",
    "p3": "fast",
    "hp": "fast",
    "p4": "medium",
    "hq": "medium",
    "ll": "medium",
    "llhq": "medium",
    "llhp": "fast",
    "p5": "slow",
    "p6": "slow",
    "p7": "slow",
    "bd": "medium",
    "lossless": "medium",
    "losslesshp": "fast",
}

_HW_TUNE_VALUES = frozenset({"hq", "ll", "ull", "lossless"})

_SVTAV1_PRESET_MAP = {
    "ultrafast": "12",
    "superfast": "11",
    "veryfast": "10",
    "faster": "9",
    "fast": "8",
    "medium": "6",
    "slow": "4",
    "slower": "3",
    "veryslow": "2",
    "placebo": "1",
    "p1": "10",
    "p2": "10",
    "p3": "8",
    "hp": "8",
    "p4": "6",
    "hq": "6",
    "ll": "6",
    "llhq": "6",
    "llhp": "8",
    "p5": "4",
    "p6": "4",
    "p7": "4",
    "bd": "6",
    "lossless": "6",
    "losslesshp": "8",
}

_HW_PIX_FMTS = frozenset({
    "vaapi",
    "vaapi_vld",
    "cuda",
    "qsv",
    "dxva2_vld",
    "d3d11",
    "d3d11va_vld",
    "videotoolbox_vld",
})

def map_preset_for_sw_codec(sw_codec: str, preset: Any) -> str:
    """Normalize an encoder preset for `sw_codec` (converting named/HW presets for libsvtav1)."""
    raw = str(preset or "").strip()
    low = raw.lower()
    if "svtav1" in str(sw_codec or "").lower():
        if low in _SVTAV1_PRESET_MAP:
            return _SVTAV1_PRESET_MAP[low]
        if raw.isdigit() and 0 <= int(raw) <= 13:
            return raw
        return "8"
    return _HW_PRESET_TO_SW.get(low, raw)

_HW_STRIP_PAIR_FLAGS = frozenset({
    "-hwaccel",
    "-hwaccel_output_format",
    "-hwaccel_device",
    "-vaapi_device",
    "-init_hw_device",
    "-filter_hw_device",
    "-gpu",
    "-rc",
    "-spatial_aq",
    "-spatial-aq",
    "-temporal_aq",
    "-temporal-aq",
    "-b_ref_mode",
    "-rc-lookahead",
    "-qp_i",
    "-qp_p",
    "-qp_b",
    "-low_power",
})

_VIDEO_ENC_STRIP_PAIR_FLAGS = frozenset({
    "-crf",
    "-cq",
    "-qp",
    "-global_quality",
    "-preset",
    "-preset:v",
    "-tune",
    "-pix_fmt",
    "-profile:v",
    "-level",
    "-b:v",
    "-maxrate",
    "-bufsize",
    "-x265-params",
    "-x264-params",
    "-svtav1-params",
}) | _HW_STRIP_PAIR_FLAGS

def _split_top_level_colons(body: str) -> list[str]:
    """Split filter option string on top-level ':' outside quotes and parentheses."""
    opts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False
    for ch in str(body or ""):
        if quote:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == ":" and depth == 0:
            opts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        opts.append("".join(buf).strip())
    return opts

def _split_top_level_semicolons(expr: str) -> list[str]:
    """Split `-filter_complex` string on top-level ';' outside quotes and parentheses."""
    chains: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False
    for ch in str(expr or ""):
        if quote:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == ";" and depth == 0:
            seg = "".join(buf).strip()
            if seg:
                chains.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        chains.append(tail)
    return chains

def _clean_hw_vf_string(vf_str: str) -> str:
    """Remove HW upload/format stages and simplify scale_vaapi/scale_cuda/scale_qsv filters."""
    from bot.utils.video_filters import _split_top_level_commas

    parts = [p.strip() for p in _split_top_level_commas(str(vf_str or "")) if p.strip()]
    kept = []
    for part in parts:
        low = part.lower()
        if (
            low.startswith(("hwupload", "hwdownload"))
            or low in ("format=vaapi", "format=nv12", "format=qsv", "format=cuda")
        ):
            continue
        m_scale = re.match(r"^scale_(?:vaapi|cuda|qsv)=(.+)$", part, flags=re.IGNORECASE)
        if m_scale:
            opts = [o.strip() for o in _split_top_level_colons(m_scale.group(1)) if o.strip()]
            w_val = h_val = None
            pos_idx = 0
            for o in opts:
                if "=" in o:
                    k, v = o.split("=", 1)
                    kl = k.strip().lower()
                    if kl in ("w", "width"):
                        w_val = v.strip()
                    elif kl in ("h", "height"):
                        h_val = v.strip()
                else:
                    if pos_idx == 0:
                        w_val = o
                    elif pos_idx == 1:
                        h_val = o
                    pos_idx += 1
            if w_val or h_val:
                kept.append(f"scale={w_val or '-2'}:{h_val or '-2'}")
            continue
        kept.append(part)
    return ",".join(kept)

def _clean_hw_filter_complex_string(fc_str: str) -> str:
    """Clean HW upload/download and scale_* filters inside a `-filter_complex` graph."""
    chains = _split_top_level_semicolons(fc_str)
    if not chains:
        return _clean_hw_vf_string(fc_str)
    out_chains: list[str] = []
    for chain in chains:
        m_lead = re.match(r"^((?:\[[^\]]+\])+)", chain)
        lead = m_lead.group(1) if m_lead else ""
        rest = chain[len(lead):]
        m_trail = re.search(r"((?:\[[^\]]+\])+)$", rest)
        trail = m_trail.group(1) if m_trail else ""
        body = rest[: len(rest) - len(trail)] if trail else rest
        cleaned_body = _clean_hw_vf_string(body)
        if not cleaned_body:
            if lead and trail:
                out_chains.append(f"{lead}null{trail}")
            continue
        out_chains.append(f"{lead}{cleaned_body}{trail}")
    return ";".join(out_chains)

def _detect_target_hw_codec(tokens: list[str]) -> str | None:
    for idx, tok in enumerate(tokens):
        if tok in ("-c:v", "-codec:v", "-vcodec") and idx + 1 < len(tokens):
            val = tokens[idx + 1].lower()
            if val in _HW_TO_SW_CODEC:
                return val
    return None

def detect_hw_encoder_failure(
    stderr_text: str,
    progress_state: Optional["FFmpegProgressState"],
    cmd: Any,
) -> bool:
    """Return True if FFmpeg failed at startup (0 frames) due to a HW encoder init error."""
    frames = getattr(progress_state, "frame", None) if progress_state else None
    processed_s = progress_state.get_processed_seconds() if progress_state else 0.0
    if frames not in (None, 0) or processed_s > 0.1:
        return False

    tokens = _cmd_tokens(cmd)
    has_hw = _detect_target_hw_codec(tokens) is not None or any(
        t in ("-hwaccel", "-vaapi_device", "-init_hw_device") for t in tokens
    )
    if not has_hw:
        return False

    low = (stderr_text or "").lower()
    hw_keywords = (
        "nvenc",
        "libcuda",
        "cuda",
        "vaapi",
        "qsv",
        "amf",
        "mfx",
        "videotoolbox",
        "hwaccel",
        "cannot load",
        "no capable devices",
        "no nvenc capable",
        "device creation failed",
        "cannot open display",
        "failed initialising",
        "failed to initialise",
        "driver does not support",
        "unknown encoder",
        "error while opening encoder",
        "error initializing output stream",
    )
    return any(kw in low for kw in hw_keywords)

def rewrite_hw_to_sw_command(cmd: Any) -> tuple[Any, tuple[str, str] | None]:
    """Rewrite a hardware-accelerated FFmpeg command to its software equivalent.

    Returns `(rewritten_cmd, (hw_codec, sw_codec))` or `(cmd, None)` if no HW codec found.
    """
    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, None
    tokens = _cmd_tokens(cmd)
    hw_codec = _detect_target_hw_codec(tokens)
    if not hw_codec:
        return cmd, None
    sw_codec = _HW_TO_SW_CODEC[hw_codec]

    rewritten: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if low in ("-c:v", "-codec:v", "-vcodec") and nxt is not None:
            rewritten.extend([tok, sw_codec if nxt.lower() == hw_codec else nxt])
            i += 2
            continue
        if low in _HW_STRIP_PAIR_FLAGS:
            i += 2 if nxt is not None else 1
            continue
        if low == "-tune" and nxt is not None and nxt.lower() in _HW_TUNE_VALUES:
            i += 2
            continue
        if low == "-pix_fmt" and nxt is not None:
            rewritten.extend([tok, "yuv420p" if nxt.lower() in _HW_PIX_FMTS else nxt])
            i += 2
            continue
        if low in ("-cq", "-qp", "-global_quality") and nxt is not None:
            rewritten.extend(["-crf", nxt])
            i += 2
            continue
        if low in ("-preset", "-preset:v") and nxt is not None:
            mapped_preset = map_preset_for_sw_codec(sw_codec, nxt)
            rewritten.extend([tok, mapped_preset])
            i += 2
            continue
        if low in ("-vf", "-filter:v") and nxt is not None:
            cleaned_vf = _clean_hw_vf_string(nxt)
            if cleaned_vf:
                rewritten.extend([tok, cleaned_vf])
            i += 2
            continue
        if low in ("-filter_complex", "-lavfi") and nxt is not None:
            cleaned_fc = _clean_hw_filter_complex_string(nxt)
            if cleaned_fc:
                rewritten.extend([tok, cleaned_fc])
            i += 2
            continue

        rewritten.append(tok)
        i += 1

    if is_list:
        return rewritten, (hw_codec, sw_codec)
    return " ".join(shlex.quote(t) for t in rewritten), (hw_codec, sw_codec)

def _codec_family(codec_name: str) -> str | None:
    c = (codec_name or "").strip().lower()
    if not c:
        return None
    if c in ("hevc", "h265", "libx265") or c.startswith("hevc_"):
        return "hevc"
    if c in ("h264", "avc", "avc1", "libx264") or c.startswith("h264_"):
        return "h264"
    if c in ("av1", "libsvtav1", "libaom-av1") or c.startswith("av1_"):
        return "av1"
    return None

def _parse_scale_dim_bound(expr: str) -> int | None:
    """Extract numeric upper-bound pixel dimension from simple FFmpeg scale exprs, or None if auto/unbounded."""
    s = str(expr or "").strip().strip("'\"")
    if not s:
        return None
    if re.fullmatch(r"-\d+", s):
        return None  # aspect-preserving auto dimension (-1, -2, -4)
    if re.fullmatch(r"\d+", s):
        val = int(s)
        return val if val > 0 else None
    m_min = re.fullmatch(r"min\(\s*(\d+)\s*,\s*i[wh]\s*\)|min\(\s*i[wh]\s*,\s*(\d+)\s*\)", s, flags=re.IGNORECASE)
    if m_min:
        num = m_min.group(1) or m_min.group(2)
        return int(num) if num and int(num) > 0 else None
    return -1  # unrecognized complex expression -> treat as active transform

def _parse_even_min_cap(expr: str | None, axis: str) -> int | None:
    """Recognize only the built-in even-rounded cap for the requested axis."""
    match = re.fullmatch(
        rf"trunc\(\s*min\(\s*(?:(\d+)\s*,\s*{axis}|{axis}\s*,\s*(\d+))\s*\)\s*/\s*2\s*\)\s*\*\s*2",
        str(expr or "").strip().strip("'\""),
        flags=re.IGNORECASE,
    )
    return int(match.group(1) or match.group(2)) // 2 * 2 if match else None


def _parse_vf_for_smart_remux(vf_str: str, src_w: int, src_h: int) -> tuple[bool, int | None]:
    """Return `(is_noop, target_height)` if `-vf` only contains no-op scale filters for `(src_w, src_h)`."""
    raw = str(vf_str or "").strip()
    if not raw:
        return True, None
    # Reject complex filtergraph syntax (semicolons, pad labels)
    if ";" in raw or "[" in raw or "]" in raw:
        return False, None

    # Split top-level commas (outside parentheses/quotes/escapes)
    from bot.utils.video_filters import _split_top_level_commas

    parts = _split_top_level_commas(raw)

    target_h_bound: int | None = None
    for part in parts:
        m = re.match(r"^scale=(.+)$", part, flags=re.IGNORECASE)
        if not m:
            return False, None  # Non-scale filter (crop, watermark, tonemap, etc.) requires encode
        body = m.group(1).strip()
        opts = _split_top_level_colons(body)

        w_expr = h_expr = None
        pos_idx = 0
        for opt in opts:
            if "=" in opt:
                k, v = opt.split("=", 1)
                kl = k.strip().lower()
                if kl in ("w", "width"):
                    w_expr = v.strip()
                elif kl in ("h", "height"):
                    h_expr = v.strip()
                elif kl in ("flags", "force_original_aspect_ratio", "force_divisible_by"):
                    continue
                else:
                    return False, None
            else:
                if pos_idx == 0:
                    w_expr = opt
                elif pos_idx == 1:
                    h_expr = opt
                pos_idx += 1

        # The built-in capped scale expressions round down to an even
        # dimension. The complementary -2 dimension is unchanged only when
        # both source dimensions are even and the capped axis fits. Recognize
        # these precise expressions, not arbitrary arithmetic.
        even_h = _parse_even_min_cap(h_expr, "ih") if str(w_expr or "").strip().strip("'\"") == "-2" else None
        even_w = _parse_even_min_cap(w_expr, "iw") if str(h_expr or "").strip().strip("'\"") == "-2" else None
        if even_h is not None or even_w is not None:
            if (
                src_w <= 0 or src_h <= 0 or src_w % 2 or src_h % 2
                or (even_h is not None and even_h < src_h)
                or (even_w is not None and even_w < src_w)
                or any(opt.split("=", 1)[0].strip().lower() in ("force_original_aspect_ratio", "force_divisible_by") for opt in opts)
            ):
                return False, even_h
            if even_h is not None:
                target_h_bound = even_h if target_h_bound is None else min(target_h_bound, even_h)
            # A width cap imposes no additional height limit on portrait media.
            continue

        w_bound = _parse_scale_dim_bound(w_expr) if w_expr is not None else None
        h_bound = _parse_scale_dim_bound(h_expr) if h_expr is not None else None
        if w_bound == -1 or h_bound == -1:
            return False, None
        # Need known source dimensions to confirm scale is truly a no-op
        if src_w <= 0 or src_h <= 0:
            return False, None
        if w_bound is not None and src_w > w_bound:
            return False, h_bound
        if h_bound is not None and src_h > h_bound:
            return False, h_bound
        # For fixed explicit `scale=-2:1080` (not `min()`), require source matches target height
        # (unless height is already <= target via min() or <= target_height ceiling — no-op check:
        # upscaling e.g. 480p -> 1080p is NOT a no-op if user explicitly asked for scale=-2:1080 without min())
        is_min_h = bool(h_expr and "min(" in str(h_expr).lower())
        is_min_w = bool(w_expr and "min(" in str(w_expr).lower())
        if h_bound is not None and not is_min_h and src_h < h_bound:
            return False, h_bound
        if w_bound is not None and not is_min_w and src_w < w_bound:
            return False, h_bound
        if h_bound is not None:
            target_h_bound = h_bound if target_h_bound is None else min(target_h_bound, h_bound)
        elif w_bound is not None:
            inferred_h = int(round(w_bound * 9.0 / 16.0))
            target_h_bound = inferred_h if target_h_bound is None else min(target_h_bound, inferred_h)

    return True, target_h_bound

def maybe_prepare_smart_remux(
    cmd: Any,
    src_meta: dict[str, Any] | None,
    *,
    max_kbps: int | None = None,
    max_height: int | None = None,
    allow_more_efficient: bool = False,
) -> tuple[Any, bool, str]:
    """Smart Remux v2: swap to `-c:v copy` when codec matches, bitrate/height are within ceiling,
    and no active visual transform (crop/watermark/tonemap/scale-down) is required."""
    if not src_meta or not cmd:
        return cmd, False, ""

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, False, ""

    tokens = _cmd_tokens(cmd)
    if not tokens:
        return cmd, False, ""
    for t in tokens:
        tl = t.lower()
        if (
            tl in (
                "-filter_complex", "-lavfi", "-filter_complex_script",
                "-s", "-r", "-aspect", "-crop", "-transpose",
                "-color_primaries", "-color_trc", "-colorspace",
                "-fps_mode", "-vsync", "-frames:v", "-vframes",
                "-b:v", "-b:v:0", "-maxrate", "-bufsize",
            )
            or tl.startswith(("-filter_script", "-vf:", "-filter:v:", "-pix_fmt:v:", "-s:", "-r:", "-b:v:"))
        ):
            return cmd, False, ""

    ff_idx = _find_ffmpeg_token_index(tokens)
    scan_start = (ff_idx + 1) if ff_idx is not None else 0
    last_in_end = scan_start
    for idx in range(scan_start, len(tokens)):
        if str(tokens[idx]).lower() == "-i" and idx + 1 < len(tokens):
            last_in_end = idx + 2

    src_w = int(src_meta.get("width") or 0)
    src_h = int(src_meta.get("height") or 0)
    src_bps = float(
        src_meta.get("vbitrate_bps")
        or src_meta.get("bitrate_bps")
        or src_meta.get("bitrate")
        or 0.0
    )
    src_kbps = src_bps / 1000.0 if src_bps > 0 else 0.0
    src_pix_fmt = str(src_meta.get("pix_fmt") or "").strip().lower()

    scale_target_h: int | None = None
    strip_vf = False
    for idx in range(last_in_end, len(tokens)):
        tok = tokens[idx]
        low = tok.lower()
        nxt = tokens[idx + 1].strip().lower() if idx + 1 < len(tokens) else ""
        if low in ("-vf", "-filter:v") and idx + 1 < len(tokens):
            is_noop, scale_h = _parse_vf_for_smart_remux(tokens[idx + 1], src_w, src_h)
            if not is_noop:
                return cmd, False, ""
            strip_vf = True
            if scale_h is not None:
                scale_target_h = scale_h if scale_target_h is None else min(scale_target_h, scale_h)
        elif low in ("-pix_fmt", "-pix_fmt:v", "-pix_fmt:v:0") and nxt:
            if not src_pix_fmt or nxt != src_pix_fmt:
                return cmd, False, ""
        elif any(low.startswith(p) for p in ("-pix_fmt=", "-pix_fmt:v=", "-pix_fmt:v:0=")):
            req_pf = low.split("=", 1)[1].strip()
            if not src_pix_fmt or req_pf != src_pix_fmt:
                return cmd, False, ""

    target_codec = None
    primary_cv_flags = ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0")
    for idx in range(last_in_end, len(tokens)):
        tok = tokens[idx]
        low = tok.lower()
        if low in primary_cv_flags and idx + 1 < len(tokens):
            target_codec = tokens[idx + 1]
            break
        if any(low.startswith(f"{f}=") for f in primary_cv_flags):
            target_codec = tok.split("=", 1)[1]
            break

    if not target_codec or target_codec.lower() == "copy":
        return cmd, False, ""

    target_fam = _codec_family(target_codec)
    src_fam = _codec_family(str(src_meta.get("vcodec") or ""))
    if not target_fam or not src_fam:
        return cmd, False, ""
    if target_fam != src_fam and not (allow_more_efficient and (target_fam, src_fam) in {
        ("h264", "hevc"), ("h264", "av1"), ("hevc", "av1"),
    }):
        return cmd, False, ""

    eff_max_kbps = (
        int(max_kbps)
        if max_kbps is not None
        else int(getattr(_bot, "smart_remux_max_kbps", getattr(conf, "SMART_REMUX_MAX_KBPS", 2500)) or 0)
    )
    eff_max_h = (
        int(max_height)
        if max_height is not None
        else int(getattr(_bot, "smart_remux_max_height", getattr(conf, "SMART_REMUX_MAX_HEIGHT", 1080)) or 0)
    )
    if scale_target_h is not None and scale_target_h > 0:
        eff_max_h = min(eff_max_h, scale_target_h) if eff_max_h > 0 else scale_target_h

    if eff_max_kbps > 0 and (src_kbps <= 0 or src_kbps > eff_max_kbps):
        return cmd, False, ""
    if eff_max_h > 0 and src_h > 0 and src_h > eff_max_h:
        return cmd, False, ""

    rewritten: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if i >= last_in_end:
            if low in primary_cv_flags and nxt is not None:
                rewritten.extend([tok, "copy"])
                i += 2
                continue
            if any(low.startswith(f"{f}=") for f in primary_cv_flags):
                rewritten.append(f"{tok.split('=', 1)[0]}=copy")
                i += 1
                continue
            if strip_vf and low in ("-vf", "-filter:v"):
                i += 2 if nxt is not None else 1
                continue
            if low in _VIDEO_ENC_STRIP_PAIR_FLAGS:
                i += 2 if nxt is not None else 1
                continue
        rewritten.append(tok)
        i += 1

    meta_bits = [str(src_meta.get("vcodec"))]
    if src_h > 0:
        meta_bits.append(f"{src_h}p")
    if src_kbps > 0:
        meta_bits.append(f"{int(round(src_kbps))}kbps")
    note = f"{' '.join(meta_bits)} -> copy"
    if is_list:
        return rewritten, True, note
    return " ".join(shlex.quote(t) for t in rewritten), True, note

_STRONG_OOM_STDERR_MARKERS = (
    "cannot allocate memory",
    "out of memory",
    "std::bad_alloc",
    "memory allocation failed",
    "oom-killer",
    "oom killer",
    "failed to allocate",
)

_OOM_STDERR_MARKERS = (
    "killed",
    *_STRONG_OOM_STDERR_MARKERS,
)

def detect_oom_failure(returncode: int | None, stderr_text: str) -> bool:
    """Return True when FFmpeg was terminated by SIGKILL/OOM (`-9`/`137` or OOM stderr)."""
    if isinstance(returncode, int) and not isinstance(returncode, bool) and returncode in (-9, 137):
        return True
    low = str(stderr_text or "").lower()
    return any(marker in low for marker in _OOM_STDERR_MARKERS)

def _norm_history_filename(name: str) -> str:
    return re.sub(r"\s+", " ", os.path.basename(str(name or "").strip())).casefold()

def _history_byte_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if count <= 0 or (isinstance(value, float) and count != value):
        return 0
    return count


def _history_saved_pct(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        pct = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return pct if math.isfinite(pct) else 0.0


def detect_already_encoded_duplicate(
    name: str,
    input_bytes: int,
    history_dict: dict | None,
) -> dict[str, Any] | None:
    """Detect whether an identical file or previously encoded output appears in `encode_history`."""
    input_bytes = _history_byte_count(input_bytes)
    if not isinstance(history_dict, dict) or not input_bytes:
        return None
    records = history_dict.get("records") or []
    if not isinstance(records, list) or not records:
        return None
    target_norm = _norm_history_filename(name)
    for rec in reversed(records[-100:]):
        if not isinstance(rec, dict):
            continue
        rec_name = str(rec.get("name") or "")
        # This advisory pre-encode lookup must not fail the current job if a
        # restored history row contains incomplete or non-finite metadata.
        rec_in = _history_byte_count(rec.get("input_bytes"))
        rec_out = _history_byte_count(rec.get("output_bytes"))
        if rec_out > 0 and rec_out == input_bytes:
            return {
                "match_kind": "already_encoded_output",
                "prev_name": rec_name,
                "prev_output_bytes": rec_out,
                "prev_saved_pct": _history_saved_pct(rec.get("saved_pct")),
            }
        if target_norm and _norm_history_filename(rec_name) == target_norm and rec_in == input_bytes:
            return {
                "match_kind": "identical_source",
                "prev_name": rec_name,
                "prev_output_bytes": rec_out,
                "prev_saved_pct": _history_saved_pct(rec.get("saved_pct")),
            }
    return None

def evaluate_output_bloat(
    input_bytes: int,
    output_bytes: int,
    max_ratio: float = 0.98,
) -> tuple[bool, float]:
    """Return `(is_bloated, ratio)` when encoded output reaches or exceeds `max_ratio` of input."""
    if not input_bytes or input_bytes <= 0 or not output_bytes or output_bytes <= 0:
        return False, 0.0
    ratio = float(output_bytes) / float(input_bytes)
    threshold = max(0.01, float(max_ratio or 0.98))
    return bool(ratio >= threshold), ratio
