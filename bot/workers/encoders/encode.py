import asyncio
import math
import os
import re
import shlex
import shutil
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import psutil

from bot import LOGS, pyro
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.utils.bot_utils import (
    code,
    decode,
    enc_canceller,
    get_codec,
    hbs,
    stdr,
    sync_to_async,
)
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.callback_protocol import register_job_token, safe_display_name
from bot.utils.log_utils import logger
from bot.utils.msg_utils import extract_chat_id, extract_client, extract_message_id
from bot.utils.os_utils import get_file_duration
from bot.utils.tg_gate import tg_gate
from bot.utils.time_utils import format_eta_line, format_eta_value
from bot.utils.ui_utils import (
    expandable_quote,
    html_escape,
    render_progress_bar,
    ui_button,
)

def_enc_msg = "**Currently Encoding {}:**\n└`{}`\n\n{}**⏳This Might Take A While⏳**"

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


def _has_unquoted_shell_ops(cmd_str: str) -> bool:
    """Return True if `cmd_str` contains unquoted shell pipeline/redirection operators."""
    text = str(cmd_str or "")
    quote: str | None = None
    escaped = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if quote == "'" and ch == "'":
                quote = None
            elif quote == '"':
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    quote = None
            i += 1
            continue
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in ("|", ";", ">"):
            return True
        if text[i : i + 2] in ("&&", "||"):
            return True
        i += 1
    if quote is not None:
        return any(op in text for op in ("|", ";", "&&", "||", ">"))
    return False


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


def _cmd_tokens(cmd: Any) -> list[str]:
    if isinstance(cmd, (list, tuple)):
        return [str(x) for x in cmd]
    cleaned = sanitize_ffmpeg_template(cmd)
    try:
        return shlex.split(cleaned, posix=True)
    except ValueError:
        return cleaned.split()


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
            tl in ("-filter_complex", "-lavfi", "-filter_complex_script", "-s", "-r", "-aspect")
            or tl.startswith(("-filter_script", "-vf:", "-filter:v:"))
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
    src_bps = float(src_meta.get("vbitrate_bps") or src_meta.get("bitrate_bps") or 0.0)
    src_kbps = src_bps / 1000.0 if src_bps > 0 else 0.0

    scale_target_h: int | None = None
    strip_vf = False
    for idx in range(last_in_end, len(tokens)):
        tok = tokens[idx]
        if tok.lower() in ("-vf", "-filter:v") and idx + 1 < len(tokens):
            is_noop, scale_h = _parse_vf_for_smart_remux(tokens[idx + 1], src_w, src_h)
            if not is_noop:
                return cmd, False, ""
            strip_vf = True
            if scale_h is not None:
                scale_target_h = scale_h if scale_target_h is None else min(scale_target_h, scale_h)

    target_codec = None
    for idx in range(last_in_end, len(tokens)):
        tok = tokens[idx]
        if tok.lower() in ("-c:v", "-codec:v", "-vcodec") and idx + 1 < len(tokens):
            target_codec = tokens[idx + 1]
            break

    if not target_codec or target_codec.lower() == "copy":
        return cmd, False, ""

    target_fam = _codec_family(target_codec)
    src_fam = _codec_family(str(src_meta.get("vcodec") or ""))
    if not target_fam or not src_fam or target_fam != src_fam:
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

    if eff_max_kbps > 0 and src_kbps > 0 and src_kbps > eff_max_kbps:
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
            if low in ("-c:v", "-codec:v", "-vcodec") and nxt is not None:
                rewritten.extend([tok, "copy"])
                i += 2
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


def detect_already_encoded_duplicate(
    name: str,
    input_bytes: int,
    history_dict: dict | None,
) -> dict[str, Any] | None:
    """Detect whether an identical file or previously encoded output appears in `encode_history`."""
    if not isinstance(history_dict, dict) or not input_bytes or input_bytes <= 0:
        return None
    records = history_dict.get("records") or []
    if not isinstance(records, list) or not records:
        return None
    target_norm = _norm_history_filename(name)
    for rec in reversed(records[-100:]):
        if not isinstance(rec, dict):
            continue
        rec_name = str(rec.get("name") or "")
        rec_in = int(rec.get("input_bytes") or 0)
        rec_out = int(rec.get("output_bytes") or 0)
        if rec_out > 0 and rec_out == input_bytes:
            return {
                "match_kind": "already_encoded_output",
                "prev_name": rec_name,
                "prev_output_bytes": rec_out,
                "prev_saved_pct": float(rec.get("saved_pct") or 0.0),
            }
        if target_norm and _norm_history_filename(rec_name) == target_norm and rec_in == input_bytes:
            return {
                "match_kind": "identical_source",
                "prev_name": rec_name,
                "prev_output_bytes": rec_out,
                "prev_saved_pct": float(rec.get("saved_pct") or 0.0),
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


_FFMPEG_STANDALONE_FLAGS = frozenset({
    "-y", "-n", "-nostats", "-stats", "-hide_banner", "-nostdin", "-stdin",
    "-an", "-sn", "-dn", "-vn", "-mn",
    "-re", "-shortest", "-copyts", "-start_at_zero", "-copytb",
    "-bitexact", "-noautorotate", "-autorotate", "-accurate_seek", "-noaccurate_seek",
    "-fix_sub_duration", "-ignore_unknown", "-copy_unknown",
    "-benchmark", "-benchmark_all", "-report", "-dump", "-hex", "-xerror",
    "-intra", "-sameq", "-same_quant", "-deinterlace", "-psnr", "-vstats", "-qphist",
    "-fastfirstpass",
})

_FFMPEG_VALUE_FLAGS = frozenset({
    "-i", "-f", "-c", "-codec", "-vcodec", "-acodec", "-scodec", "-dcodec",
    "-map", "-map_metadata", "-map_chapters", "-map_channel",
    "-vf", "-af", "-lavfi", "-filter_complex", "-filter_complex_script", "-filter_script",
    "-ss", "-t", "-to", "-sseof", "-itsoffset", "-itsscale",
    "-crf", "-cq", "-qp", "-global_quality", "-q", "-qscale",
    "-b", "-ab", "-vb", "-maxrate", "-minrate", "-bufsize", "-bitrate",
    "-preset", "-tune", "-profile", "-level", "-pix_fmt",
    "-threads", "-filter_threads", "-filter_complex_threads",
    "-x264-params", "-x265-params", "-svtav1-params", "-aom-params", "-vpx-params",
    "-movflags", "-metadata", "-disposition", "-tag", "-vtag", "-atag", "-stag",
    "-aspect", "-s", "-r", "-ar", "-ac", "-channel_layout", "-channels",
    "-g", "-keyint_min", "-sc_threshold", "-bf", "-b_strategy", "-refs",
    "-rc", "-rc-lookahead", "-lookahead", "-aq-mode", "-aq-strength",
    "-spatial-aq", "-temporal-aq", "-b_ref_mode", "-low_power",
    "-hwaccel", "-hwaccel_device", "-hwaccel_output_format",
    "-vaapi_device", "-init_hw_device", "-filter_hw_device",
    "-color_primaries", "-color_trc", "-colorspace", "-color_range", "-chroma_sample_location",
    "-pass", "-passlogfile", "-fs", "-max_muxing_queue_size",
    "-muxdelay", "-muxpreload", "-avoid_negative_ts", "-fflags", "-flags",
    "-err_detect", "-strict", "-vsync", "-fps_mode", "-async",
    "-vframes", "-aframes", "-dframes", "-frames",
    "-progress", "-loglevel", "-v", "-stream_loop", "-analyzeduration", "-probesize",
    "-thread_queue_size", "-rtbufsize", "-reconnect", "-reconnect_streamed", "-reconnect_delay_max",
    "-sws_flags", "-program", "-streamid", "-target", "-shortest_buf_duration",
    "-enc_time_base", "-muxrate", "-preload", "-max_interleave_delta", "-bsf",
    "-slang", "-alang", "-vlang", "-vpre", "-apre", "-spre", "-fpre", "-pre",
})

_FFMPEG_VALUE_FLAG_PREFIXES = (
    "-c:", "-codec:", "-b:", "-q:", "-qscale:", "-filter:", "-filter_script:",
    "-vf:", "-af:", "-frames:", "-metadata:", "-disposition:", "-tag:",
    "-preset:", "-profile:", "-level:", "-tune:", "-bufsize:", "-maxrate:", "-minrate:",
    "-rc:", "-bsf:", "-f:", "-streamid:", "-itsscale:", "-pass:", "-passlogfile:",
)


def _find_ffmpeg_output_pos(tokens: list[str]) -> int:
    """Return insertion index right before FFmpeg's output path token via forward option-pairing scan."""
    n = len(tokens)
    if n == 0:
        return 0
    ff_idx = _find_ffmpeg_token_index(tokens)
    start = (ff_idx + 1) if ff_idx is not None else 0

    last_in_end = start
    for idx in range(start, n):
        if str(tokens[idx]).lower() == "-i" and idx + 1 < n:
            last_in_end = idx + 2

    i = start
    while i < n:
        tok = str(tokens[i])
        low = tok.lower()
        if tok == "--":
            return min(n, i + 1)
        if not tok.startswith("-") or tok == "-":
            if i >= last_in_end:
                return i
            i += 1
            continue
        if low in _FFMPEG_STANDALONE_FLAGS:
            i += 1
            continue
        if low in _FFMPEG_VALUE_FLAGS or low.startswith(_FFMPEG_VALUE_FLAG_PREFIXES):
            i += 2 if i + 1 < n else 1
            continue
        if "=" in tok:
            i += 1
            continue
        nxt = str(tokens[i + 1]) if i + 1 < n else None
        if nxt is None or (nxt.startswith("-") and nxt != "-"):
            i += 1
            continue
        if all(str(tokens[k]).lower() in _FFMPEG_STANDALONE_FLAGS for k in range(i + 2, n)):
            i += 1
            continue
        i += 2

    return n


def _collapse_unquoted_newlines(text: str) -> str:
    """Replace raw newlines outside single/double quotes with single spaces."""
    if "\n" not in text and "\r" not in text:
        return text
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            out.append(ch)
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_double = False
            out.append(ch)
            i += 1
        else:
            if ch == "\\" and i + 1 < n and text[i + 1] not in ("\r", "\n"):
                out.append(text[i : i + 2])
                i += 2
                continue
            if ch == "'":
                in_single = True
                out.append(ch)
                i += 1
            elif ch == '"':
                in_double = True
                out.append(ch)
                i += 1
            elif ch in ("\r", "\n"):
                while i < n and text[i] in ("\r", "\n", " ", "\t"):
                    i += 1
                if out and out[-1] not in (" ", "\t"):
                    out.append(" ")
            else:
                out.append(ch)
                i += 1
    if in_single or in_double:
        return re.sub(r"[ \t]*\r?\n+[ \t]*", " ", text)
    return "".join(out)


def sanitize_ffmpeg_template(raw: Any) -> str:
    """Strip Markdown code fences/backticks and normalize multi-line shell continuations in FFmpeg templates."""
    text = str(raw or "").strip()
    if not text:
        return ""
    # Strip outer triple-backtick code fences (single-line or multi-line, optional language tag)
    if text.startswith("```") and text.endswith("```") and len(text) >= 6:
        inner = text[3:-3]
        # Strip optional language tag on first line (e.g. ```bash\nffmpeg ... or ```sh ffmpeg ...)
        m_lang = re.match(r"^[a-zA-Z0-9_+-]+(?:\r?\n|\s+(?=ffmpeg\b|nice\b|ionice\b|taskset\b|env\b|nohup\b))", inner, flags=re.IGNORECASE)
        if m_lang:
            inner = inner[m_lang.end():]
        text = inner.strip()
    # Strip any remaining symmetric leading/trailing backticks (`ffmpeg ...`)
    while len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        text = text[1:-1].strip()
    # Collapse POSIX shell line continuations (`\` + optional trailing spaces + newline + indent)
    text = re.sub(r"[ \t]*(?<!\\)\\[ \t]*\r?\n[ \t]*", " ", text)
    # Normalize any remaining raw newlines outside quotes into spaces
    text = _collapse_unquoted_newlines(text)
    return text.strip()


_FFMPEG_WRAPPERS = frozenset({"env", "nice", "ionice", "chrt", "taskset", "nohup", "stdbuf"})
_FFMPEG_WRAPPER_FLAGS_WITH_VAL: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-a", "--argv0"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"}),
    "chrt": frozenset({"-T", "--sched-runtime", "-P", "--sched-period", "-D", "--sched-deadline", "-p", "--pid"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
}


def _find_ffmpeg_token_index(tokens: list[str]) -> int | None:
    """Locate the ffmpeg executable index even when prefixed by wrappers (nice, ionice, taskset, env, nohup, chrt, stdbuf)."""
    n = len(tokens)
    i = 0
    while i < n:
        tok = str(tokens[i])
        base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base in ("ffmpeg", "ffmpeg.exe"):
            return i
        if base not in _FFMPEG_WRAPPERS:
            if "=" in tok and not tok.startswith("-"):
                i += 1
                continue
            return None

        i += 1
        if base == "nohup":
            if i < n and str(tokens[i]) == "--":
                i += 1
            continue

        if base == "taskset":
            saw_mask_flag = False
            while i < n:
                t = str(tokens[i])
                if t == "--":
                    i += 1
                    break
                if t.startswith("--cpu-list="):
                    saw_mask_flag = True
                    i += 1
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            if not saw_mask_flag and i < n:
                nxt_base = str(tokens[i]).replace("\\", "/").rsplit("/", 1)[-1].lower()
                if nxt_base not in ("ffmpeg", "ffmpeg.exe") and nxt_base not in _FFMPEG_WRAPPERS:
                    i += 1
            continue

        val_flags = _FFMPEG_WRAPPER_FLAGS_WITH_VAL.get(base, frozenset())
        while i < n:
            t = str(tokens[i])
            if t == "--":
                i += 1
                break
            if t in val_flags:
                i += 2
                continue
            if t.startswith("-"):
                i += 1
                continue
            if base == "env" and "=" in t:
                i += 1
                continue
            break
        if base == "chrt" and i < n and re.fullmatch(r"-?\d+", str(tokens[i])):
            i += 1

    return None


def build_oom_hevc_command(cmd):
    """Translate a single SVT output while retaining stream maps and filters."""
    if isinstance(cmd, str) and _has_unquoted_shell_ops(cmd):
        return None
    argv = _cmd_tokens(cmd)
    codecs = [i for i, v in enumerate(argv[:-1]) if v in ("-c:v", "-codec:v", "-vcodec")]
    if len(codecs) != 1 or argv[codecs[0]+1] != "libsvtav1" or _find_ffmpeg_token_index(argv) is None:
        return None
    result = []
    skip = {"-svtav1-params", "-preset", "-crf", "-pix_fmt", "-profile:v", "-tier", "-level:v",
            "-qp", "-b:v", "-tile_columns", "-tile_rows", "-la_depth", "-sc_detection", "-hielevel"}
    i = 0
    while i < len(argv):
        if i == codecs[0]:
            result.extend(["-c:v", "libx265", "-preset", "fast", "-crf", "28", "-pix_fmt",
                           "yuv420p10le", "-x265-params", "pools=2:frame-threads=1:rc-lookahead=12"])
            i += 2
        elif argv[i] in skip:
            i += 2
        else:
            result.append(argv[i])
            i += 1
    return shlex.join(result) if isinstance(cmd, str) else result


def build_low_memory_command(cmd: Any) -> tuple[Any, bool, str]:
    """Rewrite an FFmpeg command to cap threads/lookahead/pools for OOM recovery."""
    if not cmd:
        return cmd, False, ""
    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, False, ""
    tokens = _cmd_tokens(cmd)
    if not tokens:
        return cmd, False, ""
    if _find_ffmpeg_token_index(tokens) is None:
        return cmd, False, ""

    rewritten: list[str] = []
    i = 0
    seen_threads = False
    seen_filter_threads = False
    has_x265_params = False
    target_vcodec = ""

    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if low in ("-c:v", "-codec:v", "-vcodec") and nxt is not None:
            target_vcodec = nxt.lower()
            rewritten.extend([tok, nxt])
            i += 2
            continue
        if low == "-threads" and nxt is not None:
            seen_threads = True
            try:
                cur_t = int(nxt)
                new_t = str(cur_t) if 1 <= cur_t <= 2 else "2"
            except ValueError:
                new_t = "2"
            rewritten.extend([tok, new_t])
            i += 2
            continue
        if low in ("-filter_threads", "-filter_complex_threads") and nxt is not None:
            seen_filter_threads = True
            rewritten.extend([tok, "1"])
            i += 2
            continue
        if low in ("-rc-lookahead", "-lookahead") and nxt is not None:
            try:
                cur_la = int(nxt)
                rewritten.extend([tok, str(min(cur_la, 8))])
            except ValueError:
                rewritten.extend([tok, "8"])
            i += 2
            continue
        if low == "-x265-params" and nxt is not None:
            has_x265_params = True
            cur_map = {
                p.split("=", 1)[0].strip().lower(): p.split("=", 1)[1].strip()
                for p in nxt.split(":")
                if "=" in p
            }
            if (
                cur_map.get("pools") == "1"
                and cur_map.get("frame-threads") == "1"
                and cur_map.get("rc-lookahead") == "10"
            ):
                new_params = nxt
            else:
                parts = [
                    p for p in nxt.split(":")
                    if p and not p.lower().startswith(("pools=", "frame-threads=", "rc-lookahead="))
                ]
                parts.extend(["pools=1", "frame-threads=1", "rc-lookahead=10"])
                new_params = ":".join(parts)
            rewritten.extend([tok, new_params])
            i += 2
            continue
        rewritten.append(tok)
        i += 1

    inject: list[str] = []
    if not seen_threads:
        inject.extend(["-threads", "2"])
    if not seen_filter_threads:
        inject.extend(["-filter_threads", "1", "-filter_complex_threads", "1"])
    if target_vcodec == "libsvtav1":
        positions = [j for j, arg in enumerate(rewritten[:-1]) if arg == "-svtav1-params"]
        if not positions:
            inject.extend(["-svtav1-params", "lp=1:lookahead=8"])
        for j in positions:
            parts = rewritten[j + 1].split(":")
            keep = []
            lookahead = 8
            for part in parts:
                k, _, v = part.partition("=")
                if k.lower() == "lookahead" and v.isdecimal():
                    lookahead = min(lookahead, int(v))
                elif part and k.lower() not in ("lp", "lookahead"):
                    keep.append(part)
            rewritten[j + 1] = ":".join([*keep, "lp=1", f"lookahead={lookahead}"])
    if "x265" in target_vcodec and not has_x265_params:
        inject.extend(["-x265-params", "pools=1:frame-threads=1:rc-lookahead=10"])

    if inject:
        out_pos = _find_ffmpeg_output_pos(rewritten)
        rewritten = rewritten[:out_pos] + inject + rewritten[out_pos:]

    if rewritten == tokens:
        return cmd, False, ""

    note = "threads=2, filter_threads=1"
    if target_vcodec == "libsvtav1":
        note += ", SVT-AV1 lp=1 lookahead<=8"
    if is_list:
        return rewritten, True, note
    return " ".join(shlex.quote(t) for t in rewritten), True, note


def _merge_colon_params(existing: str, defaults: list[tuple[str, str]]) -> tuple[str, list[str]]:
    """Merge `key=val` defaults into a colon-separated codec params string without overriding user keys."""
    parts = [p.strip() for p in str(existing or "").split(":") if p.strip()]
    present_keys = {p.split("=", 1)[0].strip().lower() for p in parts if "=" in p}
    added: list[str] = []
    for k, v in defaults:
        if k.lower() not in present_keys:
            parts.append(f"{k}={v}")
            added.append(f"{k}={v}")
    return ":".join(parts), added


def _cap_colon_param_ints(existing: str, caps: dict[str, int]) -> tuple[str, list[str]]:
    """Cap integer `key=val` entries in a colon-separated param string to `<= cap` (replacing `<= 0` too)."""
    parts = [p.strip() for p in str(existing or "").split(":") if p.strip()]
    changed: list[str] = []
    out_parts: list[str] = []
    for p in parts:
        if "=" in p:
            k, v = p.split("=", 1)
            k_low = k.strip().lower()
            if k_low in caps:
                try:
                    iv = int(v.strip())
                    cap_v = caps[k_low]
                    if iv <= 0 or iv > cap_v:
                        new_pair = f"{k.strip()}={cap_v}"
                        out_parts.append(new_pair)
                        changed.append(new_pair)
                        continue
                except ValueError:
                    pass
        out_parts.append(p)
    return ":".join(out_parts), changed


def apply_cgroup_tune(
    cmd: Any,
    *,
    src_width: int = 0,
    src_height: int = 0,
    cgroup_mem_bytes: int | None = None,
    cgroup_vcpus: float | None = None,
) -> tuple[Any, str | None]:
    """Proactively bound FFmpeg/x265/SVT-AV1 thread & pool counts to real container cgroup quotas.

    Preserves smaller explicit user `-threads` / codec param values (`1 <= val <= vcpus`),
    while capping missing, `0` (auto), or oversized values so container CPU quota is never exceeded.
    """
    if not cmd:
        return cmd, None
    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd)):
        return cmd, None

    tokens = _cmd_tokens(cmd)
    ff_idx = _find_ffmpeg_token_index(tokens)
    if not tokens or ff_idx is None:
        return cmd, None

    last_in_end = ff_idx + 1
    for idx in range(ff_idx + 1, len(tokens)):
        if str(tokens[idx]).lower() == "-i" and idx + 1 < len(tokens):
            last_in_end = idx + 2

    target_vcodec = ""
    thread_val_indices: list[int] = []
    filter_thread_val_indices: list[int] = []
    filter_complex_thread_val_indices: list[int] = []
    has_vf = False
    has_fc = False
    x265_idx: int | None = None
    svt_idx: int | None = None
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        if idx >= last_in_end and low in ("-c:v", "-codec:v", "-vcodec") and idx + 1 < len(tokens):
            target_vcodec = tokens[idx + 1].lower()
        elif low == "-threads" and idx + 1 < len(tokens):
            thread_val_indices.append(idx + 1)
        elif low == "-filter_threads" and idx + 1 < len(tokens):
            filter_thread_val_indices.append(idx + 1)
        elif low == "-filter_complex_threads" and idx + 1 < len(tokens):
            filter_complex_thread_val_indices.append(idx + 1)
        elif low in ("-vf", "-filter:v"):
            has_vf = True
        elif low in ("-filter_complex", "-lavfi"):
            has_fc = True
        elif low == "-x265-params" and idx + 1 < len(tokens):
            x265_idx = idx
        elif low == "-svtav1-params" and idx + 1 < len(tokens):
            svt_idx = idx

    if target_vcodec == "copy":
        return cmd, None

    if cgroup_vcpus is None or cgroup_mem_bytes is None:
        from bot.utils.telemetry import read_container_memory, read_container_vcpus

        if cgroup_vcpus is None:
            cgroup_vcpus = read_container_vcpus()
        if cgroup_mem_bytes is None:
            cgroup_mem_bytes = int(read_container_memory().get("limit_bytes") or 0)

    vcpus = max(1, int(math.floor(float(cgroup_vcpus or 1.0))))
    mem_b = max(0, int(cgroup_mem_bytes or 0))
    low_ram_or_4k = (0 < mem_b <= (4 * (1024**3))) or int(src_height or 0) >= 2160 or int(src_width or 0) >= 3840

    rewritten = list(tokens)
    notes: list[str] = []
    inject: list[str] = []

    if not thread_val_indices:
        inject.extend(["-threads", str(vcpus)])
        notes.append(f"threads={vcpus}")
    else:
        for t_idx in thread_val_indices:
            try:
                cur_threads = int(rewritten[t_idx])
                if cur_threads <= 0 or cur_threads > vcpus:
                    rewritten[t_idx] = str(vcpus)
                    if f"threads={vcpus}" not in notes:
                        notes.append(f"threads={vcpus}")
            except ValueError:
                pass

    flt_t = min(2, vcpus)
    if filter_thread_val_indices:
        for ft_idx in filter_thread_val_indices:
            try:
                cur_ft = int(rewritten[ft_idx])
                if cur_ft <= 0 or cur_ft > vcpus:
                    rewritten[ft_idx] = str(vcpus)
                    if f"filter_threads={vcpus}" not in notes:
                        notes.append(f"filter_threads={vcpus}")
            except ValueError:
                pass
    elif has_vf:
        inject.extend(["-filter_threads", str(flt_t)])
        notes.append(f"filter_threads={flt_t}")

    if filter_complex_thread_val_indices:
        for fct_idx in filter_complex_thread_val_indices:
            try:
                cur_fct = int(rewritten[fct_idx])
                if cur_fct <= 0 or cur_fct > vcpus:
                    rewritten[fct_idx] = str(vcpus)
                    if f"filter_complex_threads={vcpus}" not in notes:
                        notes.append(f"filter_complex_threads={vcpus}")
            except ValueError:
                pass
    elif has_fc:
        inject.extend(["-filter_complex_threads", str(flt_t)])
        notes.append(f"filter_complex_threads={flt_t}")

    if "x265" in target_vcodec:
        frame_threads = min(2, vcpus)
        if x265_idx is not None and x265_idx + 1 < len(rewritten):
            cur_x265 = rewritten[x265_idx + 1]
            capped_x265, capped_parts = _cap_colon_param_ints(cur_x265, {"pools": vcpus})
            if capped_parts:
                rewritten[x265_idx + 1] = capped_x265
                notes.append(f"x265:{':'.join(capped_parts)}")
            x265_defaults = [("pools", str(vcpus))]
            if low_ram_or_4k:
                x265_defaults.append(("frame-threads", str(frame_threads)))
            merged, added = _merge_colon_params(rewritten[x265_idx + 1], x265_defaults)
            if added:
                rewritten[x265_idx + 1] = merged
                notes.append(f"x265:{':'.join(added)}")
        else:
            if low_ram_or_4k:
                inject.extend(["-x265-params", f"pools={vcpus}:frame-threads={frame_threads}"])
                notes.append(f"x265:pools={vcpus}:frame-threads={frame_threads}")
            else:
                inject.extend(["-x265-params", f"pools={vcpus}"])
                notes.append(f"x265:pools={vcpus}")

    if "svtav1" in target_vcodec:
        svt_defaults = [("lp", str(vcpus))]
        if svt_idx is not None and svt_idx + 1 < len(rewritten):
            capped_svt, capped_parts = _cap_colon_param_ints(rewritten[svt_idx + 1], {"lp": vcpus})
            if capped_parts:
                rewritten[svt_idx + 1] = capped_svt
                notes.append(f"svtav1:{':'.join(capped_parts)}")
            merged, added = _merge_colon_params(rewritten[svt_idx + 1], svt_defaults)
            if added:
                rewritten[svt_idx + 1] = merged
                notes.append(f"svtav1:{':'.join(added)}")
        else:
            inject.extend(["-svtav1-params", f"lp={vcpus}"])
            notes.append(f"svtav1:lp={vcpus}")

    if not notes:
        return (sanitize_ffmpeg_template(cmd) if not is_list else cmd), None

    if inject:
        out_pos = _find_ffmpeg_output_pos(rewritten)
        rewritten = rewritten[:out_pos] + inject + rewritten[out_pos:]

    note_str = ", ".join(notes)
    if is_list:
        return rewritten, note_str
    return " ".join(shlex.quote(t) for t in rewritten), note_str


# Registry for active Encoder instances by enc_id / log_enc_id
_ACTIVE_ENCODERS: dict[str, "Encoder"] = {}


def register_encoder(key: str, encoder: "Encoder"):
    if key:
        _ACTIVE_ENCODERS[str(key)] = encoder


def unregister_encoder(key: str):
    if key:
        _ACTIVE_ENCODERS.pop(str(key), None)


def get_active_encoder(key: str) -> Optional["Encoder"]:
    if not key:
        return None
    return _ACTIVE_ENCODERS.get(str(key))


def get_all_active_encoders() -> list["Encoder"]:
    """Return unique currently active Encoder instances."""
    seen = set()
    res = []
    for enc in list(_ACTIVE_ENCODERS.values()):
        if id(enc) not in seen:
            seen.add(id(enc))
            res.append(enc)
    return res


def _buttons_signature(buttons: Any) -> tuple[tuple[tuple[str, str], ...], ...] | None:
    """Build an immutable comparison signature for an inline button matrix (supports Layer <=228 & 229+)."""
    if not buttons:
        return None
    rows = getattr(buttons, "inline_keyboard", buttons)
    if not isinstance(rows, (list, tuple)):
        return None
    sig_rows = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            continue
        sig_btns = []
        for btn in row:
            inner = getattr(btn, "button", None) or btn
            text_val = getattr(btn, "text", None)
            if text_val is None:
                text_val = getattr(inner, "text", None)
            text = "" if text_val is None else str(text_val)
            btn_type = getattr(inner, "type", None) or getattr(btn, "type", None)
            raw = None
            for src in (btn, inner, btn_type):
                if src is None:
                    continue
                for attr in ("callback_data", "data", "url", "copy_text"):
                    val = getattr(src, attr, None)
                    if val is not None and val != b"" and val != "":
                        raw = val
                        break
                if raw is not None:
                    break
            if isinstance(raw, (bytes, bytearray, memoryview)):
                raw_s = bytes(raw).decode("utf-8", errors="replace")
            else:
                raw_s = str(raw or "")
            sig_btns.append((text, raw_s))
        sig_rows.append(tuple(sig_btns))
    return tuple(sig_rows)


async def kill_all_active_encoders(grace_timeout: float = 10.0):
    """Forcefully terminate all currently registered active FFmpeg encoders and child groups."""
    active = list(set(_ACTIVE_ENCODERS.values()))
    if not active:
        return 0
    if getattr(_bot, "shutting_down", False):
        for enc in active:
            try:
                enc._shutdown_aborted = True
            except Exception:
                pass
    try:
        await asyncio.gather(*(enc._force_kill(grace_timeout=grace_timeout) for enc in active), return_exceptions=True)
    finally:
        _ACTIVE_ENCODERS.clear()
    return len(active)


def _sanitize_cmd(cmd) -> str:
    """Safely redact sensitive tokens, passwords, and keys from commands for logging."""
    if not cmd:
        return ""
    if isinstance(cmd, (list, tuple)):
        cmd_str = " ".join(shlex.quote(str(a)) for a in cmd)
    else:
        cmd_str = str(cmd)
    # Redact Telegram bot tokens (e.g. 123456789:ABCdefGhI...)
    s = re.sub(r"\b\d{8,12}:[A-Za-z0-9_-]{35}\b", "[BOT_TOKEN_REDACTED]", cmd_str)
    # Redact URLs with credentials (http://user:pass@host)
    s = re.sub(r"(https?://[^:\s]+):([^@\s]+)@", r"\1:[PASSWORD_REDACTED]@", s)
    # Redact generic api_key / token / password / secret assignments
    s = re.sub(r"(?i)(api[_-]?key|token|secret|password)=([^\s]+)", r"\1=[REDACTED]", s)
    return s


def prepare_ffmpeg_args(argv) -> list[str]:
    """Ensure -progress pipe:1 and -nostats are present in an FFmpeg argv sequence without shell execution."""
    args = [str(a) for a in argv]
    if args and (args[0].startswith("`") or args[-1].endswith("`")):
        rejoined = sanitize_ffmpeg_template(" ".join(shlex.quote(a) if " " in a else a for a in args))
        try:
            args = shlex.split(rejoined, posix=True)
        except ValueError:
            args[0] = args[0].lstrip("`")
            args[-1] = args[-1].rstrip("`")
    ffmpeg_idx = _find_ffmpeg_token_index(args)
    if ffmpeg_idx is None:
        return args

    rest = args[ffmpeg_idx + 1:]
    insert_tokens = []
    if "-progress" not in rest:
        insert_tokens.extend(["-progress", "pipe:1"])
    if "-nostats" not in rest:
        insert_tokens.append("-nostats")
    if insert_tokens:
        return [*args[: ffmpeg_idx + 1], *insert_tokens, *rest]
    return args


_FFMPEG_CMD_PATTERN = re.compile(
    r'(?P<pre>.*?)(?P<bin>(?:'
    r'(?:"[^"]*[\/\\]ffmpeg(?:\.exe)?")|'
    r"(?:'[^']*[\/\\]ffmpeg(?:\.exe)?')|"
    r'(?:"ffmpeg(?:\.exe)?")|'
    r"(?:'ffmpeg(?:\.exe)?')|"
    r'(?:[^\s\'"]*[\/\\]ffmpeg(?:\.exe)?)|'
    r'(?:ffmpeg(?:\.exe)?)))'
    r'(?P<post>\s+.*|$)',
    re.IGNORECASE | re.DOTALL,
)


def prepare_ffmpeg_command(cmd: str) -> str:
    """Ensure -progress pipe:1 and -nostats are present in FFmpeg commands.

    Handles quotes around executable, absolute/relative paths, wrappers
    like nice/ionice/taskset/nohup/env, and environment variables.
    """
    cmd_stripped = sanitize_ffmpeg_template(cmd)
    m = _FFMPEG_CMD_PATTERN.match(cmd_stripped)
    if not m:
        return cmd_stripped

    pre = m.group("pre")
    ffmpeg_bin = m.group("bin")
    post = m.group("post")

    # If there's a prefix, ensure it's a valid command boundary (e.g. wrapper or pipe or whitespace)
    # Don't match if it's an unrelated binary ending in ffmpeg (e.g. not_my_ffmpeg)
    if pre and not (pre.endswith(" ") or pre.endswith("\t") or pre.endswith("|") or pre.endswith(";")):
        return cmd_stripped

    opts_to_add = []
    # Check if -progress is already passed as a separate argument
    if not re.search(r'(?:^|\s)-progress(?:\s+|$)', post):
        opts_to_add.append("-progress pipe:1")
    if not re.search(r'(?:^|\s)-nostats(?:\s+|$)', post):
        opts_to_add.append("-nostats")

    if opts_to_add:
        inserted = " ".join(opts_to_add)
        return f"{pre}{ffmpeg_bin} {inserted}{post}".strip()
    return cmd_stripped


class FFmpegProgressState:
    """Encapsulates parsed machine-readable progress emitted by FFmpeg."""

    def __init__(self):
        self.frame: int | None = None
        self.fps: float | None = None
        self.total_size: int | None = None
        self.out_time_us: int | None = None
        self.out_time_ms: int | None = None
        self.out_time: str | None = None
        self.speed_str: str | None = None
        self.speed_factor: float | None = None
        self.bitrate: str | None = None
        self.progress: str | None = None
        self.raw_fields: dict[str, str] = {}
        self.last_update_time: float = 0.0
        self.source: str = "none"
        self._last_stdout_time: float = 0.0
        self._last_stderr_time: float = 0.0

    def update(self, key: str, val: str, source: str = "stdout"):
        key = key.strip()
        val = val.strip()
        if not key:
            return

        now = time.time()
        # If stdout is actively streaming data within the last 3.0 seconds,
        # don't let lower-precision stderr updates overwrite stdout data.
        if source == "stderr" and (now - self._last_stdout_time < 3.0):
            return

        if source == "stdout":
            self._last_stdout_time = now
            self.source = "stdout"
        elif source == "stderr":
            self._last_stderr_time = now
            self.source = "stderr"

        self.raw_fields[key] = val
        self.last_update_time = now

        if key == "frame":
            if val.isdigit():
                self.frame = int(val)
        elif key == "fps":
            try:
                self.fps = float(val) if val != "N/A" else None
            except ValueError:
                self.fps = None
        elif key == "total_size":
            if val.isdigit():
                self.total_size = int(val)
        elif key == "out_time_us":
            try:
                self.out_time_us = int(val)
            except ValueError:
                pass
        elif key == "out_time_ms":
            try:
                self.out_time_ms = int(val)
            except ValueError:
                pass
        elif key == "out_time":
            self.out_time = val
        elif key == "speed":
            self.speed_str = val if val != "N/A" else "N/A"
            clean_spd = val.rstrip("xX").strip()
            try:
                factor = float(clean_spd)
                self.speed_factor = factor if factor > 0 else None
            except ValueError:
                self.speed_factor = None
        elif key == "bitrate":
            self.bitrate = val if val != "N/A" else "N/A"
        elif key == "progress":
            self.progress = val

    def get_processed_seconds(self) -> float:
        """Return processed media time in seconds."""
        if self.out_time_us is not None:
            return max(0.0, self.out_time_us / 1_000_000.0)
        if self.out_time and self.out_time != "N/A":
            try:
                parts = self.out_time.split(":")
                if len(parts) == 3:
                    h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
                    return max(0.0, h * 3600.0 + m * 60.0 + s)
            except (ValueError, IndexError):
                pass
        return 0.0


class FFmpegProgressParser:
    """Streaming parser for FFmpeg -progress pipe:1 key=value stream."""

    def __init__(self):
        self._buffer = ""

    def feed_chunk(self, chunk: bytes, state: FFmpegProgressState) -> list[tuple[str, str]]:
        if not chunk:
            return []
        text = chunk.decode("utf-8", errors="replace")
        self._buffer += text
        parsed = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            state.update(k, v, source="stdout")
            parsed.append((k, v))
        return parsed

    def flush(self, state: FFmpegProgressState) -> list[tuple[str, str]]:
        line = self._buffer.strip()
        self._buffer = ""
        parsed = []
        if line and "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            state.update(k, v, source="stdout")
            parsed.append((k, v))
        return parsed


class StderrProgressParser:
    """Streaming parser for standard FFmpeg stderr progress lines.

    Acts as a real-time fallback when stdout is redirected, silenced,
    or starved (e.g. wrapper scripts, subshells, custom commands).
    """

    def __init__(self):
        self._buffer = ""

    def feed_chunk(self, chunk: bytes, state: FFmpegProgressState) -> bool:
        if not chunk:
            return False
        text = chunk.decode("utf-8", errors="replace")
        self._buffer += text
        lines = re.split(r"[\r\n]+", self._buffer)
        self._buffer = lines[-1]

        updated = False
        for line in lines[:-1]:
            if "frame=" in line and "time=" in line:
                m_frame = re.search(r"frame=\s*(\d+)", line)
                m_fps = re.search(r"fps=\s*([\d\.]+)", line)
                m_time = re.search(r"time=\s*([\d\:\.]+)", line)
                m_speed = re.search(r"speed=\s*([^\s]+)", line)
                m_bitrate = re.search(r"bitrate=\s*([^\s]+)", line)

                if m_frame:
                    state.update("frame", m_frame.group(1), source="stderr")
                if m_fps:
                    state.update("fps", m_fps.group(1), source="stderr")
                if m_time:
                    t_str = m_time.group(1)
                    state.update("out_time", t_str, source="stderr")
                    parts = t_str.split(":")
                    if len(parts) == 3:
                        try:
                            h, m, s = float(parts[0]), float(parts[1]), float(parts[2])
                            us = int((h * 3600.0 + m * 60.0 + s) * 1_000_000)
                            state.update("out_time_us", str(us), source="stderr")
                        except ValueError:
                            pass
                if m_speed:
                    state.update("speed", m_speed.group(1), source="stderr")
                if m_bitrate:
                    state.update("bitrate", m_bitrate.group(1), source="stderr")
                state.update("progress", "continue", source="stderr")
                updated = True
        return updated


def _resolve_ffmpeg_nice(nice_level: int | None = None) -> int:
    """Resolve effective POSIX nice increment (0..19); returns 0 on Windows or when disabled."""
    if os.name == "nt":
        return 0
    raw = (
        nice_level
        if nice_level is not None
        else getattr(_bot, "ffmpeg_nice", getattr(conf, "FFMPEG_NICE", 15))
    )
    try:
        val = int(raw or 0)
    except (ValueError, TypeError):
        return 0
    return max(0, min(19, val))


def apply_ffmpeg_nice_args(
    args: list[str],
    nice_level: int | None = None,
) -> list[str]:
    """Prefix argv with `nice -n <val>` on POSIX so FFmpeg yields CPU politely.

    No-op on Windows (`os.name == 'nt'`), when `nice_level <= 0`, when `nice` is
    unavailable on PATH, or when argv already starts with `nice`.
    """
    out = [str(a) for a in args]
    if not out:
        return out
    level = _resolve_ffmpeg_nice(nice_level)
    if level <= 0:
        return out
    if os.path.basename(out[0]).lower() == "nice":
        return out
    if not shutil.which("nice"):
        return out
    return ["nice", "-n", str(level), *out]


def apply_ffmpeg_nice_command(
    cmd: str,
    nice_level: int | None = None,
) -> str:
    """Prefix shell-string FFmpeg command with `nice -n <val>` on POSIX when enabled."""
    raw = str(cmd or "").strip()
    if not raw:
        return raw
    level = _resolve_ffmpeg_nice(nice_level)
    if level <= 0:
        return raw
    if re.match(r"^(?:/usr/bin/|/bin/)?nice\b", raw):
        return raw
    if not shutil.which("nice"):
        return raw
    return f"nice -n {level} {raw}"


def apply_ffmpeg_ionice_args(args: list[str]) -> list[str]:
    """Prefix argv with `ionice -c 2 -n 7` on Linux/POSIX so FFmpeg yields disk I/O politely.

    No-op on Windows/macOS, when `ionice` is unavailable on PATH, or when `ionice`
    already appears in the leading wrapper chain.
    """
    out = [str(a) for a in args]
    if not out or os.name == "nt" or sys.platform == "darwin":
        return out
    ff_idx = _find_ffmpeg_token_index(out)
    prefix_end = ff_idx if ff_idx is not None else len(out)
    for tok in out[:prefix_end]:
        if os.path.basename(tok.replace("\\", "/")).lower() == "ionice":
            return out
    if not shutil.which("ionice"):
        return out
    return ["ionice", "-c", "2", "-n", "7", *out]


def apply_ffmpeg_ionice_command(cmd: str) -> str:
    """Prefix shell-string FFmpeg command with `ionice -c 2 -n 7` on Linux/POSIX when available."""
    raw = str(cmd or "").strip()
    if not raw or os.name == "nt" or sys.platform == "darwin":
        return raw
    try:
        toks = shlex.split(raw, posix=True)
    except ValueError:
        toks = raw.split()
    ff_idx = _find_ffmpeg_token_index(toks)
    prefix_end = ff_idx if ff_idx is not None else len(toks)
    for tok in toks[:prefix_end]:
        if os.path.basename(tok.replace("\\", "/")).lower() == "ionice":
            return raw
    if re.match(r"^(?:/usr/bin/|/bin/)?ionice\b", raw):
        return raw
    if not shutil.which("ionice"):
        return raw
    return f"ionice -c 2 -n 7 {raw}"


class Encoder:
    def __init__(
        self,
        _id,
        sender=None,
        event=None,
        log=None,
        sjob=False,
        duration=None,
        operation="Encoding",
        client=None,
    ):
        self.client = client or extract_client(event, fallback=getattr(sender, "client", None))
        self.enc_id = str(_id)
        self.event = event
        self.log_msg = log
        self.process = None
        self.req_clean = False
        self.sender = sender
        self.sjob = sjob
        log_cid = extract_chat_id(log)
        log_mid = extract_message_id(log)
        self.log_enc_id = f"{log_cid}:{log_mid}" if (self.log_msg and log_cid and log_mid) else None
        self._total_duration = float(duration) if duration else 0.0
        self.operation = operation
        self._stderr_head = []    # Preserved opening banner/header bytes
        self._stderr_head_bytes = 0
        self._stderr_chunks = []  # Rolling stderr tail
        self._stderr_total = 0    # Total bytes received
        self._start_time = None
        self._first_output_time = None  # When FFmpeg first produced output
        self._last_output_time = None
        self._watchdog_task = None
        self._stdout_task = None
        self._stderr_task = None
        self._updater_task = None
        self._callback_called = False
        self._progress_parser = FFmpegProgressParser()
        self._stderr_parser = StderrProgressParser()
        self._progress_state = FFmpegProgressState()
        self._stdout_chunks_count = 0
        self._stderr_chunks_count = 0
        self._stderr_progress_count = 0
        self._emoji = enmoji()
        self._out_name = ""
        self._dl_name = ""
        self._a_msg = ""
        self.compact_id = register_job_token(self.enc_id)
        self._c_button = []
        self._event_buttons = []
        self._log_buttons = []
        self._last_event_text = None
        self._last_log_text = None
        self._last_event_buttons_sig = None
        self._last_log_buttons_sig = None
        self._last_event_edit_time = 0.0
        self._last_log_edit_time = 0.0
        self._progress_interval = None
        self.user_id = getattr(sender, "id", None)
        self._is_paused: bool = False
        self._paused_by_window: bool = False
        self._paused_by_disk: bool = False
        self._window_override: bool = False
        self._window_resume_confirm_until: float = 0.0
        self._paused_total_s: float = 0.0
        self._pause_started_at: float | None = None
        self._last_signal_process_missing: bool = False
        self._monotonic_start: float | None = None
        self._input_file: str | None = None
        self._output_file: str | None = None
        self._input_bytes: int = 0
        self._attempt_nonce: str = uuid.uuid4().hex[:4]
        self._killed_by_watchdog: bool = False
        self._shutdown_aborted: bool = False
        self._low_disk_paused: bool = False
        self._last_disk_check_mono: float = time.monotonic()
        self._last_disk_alert_mono: float = 0.0
        self._stall_action: str | None = None
        self._stall_snooze_until: float = 0.0
        self._stall_alert_sent: bool = False
        self._stall_alert_msg: Any = None
        self._stall_detected_since: float | None = None
        self._last_stall_sample: tuple[float, int, float] | None = None
        self._stall_warmup_s: float = 60.0
        self._init_buttons()

    def _init_buttons(self, token: str | None = None):
        w = token if token is not None else self.compact_id
        c_button = [ui_button("❌ Cancel", data=f"skip{w}", style="danger")]
        if self.sjob and ejob.jobs() > 1:
            c_button.append(ui_button("❌ All Jobs", data=f"jskip{w}", style="danger"))
        pause_btn = (
            ui_button("▶️ Resume", data=f"eresume{w}", style="success")
            if self._is_paused
            else ui_button("⏸ Pause", data=f"epause{w}", style="primary")
        )
        self._c_button = c_button
        self._event_buttons = [
            [
                ui_button("ℹ️ Info", data=f"pres{w}"),
                ui_button("📊 Progress", data="stats0"),
                ui_button("🖥 Server", data="stats1"),
            ],
            [pause_btn, *c_button],
        ]
        self._log_buttons = [
            [
                ui_button("ℹ️ Info", data=f"pres{w}"),
                ui_button("📊 Progress", data="stats2"),
            ],
            [pause_btn, ui_button("❌ Cancel", data=f"skip{w}", style="danger")],
        ]

    def __str__(self):
        return "#WIP"

    @property
    def is_cancelled(self) -> bool:
        if getattr(self, "_shutdown_aborted", False):
            return True
        if self.enc_id and enc_canceller().get(self.enc_id):
            return True
        if self.log_enc_id and enc_canceller().get(self.log_enc_id):
            return True
        return False

    async def start(self, cmd):
        # Execute argument lists directly via execve (immune to shell injection);
        # preserve string command path for legacy callers / shell pipelines.
        if isinstance(cmd, (list, tuple)):
            actual_args = prepare_ffmpeg_args(cmd)
            progress_injected = "-progress" in actual_args
            exec_args = apply_ffmpeg_ionice_args(apply_ffmpeg_nice_args(actual_args))
            LOGS.debug(f"[Encoder] START raw_cmd: enc_id={self.enc_id} raw_cmd={_sanitize_cmd(cmd)}")
            LOGS.info(f"[Encoder] START: enc_id={self.enc_id} actual_cmd={_sanitize_cmd(exec_args)} progress_injected={progress_injected}")
            process = await asyncio.create_subprocess_exec(
                *[str(a) for a in exec_args],
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        else:
            actual_cmd = prepare_ffmpeg_command(cmd)
            progress_injected = "-progress" in actual_cmd
            exec_cmd = apply_ffmpeg_ionice_command(apply_ffmpeg_nice_command(actual_cmd))
            LOGS.debug(f"[Encoder] START raw_cmd: enc_id={self.enc_id} raw_cmd={_sanitize_cmd(cmd)}")
            LOGS.info(f"[Encoder] START: enc_id={self.enc_id} actual_cmd={_sanitize_cmd(exec_cmd)} progress_injected={progress_injected}")

            process = await asyncio.create_subprocess_shell(
                exec_cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        self.process = process
        self.process._encoder = self
        self._start_time = time.time()
        self._monotonic_start = time.monotonic()
        self._paused_total_s = 0.0
        self._pause_started_at = None
        self._is_paused = False
        self._last_output_time = self._start_time
        register_encoder(self.enc_id, self)
        if self.log_enc_id:
            register_encoder(self.log_enc_id, self)

        LOGS.info(f"[Encoder] PROCESS LAUNCHED: pid={process.pid} enc_id={self.enc_id}")

        # Start stream reader tasks concurrently to avoid pipe deadlocks
        self._stdout_task = asyncio.create_task(self._read_stdout_stream())
        self._stderr_task = asyncio.create_task(self._read_stderr_stream())
        self._watchdog_task = asyncio.create_task(self._watchdog())
        return process

    async def _read_stdout_stream(self):
        proc = self.process
        if not proc or not proc.stdout:
            LOGS.warning(f"[Encoder] STDOUT reader aborted: proc={proc} has no stdout stream")
            return
        LOGS.debug(f"[Encoder] STDOUT reader started: pid={proc.pid} enc_id={self.enc_id}")
        try:
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                self._stdout_chunks_count += 1
                self._last_output_time = time.time()
                if self._first_output_time is None:
                    self._first_output_time = self._last_output_time
                if self._stdout_chunks_count <= 5 or (self._stdout_chunks_count % 30 == 0):
                    snippet = chunk[:80].decode("utf-8", errors="replace").replace("\n", "\\n").replace("\r", "\\r")
                    LOGS.debug(f"[Encoder] [PROGRESS STDOUT CHUNK] pid={proc.pid} chunk={self._stdout_chunks_count} len={len(chunk)} snippet={snippet}")
                self._progress_parser.feed_chunk(chunk, self._progress_state)
            self._progress_parser.flush(self._progress_state)
            LOGS.debug(f"[Encoder] STDOUT reader reached EOF: pid={proc.pid} total_chunks={self._stdout_chunks_count}")
        except asyncio.CancelledError:
            LOGS.debug(f"[Encoder] STDOUT reader cancelled: pid={proc.pid}")
        except Exception as e:
            LOGS.error(f"[Encoder] STDOUT reader error: {e}", exc_info=True)

    async def _read_stderr_stream(self):
        """Read stderr with bounded memory and parse live progress fallback."""
        proc = self.process
        if not proc or not proc.stderr:
            LOGS.warning(f"[Encoder] STDERR reader aborted: proc={proc} has no stderr stream")
            return
        LOGS.debug(f"[Encoder] STDERR reader started: pid={proc.pid} enc_id={self.enc_id}")
        head_budget = 8192
        tail_budget = 48640
        try:
            while True:
                chunk = await proc.stderr.read(8192)
                if not chunk:
                    break
                self._stderr_chunks_count += 1
                self._last_output_time = time.time()
                if self._first_output_time is None:
                    self._first_output_time = self._last_output_time
                self._stderr_total += len(chunk)

                # Preserve initial header/banner bytes, then maintain rolling tail
                if self._stderr_head_bytes < head_budget:
                    take = head_budget - self._stderr_head_bytes
                    head_part = chunk[:take]
                    if head_part:
                        self._stderr_head.append(head_part)
                        self._stderr_head_bytes += len(head_part)
                    tail_part = chunk[take:]
                    if tail_part:
                        self._stderr_chunks.append(tail_part)
                else:
                    self._stderr_chunks.append(chunk)

                # Parse live progress from stderr as fallback/supplement
                updated = self._stderr_parser.feed_chunk(chunk, self._progress_state)
                if updated:
                    self._stderr_progress_count += 1
                    if self._stderr_progress_count <= 5 or (self._stderr_progress_count % 30 == 0):
                        snippet = chunk[:80].decode("utf-8", errors="replace").replace("\n", "\\n").replace("\r", "\\r")
                        LOGS.debug(f"[Encoder] [PROGRESS STDERR CHUNK] pid={proc.pid} prog_tick={self._stderr_progress_count} len={len(chunk)} snippet={snippet}")

                # Keep rolling tail bounded to tail_budget
                tail_size = sum(len(c) for c in self._stderr_chunks)
                while tail_size > tail_budget and len(self._stderr_chunks) > 1:
                    removed = self._stderr_chunks.pop(0)
                    tail_size -= len(removed)

            LOGS.debug(f"[Encoder] STDERR reader reached EOF: pid={proc.pid} total_chunks={self._stderr_chunks_count} total_bytes={self._stderr_total} progress_ticks={self._stderr_progress_count}")
        except asyncio.CancelledError:
            LOGS.debug(f"[Encoder] STDERR reader cancelled: pid={proc.pid}")
        except Exception as e:
            LOGS.error(f"[Encoder] STDERR reader error: {e}", exc_info=True)

    def _build_stderr_bytes(self) -> bytes:
        head_raw = b"".join(self._stderr_head)
        tail_raw = b"".join(self._stderr_chunks)
        if not head_raw:
            return tail_raw
        if not tail_raw:
            return head_raw
        retained = len(head_raw) + len(tail_raw)
        if self._stderr_total > retained:
            return head_raw + b"\n... [stderr truncated] ...\n" + tail_raw
        return head_raw + tail_raw

    def get_stderr_text(self):
        """Return captured stderr as text."""
        return self._build_stderr_bytes().decode('utf-8', errors='replace')

    def _get_paused_seconds(self) -> float:
        total = self._paused_total_s
        if self._is_paused and self._pause_started_at is not None:
            total += max(0.0, time.monotonic() - self._pause_started_at)
        return total

    def _get_active_elapsed_seconds(self) -> float:
        if self._monotonic_start is not None:
            wall = max(0.0, time.monotonic() - self._monotonic_start)
        elif self._start_time:
            wall = max(0.0, time.time() - self._start_time)
        else:
            return 0.0
        return max(0.0, wall - self._get_paused_seconds())

    def _signal_process_tree(self, suspend: bool) -> bool:
        """Suspend or resume FFmpeg process tree via psutil, with POSIX process-group fallback."""
        self._last_signal_process_missing = False
        proc = self.process
        if not proc:
            self._last_signal_process_missing = True
            return False
        pid = getattr(proc, "pid", None)
        if not pid:
            self._last_signal_process_missing = True
            return False
        touched = False
        missing_root = False
        try:
            root = psutil.Process(pid)
            children = []
            try:
                children = root.children(recursive=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                children = []
            targets = [root, *children] if suspend else [*reversed(children), root]
            all_missing = True
            for p in targets:
                try:
                    if suspend:
                        p.suspend()
                    else:
                        p.resume()
                    touched = True
                    all_missing = False
                except psutil.NoSuchProcess:
                    continue
                except (psutil.AccessDenied, OSError):
                    all_missing = False
                    continue
            if not touched and all_missing:
                missing_root = True
        except psutil.NoSuchProcess:
            missing_root = True
        except (psutil.AccessDenied, OSError):
            missing_root = False

        if not touched and os.name != "nt" and hasattr(os, "getpgid") and hasattr(os, "killpg"):
            sig_attr = "SIGSTOP" if suspend else "SIGCONT"
            sig_val = getattr(signal, sig_attr, None)
            if sig_val is not None:
                try:
                    os.killpg(os.getpgid(pid), sig_val)
                    touched = True
                    missing_root = False
                except ProcessLookupError:
                    pass
                except (PermissionError, OSError):
                    pass
        self._last_signal_process_missing = bool(not touched and missing_root)
        return touched

    def pause(self) -> bool:
        """Pause the active FFmpeg subprocess tree without terminating it."""
        if not self.process or self.process.returncode is not None:
            return False
        if self._is_paused:
            return True
        if not self._signal_process_tree(suspend=True):
            return False
        self._is_paused = True
        self._paused_by_window = False
        self._paused_by_disk = False
        self._window_override = False
        self._window_resume_confirm_until = 0.0
        self._pause_started_at = time.monotonic()
        self._init_buttons(self.compact_id)
        LOGS.info(f"[Encoder] PAUSED process pid={getattr(self.process, 'pid', None)} enc_id={self.enc_id}")
        return True

    def resume(self) -> bool:
        """Resume a previously paused FFmpeg subprocess tree and accumulate paused time."""
        if not self._is_paused and self._pause_started_at is None:
            return False
        self._last_signal_process_missing = False
        resumed = self._signal_process_tree(suspend=False)
        proc_exited = self.process is None or getattr(self.process, "returncode", None) is not None
        if not resumed and not (proc_exited or self._last_signal_process_missing):
            LOGS.warning(
                f"[Encoder] FAILED to resume live process pid={getattr(self.process, 'pid', None)} enc_id={self.enc_id}"
            )
            return False
        if self._pause_started_at is not None:
            self._paused_total_s += max(0.0, time.monotonic() - self._pause_started_at)
        self._pause_started_at = None
        self._is_paused = False
        self._paused_by_window = False
        self._paused_by_disk = False
        self._low_disk_paused = False
        self._window_resume_confirm_until = 0.0
        self._init_buttons(self.compact_id)
        LOGS.info(f"[Encoder] RESUMED process pid={getattr(self.process, 'pid', None)} enc_id={self.enc_id} resumed={resumed}")
        return True

    async def refresh_progress_card(self) -> None:
        """Immediately refresh inline card text and Pause/Resume buttons."""
        event_text, log_text = self._format_progress_messages()
        if self.event and event_text:
            try:
                res = await tg_gate.safe_edit_message(
                    self.event,
                    event_text,
                    buttons=self._event_buttons,
                    max_wait=8.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_HIGH,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    self._last_event_text = event_text
                    self._last_event_buttons_sig = _buttons_signature(self._event_buttons)
                    self._last_event_edit_time = time.time()
            except Exception as exc:
                LOGS.warning(f"[Encoder] refresh_progress_card event edit failed: {exc}")
        if self.log_msg and log_text:
            try:
                res = await tg_gate.safe_edit_message(
                    self.log_msg,
                    log_text,
                    buttons=self._log_buttons,
                    max_wait=8.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_HIGH,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    self._last_log_text = log_text
                    self._last_log_buttons_sig = _buttons_signature(self._log_buttons)
                    self._last_log_edit_time = time.time()
            except Exception as exc:
                LOGS.warning(f"[Encoder] refresh_progress_card log edit failed: {exc}")

    def _get_output_file_bytes(self) -> int:
        if not self._output_file:
            return 0
        try:
            return int(os.path.getsize(self._output_file))
        except OSError:
            return 0

    def _sample_process_tree_cpu_seconds(self) -> float:
        pid = getattr(self.process, "pid", None) if self.process else None
        if not pid:
            return 0.0
        total = 0.0
        try:
            root = psutil.Process(int(pid))
            procs = [root]
            try:
                procs.extend(root.children(recursive=True))
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                pass
            for proc in procs:
                try:
                    ct = proc.cpu_times()
                    total += float(getattr(ct, "user", 0.0) or 0.0) + float(getattr(ct, "system", 0.0) or 0.0)
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    continue
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, ValueError, TypeError):
            return 0.0
        return total

    def _check_stall(
        self,
        now_mono: float | None = None,
        *,
        stall_timeout_s: float | None = None,
        cpu_seconds: float | None = None,
    ) -> bool:
        """Return True once if active FFmpeg makes zero output/CPU progress for stall_timeout_s."""
        timeout = float(
            stall_timeout_s
            if stall_timeout_s is not None
            else getattr(_bot, "stall_timeout_sec", getattr(conf, "STALL_TIMEOUT_SEC", 300))
        )
        if timeout <= 0 or self.is_cancelled or not self.process or getattr(self.process, "returncode", None) is not None:
            return False
        if self._is_paused:
            self._stall_detected_since = None
            self._last_stall_sample = None
            return False

        now = time.monotonic() if now_mono is None else float(now_mono)
        if now < self._stall_snooze_until or self._get_active_elapsed_seconds() < self._stall_warmup_s:
            self._stall_detected_since = None
            return False

        out_bytes = max(self._get_output_file_bytes(), int(self._progress_state.total_size or 0))
        cpu_val = (
            float(cpu_seconds)
            if cpu_seconds is not None
            else self._sample_process_tree_cpu_seconds()
        )
        sample = (
            round(float(self._progress_state.get_processed_seconds()), 3),
            out_bytes,
            round(cpu_val, 2),
        )
        prev = self._last_stall_sample
        if prev is None or sample[0] > prev[0] or sample[1] > prev[1] or (sample[2] - prev[2]) >= 0.25:
            self._last_stall_sample = sample
            self._stall_detected_since = None
            self._stall_alert_sent = False
            return False

        if self._stall_detected_since is None:
            self._stall_detected_since = now
            return False

        if (now - self._stall_detected_since) >= timeout and not self._stall_alert_sent:
            self._stall_alert_sent = True
            return True
        return False

    def snooze_stall_watchdog(self, seconds: float = 600.0) -> None:
        self._stall_snooze_until = time.monotonic() + max(60.0, float(seconds))
        self._stall_detected_since = None
        self._stall_alert_sent = False
        self._last_stall_sample = None

    async def handle_stall_action(self, action: str, canceller: Any = None) -> str:
        act = str(action or "").strip().lower()
        if act == "wait":
            self.snooze_stall_watchdog(600.0)
            return "⏳ <b>Stall Watchdog Snoozed</b> for <code>10m</code>."
        if act == "retry":
            self._stall_action = "retry"
            await self._force_kill()
            return "🔁 <b>Killing stalled FFmpeg and retrying job…</b>"
        if act == "skip":
            self._stall_action = "skip"
            cancel_actor = canceller or self.user_id or "watchdog"
            if self.enc_id:
                enc_canceller()[self.enc_id] = cancel_actor
            if self.log_enc_id:
                enc_canceller()[self.log_enc_id] = cancel_actor
            await self._force_kill()
            return "⏭ <b>Skipped stalled job.</b>"
        return "❓ Unknown watchdog action."

    async def _notify_stall(self) -> None:
        from bot.utils.msg_utils import bc_msg, reply_message

        label = safe_display_name(self._out_name or self._dl_name or self.enc_id)
        proc_s = int(self._progress_state.get_processed_seconds())
        stall_m = max(1, int(round(
            float(getattr(_bot, "stall_timeout_sec", getattr(conf, "STALL_TIMEOUT_SEC", 300))) / 60.0
        )))
        html = (
            f"<b>⚠️ Possible Encode Stall Detected</b>\n"
            f"<code>{label}</code>\n"
            f"• <b>No output/CPU advance for:</b> <code>~{stall_m}m</code>\n"
            f"• <b>Processed:</b> <code>{stdr(proc_s)}</code> | <b>Active Elapsed:</b> <code>{stdr(int(self._get_active_elapsed_seconds()))}</code>\n\n"
            f"<i>Choose an action below (or Wait 10m if a slow filter is warming up).</i>"
        )
        cb_tok = f"{self.compact_id}:{self._attempt_nonce}"
        buttons = [
            [
                ui_button("🔁 Kill & Retry", data=f"stl_r_{cb_tok}", style="primary"),
                ui_button("⏭ Skip Job", data=f"stl_s_{cb_tok}", style="danger"),
            ],
            [ui_button("⏳ Wait 10m", data=f"stl_w_{cb_tok}", style="default")],
        ]
        target = self.event or self.log_msg
        if target is not None:
            try:
                self._stall_alert_msg = await reply_message(
                    target,
                    html,
                    quote=True,
                    buttons=buttons,
                    parse_mode="html",
                    disable_preview=True,
                )
                return
            except Exception as exc:
                LOGS.warning(f"[Encoder] Stall alert reply failed: {exc}")
        try:
            from bot.utils.msg_utils import convert_buttons_to_pyrogram
            from bot.utils.tg_gate import normalize_parse_mode

            owner_id = int(str(conf.OWNER).split()[0])
            self._stall_alert_msg = await tg_gate.execute(
                pyro.send_message,
                owner_id,
                html,
                reply_markup=convert_buttons_to_pyrogram(buttons),
                parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                disable_web_page_preview=True,
                max_wait=5.0,
                raise_on_flood=False,
            )
        except Exception:
            await bc_msg(html, parse_mode="html")

    async def _check_disk_space_once(self, now_mono: float | None = None) -> bool:
        """Periodic low-disk guard (runs in _watchdog even in QUIET_MODE and re-arms after manual resume)."""
        min_free_cfg = float(getattr(_bot, "disk_min_free_gb", getattr(conf, "DISK_MIN_FREE_GB", 2.0)) or 0.0)
        if min_free_cfg <= 0 or self._is_paused:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        if (now - self._last_disk_check_mono) < 60.0:
            return False
        self._last_disk_check_mono = now
        try:
            from bot.utils.os_utils import check_disk_guard_fast, get_disk_guard_status

            critical_gb = max(0.25, min_free_cfg * 0.5)
            d_stat = await check_disk_guard_fast(get_disk_guard_status, min_free_gb=critical_gb)
            if d_stat["ok"]:
                self._low_disk_paused = False
                return False
            if self._low_disk_paused or (now - self._last_disk_alert_mono) < 60.0:
                return False
            if self.pause():
                self._low_disk_paused = True
                self._paused_by_disk = True
                self._last_disk_alert_mono = now
                LOGS.critical(
                    f"[Encoder] Low disk space ({d_stat['free_gb']:.2f} GB < {critical_gb:.2f} GB) — "
                    f"auto-paused enc_id={self.enc_id}"
                )
                await self.refresh_progress_card()
                alert_html = (
                    f"🚨 <b>Low Disk Space Alert!</b> Only <code>{d_stat['free_gb']:.2f} GB</code> left.\n"
                    f"FFmpeg paused automatically. Free space with <code>/disk</code> then click <b>Resume</b>."
                )
                target = self.event or self.log_msg
                if target is not None:
                    try:
                        from bot.utils.msg_utils import reply_message

                        await reply_message(target, alert_html, quote=True, parse_mode="html")
                    except Exception:
                        pass
                else:
                    try:
                        from bot.utils.tg_gate import normalize_parse_mode

                        owner_id = int(str(conf.OWNER).split()[0])
                        await tg_gate.execute(
                            pyro.send_message,
                            owner_id,
                            alert_html,
                            parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                            disable_web_page_preview=True,
                            max_wait=5.0,
                            raise_on_flood=False,
                        )
                    except Exception:
                        pass
                return True
        except Exception:
            pass
        return False

    async def _watchdog(self):
        """Background safety net: enforces max runtime, periodic disk guard, and stall detection."""
        try:
            while self.process and self.process.returncode is None:
                await asyncio.sleep(30)
                if not self._start_time and self._monotonic_start is None:
                    continue
                if self._is_paused:
                    self._stall_detected_since = None
                    self._last_stall_sample = None
                    continue
                if await self._check_disk_space_once():
                    continue
                elapsed = self._get_active_elapsed_seconds()
                if elapsed > _MAX_RUNTIME_S:
                    LOGS.error(
                        f"[Encoder] FFMPEG_MAX_RUNTIME exceeded ({elapsed:.0f}s > {_MAX_RUNTIME_S}s). "
                        f"Killing process. enc_id={self.enc_id}"
                    )
                    self._killed_by_watchdog = True
                    await self._force_kill()
                    return
                cpu_s = await sync_to_async(self._sample_process_tree_cpu_seconds)
                if self._check_stall(cpu_seconds=cpu_s):
                    LOGS.warning(f"[Encoder] Stall watchdog triggered for enc_id={self.enc_id}")
                    await self._notify_stall()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            LOGS.error(f"[Encoder] Watchdog error: {e}")

    async def _force_kill(self, grace_timeout: float = 10.0):
        """Forcefully terminate the FFmpeg process and ALL its children.

        Resumes suspended processes first so SIGTERM/SIGKILL never leaves stopped orphans.
        """
        if getattr(_bot, "shutting_down", False):
            self._shutdown_aborted = True
        if not self.process:
            return
        grace = max(0.5, float(grace_timeout or 10.0))
        try:
            if self._is_paused:
                self.resume()
            if self.process.returncode is not None:
                return  # Already exited
            # Try to kill the entire process group first (POSIX only)
            try:
                pgid = os.getpgid(self.process.pid)
                os.killpg(pgid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=grace)
                except asyncio.CancelledError:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                    raise
                except (TimeoutError, Exception):
                    # Force kill the entire group
                    os.killpg(pgid, signal.SIGKILL)
                    await asyncio.wait_for(self.process.wait(), timeout=2.0)
                return
            except asyncio.CancelledError:
                raise
            except (ProcessLookupError, PermissionError, OSError):
                # Process already dead, or we can't get pgid —
                # fall back to direct kill
                pass
            except Exception:
                pass
            # Fallback: kill the shell directly (may leave orphan)
            try:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=min(5.0, grace))
                except asyncio.CancelledError:
                    try:
                        self.process.kill()
                    except (ProcessLookupError, Exception):
                        pass
                    raise
                except (TimeoutError, Exception):
                    self.process.kill()
                    await asyncio.wait_for(self.process.wait(), timeout=2.0)
            except asyncio.CancelledError:
                raise
            except (ProcessLookupError, Exception):
                pass
        except ProcessLookupError:
            pass
        except Exception as e:
            LOGS.error(f"[Encoder] Error killing process: {e}")

    def _compute_eta_seconds(
        self, processed_s: float, elapsed_s: float
    ) -> int | None:
        """Return estimated remaining seconds, or None if unavailable."""
        duration = self._total_duration
        if not duration or duration <= 0:
            return None
        remaining_s = max(0.0, duration - processed_s)
        if remaining_s <= 0:
            return 0
        state = self._progress_state
        if state.speed_factor and state.speed_factor > 0.01:
            return max(0, int(remaining_s / state.speed_factor))
        if processed_s > 0 and elapsed_s > 2.0:
            rate = processed_s / elapsed_s
            if rate > 0.01:
                return max(0, int(remaining_s / rate))
        return None

    def _compute_size_projection(
        self, pct_val: float | None, is_final: bool = False
    ) -> tuple[int, int, float | None] | None:
        """Return (current_bytes, projected_bytes, saved_pct) once progress >= 2%."""
        if pct_val is None or pct_val < 2.0:
            return None
        state = self._progress_state
        current_bytes = 0
        if state.total_size and state.total_size > 0:
            current_bytes = int(state.total_size)
        elif self._output_file:
            try:
                current_bytes = int(os.path.getsize(self._output_file))
            except OSError:
                current_bytes = 0
        if current_bytes <= 0:
            return None

        rc = self.process.returncode if self.process else None
        if is_final and rc == 0:
            projected_bytes = current_bytes
        else:
            projected_bytes = int(current_bytes / (pct_val / 100.0))

        saved_pct = None
        if self._input_bytes and self._input_bytes > 0:
            saved_pct = ((self._input_bytes - projected_bytes) / self._input_bytes) * 100.0
        return current_bytes, projected_bytes, saved_pct

    def _format_progress_messages(self, is_final: bool = False) -> tuple[str, str]:
        state = self._progress_state
        duration = self._total_duration
        rc = self.process.returncode if self.process else None
        elapsed_s = self._get_active_elapsed_seconds()

        if is_final and rc == 0:
            pct_val = 100.0
            pct_str = "100.0%"
            status_str = "Completed"
            processed_s = duration if duration > 0 else state.get_processed_seconds()
            eta_sec = 0
        else:
            processed_s = state.get_processed_seconds()
            if duration and duration > 0:
                pct_val = (processed_s / duration) * 100.0
                pct_val = max(0.0, min(99.9, pct_val))
                pct_str = f"{pct_val:.1f}%"
            else:
                pct_val = None
                pct_str = "N/A"

            if self._is_paused:
                status_str = "Paused ⏸"
            elif state.out_time_us is not None or state.frame is not None:
                status_str = self.operation
            else:
                status_str = "Starting FFmpeg..."

            eta_sec = self._compute_eta_seconds(processed_s, elapsed_s)

        base_eta, clock_suffix = format_eta_value(
            eta_sec,
            paused=self._is_paused and not (is_final and rc == 0),
            show_clock=not (is_final and rc == 0),
        )
        elapsed_str = stdr(max(0, int(elapsed_s)))

        if duration and duration > 0:
            time_str = f"{stdr(int(processed_s))} / {stdr(int(duration))}"
            bar_str = render_progress_bar(pct_val, width=10)
        else:
            time_str = f"{stdr(int(processed_s))} / Unknown"
            bar_str = None

        speed_str = state.speed_str or "N/A"
        fps_str = f"{state.fps:.1f}" if state.fps is not None else "N/A"
        frame_str = str(state.frame) if state.frame is not None else "N/A"
        bitrate_str = state.bitrate or "N/A"

        # Build modern HTML progress card
        prog_lines = []
        if bar_str:
            prog_lines.append(f"<pre><code>{html_escape(bar_str)} {html_escape(pct_str)}</code></pre>")
        else:
            prog_lines.append(f"<b>📊 Progress:</b> <code>{html_escape(pct_str)}</code>")

        prog_lines.append(
            f"<b>⏱ Elapsed:</b> <code>{html_escape(elapsed_str)}</code> | "
            f"<b>⏳ ETA:</b> <code>{html_escape(base_eta)}</code>{html_escape(clock_suffix)}"
        )

        speed_size_parts = [f"<b>⚡ Speed:</b> <code>{html_escape(speed_str)}</code>"]
        size_proj = self._compute_size_projection(pct_val, is_final=is_final)
        if size_proj is not None:
            cur_b, proj_b, saved_pct = size_proj
            proj_prefix = "" if (is_final and rc == 0) else "~"
            size_text = f"{hbs(cur_b)} → {proj_prefix}{hbs(proj_b)}" if not (is_final and rc == 0) else hbs(cur_b)
            if saved_pct is not None:
                size_text += f" ({saved_pct:.1f}% saved)"
            speed_size_parts.append(f"<b>💾 Size:</b> <code>{html_escape(size_text)}</code>")
        prog_lines.append(" | ".join(speed_size_parts))

        detail_lines = [f"Time: {time_str}"]
        if fps_str != "N/A":
            detail_lines.append(f"FPS: {fps_str}")
        if frame_str != "N/A":
            detail_lines.append(f"Frame: {frame_str}")
        if bitrate_str != "N/A":
            detail_lines.append(f"Bitrate: {bitrate_str}")
        details_block = expandable_quote("\n".join(detail_lines))
        if details_block:
            prog_lines.append(details_block)

        progress_info = "\n".join(prog_lines)

        safe_out = safe_display_name(self._out_name)
        safe_dl = safe_display_name(self._dl_name)

        event_text = (
            f"<b>🎬 {html_escape(self.operation)} {html_escape(self._emoji)}</b> — <i>{html_escape(status_str)}</i>\n"
            f"<code>{safe_out}</code>\n\n"
            f"{self._a_msg}"
            f"{progress_info}"
        )

        user_tag = (
            f'<a href="tg://user?id={self.user_id}">{html_escape(self.sender.first_name)}</a>'
            if (self.sender and hasattr(self.sender, "first_name"))
            else f"User <code>{self.user_id}</code>"
        )
        log_text = (
            f"<b>👤 User:</b> {user_tag}\n\n"
            f"{self._a_msg}"
            f"<b>🎬 {html_escape(self.operation)}:</b> <code>{safe_out}</code>\n"
            f"<b>📁 Source:</b> <code>{safe_dl}</code>\n\n"
            f"{progress_info}"
        )
        return event_text, log_text

    def get_progress_summary(self, short: bool = False) -> str:
        """Format a compact progress summary suitable for callback query alerts."""
        state = self._progress_state
        duration = self._total_duration
        processed_s = state.get_processed_seconds()
        elapsed_s = self._get_active_elapsed_seconds()
        elapsed_str = stdr(max(0, int(elapsed_s)))

        if duration and duration > 0:
            pct = (processed_s / duration) * 100.0
            pct_str = f"{max(0.0, min(100.0, pct)):.1f}%"
            time_str = f"{stdr(int(processed_s))} / {stdr(int(duration))}"
        else:
            pct_str = "N/A"
            time_str = f"{stdr(int(processed_s))} / Unknown"

        eta_sec = self._compute_eta_seconds(processed_s, elapsed_s)
        eta_str = format_eta_line(eta_sec, paused=self._is_paused, short=True)

        speed = state.speed_str or "N/A"
        fps = f"{state.fps:.1f}" if state.fps is not None else "N/A"
        frame = str(state.frame) if state.frame is not None else "N/A"
        bitrate = state.bitrate or "N/A"

        summary = (
            f"Progress: {pct_str}\n"
            f"Time: {time_str}\n"
            f"Elapsed: {elapsed_str} | ETA: {eta_str}\n"
            f"Speed: {speed} | FPS: {fps}\n"
            f"Frame: {frame} | Bitrate: {bitrate}"
        )
        return summary

    async def _progress_updater(self):
        """Periodically update Telegram message with real FFmpeg progress."""
        if not self.event and not self.log_msg:
            return

        if self._progress_interval is not None:
            base_interval = float(self._progress_interval)
        elif self._total_duration and 0 < self._total_duration <= 30.0:
            base_interval = 4.0
        else:
            base_interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))

        event_failed = False
        log_failed = False
        tick_count = 0
        logged_milestones = set()

        try:
            while self.process and self.process.returncode is None:
                state = self._progress_state
                duration = self._total_duration
                processed_s = state.get_processed_seconds()
                pct_val = (processed_s / duration) * 100.0 if (duration and duration > 0) else None

                # Adaptive interval: for normal/long encodes near completion (>98%), slow down to avoid FloodWait before final report
                if pct_val is not None and pct_val >= 98.0 and duration and duration > 30.0:
                    current_interval = max(base_interval, 30.0)
                else:
                    current_interval = base_interval

                await asyncio.sleep(current_interval)
                tick_count += 1
                if getattr(_bot, "anomaly_alerts_enabled", False) and processed_s > 0:
                    from bot.utils.smart_ops import check_speed
                    check_speed(state.speed_str, (_bot.encode_history or {}).get("records", []))

                if self.is_cancelled or (self.process and self.process.returncode is not None):
                    break

                if (event_failed or not self.event) and (log_failed or not self.log_msg):
                    break

                event_text, log_text = self._format_progress_messages()

                elapsed_s = self._get_active_elapsed_seconds()
                eta_sec = self._compute_eta_seconds(processed_s, elapsed_s)
                eta_str = stdr(eta_sec) if eta_sec is not None else "N/A"
                if duration and duration > 0 and pct_val is not None:
                    clamped_pct = max(0.0, min(99.9, pct_val))
                    pct_str = f"{clamped_pct:.1f}%"
                    for milestone in (25, 50, 75):
                        if milestone not in logged_milestones and clamped_pct >= milestone:
                            logged_milestones.add(milestone)
                            LOGS.info(
                                f"[Encoder] Milestone {milestone}% | enc_id={self.enc_id} | "
                                f"eta={eta_str} | speed={state.speed_str or 'N/A'}"
                            )
                else:
                    pct_str = "N/A"

                out_time_val = (
                    state.out_time
                    if (state.out_time and state.out_time != "N/A")
                    else (f"{processed_s:.2f}s" if processed_s > 0 else "N/A")
                )
                LOGS.debug(
                    f"[Encoder] PROGRESS UPDATER TICK #{tick_count} "
                    f"source={getattr(state, 'source', 'none')} out_time={out_time_val} "
                    f"pct={pct_str} eta={eta_str} speed={state.speed_str or 'N/A'} "
                    f"fps={state.fps if state.fps is not None else 'N/A'}"
                )

                now = time.time()
                event_btn_sig = _buttons_signature(self._event_buttons)
                event_changed = (
                    event_text != self._last_event_text
                    or event_btn_sig != self._last_event_buttons_sig
                )
                event_edited_this_tick = False
                if self.event and not event_failed and event_changed:
                    try:
                        LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT START")
                        res = await tg_gate.safe_edit_message(
                            self.event,
                            event_text,
                            buttons=self._event_buttons,
                            min_interval=0.0,
                            max_wait=0.0,
                            raise_on_flood=False,
                            priority=tg_gate.PRIORITY_LOW,
                            parse_mode="html",
                            disable_preview=True,
                        )
                        if res is not None:
                            LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SUCCESS")
                            self._last_event_text = event_text
                            self._last_event_buttons_sig = event_btn_sig
                            self._last_event_edit_time = now
                            event_edited_this_tick = True
                        else:
                            LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SKIPPED/THROTTLED")
                    except Exception as e:
                        err_str = str(e).lower()
                        if any(k in err_str for k in ["message_id_invalid", "message_not_found", "chat_not_found"]):
                            event_failed = True
                        LOGS.warning(f"[Encoder] TELEGRAM PROGRESS EDIT FAILED: {e}")

                log_btn_sig = _buttons_signature(self._log_buttons)
                log_changed = bool(log_text) and (
                    log_text != self._last_log_text
                    or log_btn_sig != self._last_log_buttons_sig
                )
                if self.log_msg and not log_failed and log_changed:
                    if event_edited_this_tick:
                        await asyncio.sleep(2.1)
                        if not self.process or self.process.returncode is not None:
                            break
                    try:
                        LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT START")
                        res = await tg_gate.safe_edit_message(
                            self.log_msg,
                            log_text,
                            buttons=self._log_buttons,
                            min_interval=0.0,
                            max_wait=0.0,
                            raise_on_flood=False,
                            priority=tg_gate.PRIORITY_LOW,
                            parse_mode="html",
                            disable_preview=True,
                        )
                        if res is not None:
                            LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SUCCESS")
                            self._last_log_text = log_text
                            self._last_log_buttons_sig = log_btn_sig
                            self._last_log_edit_time = now
                        else:
                            LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SKIPPED/THROTTLED")
                    except Exception as e:
                        err_str = str(e).lower()
                        if any(k in err_str for k in ["message_id_invalid", "message_not_found", "chat_not_found"]):
                            log_failed = True
                        LOGS.warning(f"[Encoder] TELEGRAM LOG PROGRESS EDIT FAILED: {e}")

        except asyncio.CancelledError:
            pass
        except Exception as e:
            LOGS.error(f"[Encoder] Progress updater error: {e}")

    async def _send_final_progress(self):
        """Send final 100% progress update upon successful completion."""
        if not self._callback_called:
            return
        if not self.event and not self.log_msg:
            return
        try:
            event_text, log_text = self._format_progress_messages(is_final=True)
            if self.event and event_text:
                LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT START")
                res = await tg_gate.safe_edit_message(
                    self.event,
                    event_text,
                    buttons=self._event_buttons,
                    max_wait=3.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SUCCESS")
                    self._last_event_text = event_text
                    self._last_event_buttons_sig = _buttons_signature(self._event_buttons)
                    self._last_event_edit_time = time.time()
                else:
                    LOGS.debug("[Encoder] TELEGRAM FINAL PROGRESS EDIT SKIPPED/THROTTLED")
            if self.log_msg and log_text:
                LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT START")
                res = await tg_gate.safe_edit_message(
                    self.log_msg,
                    log_text,
                    buttons=self._log_buttons,
                    max_wait=3.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SUCCESS")
                    self._last_log_text = log_text
                    self._last_log_buttons_sig = _buttons_signature(self._log_buttons)
                    self._last_log_edit_time = time.time()
                else:
                    LOGS.debug("[Encoder] TELEGRAM FINAL LOG PROGRESS EDIT SKIPPED/THROTTLED")
        except Exception as e:
            LOGS.warning(f"[Encoder] TELEGRAM FINAL PROGRESS EDIT FAILED: {e}")

    async def callback(self, dl, en, event, user, text=def_enc_msg, stime=None):
        try:
            self.req_clean = True
            self.event = event
            self.user_id = user
            self._callback_called = True
            self._input_file = dl
            self._output_file = en
            self._input_bytes = 0
            if dl:
                try:
                    self._input_bytes = int(os.path.getsize(dl))
                except OSError:
                    self._input_bytes = 0
            if stime:
                self._start_time = stime
            code(self.process, dl, en, user, stime, self.enc_id)
            out = (os.path.split(en))[1]
            self._out_name = out
            self._dl_name = (os.path.split(dl))[1]

            if "Muxing" in text:
                self.operation = "Muxing"

            wah = self.compact_id
            codec_val = (await get_codec(ejob.pending())) if ejob.pending() else ""
            safe_codec = safe_display_name(codec_val)
            a_msg = (
                f"<b>{html_escape(ejob.get_pending_pos())} Job</b>\n└ <code>{safe_codec}</code>\n\n"
                if self.sjob and ejob.get_pending_pos()
                else ""
            )
            self._a_msg = a_msg
            self._init_buttons(wah)

            # If total duration not yet determined, probe from dl
            if (self._total_duration is None or self._total_duration <= 0) and dl and Path(dl).is_file():
                try:
                    self._total_duration = await get_file_duration(dl)
                except Exception:
                    pass

            event_text, log_text = self._format_progress_messages()

            if event:
                try:
                    LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT START")
                    res = await tg_gate.safe_edit_message(
                        event,
                        event_text,
                        buttons=self._event_buttons,
                        max_wait=5.0,
                        raise_on_flood=False,
                        priority=tg_gate.PRIORITY_NORMAL,
                        force=True,
                        parse_mode="html",
                        disable_preview=True,
                    )
                    if res is not None:
                        LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SUCCESS")
                        self._last_event_text = event_text
                        self._last_event_buttons_sig = _buttons_signature(self._event_buttons)
                        self._last_event_edit_time = time.time()
                    else:
                        LOGS.debug("[Encoder] TELEGRAM INITIAL PROGRESS EDIT SKIPPED/THROTTLED")
                except Exception as e:
                    LOGS.warning(f"[Encoder] TELEGRAM PROGRESS EDIT FAILED: {e}")

            if self.log_msg and self.sender:
                code(self.process, dl, en, user, stime, self.log_enc_id)
                register_encoder(self.log_enc_id, self)
                try:
                    LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT START")
                    res = await tg_gate.safe_edit_message(
                        self.log_msg,
                        log_text,
                        buttons=self._log_buttons,
                        max_wait=5.0,
                        raise_on_flood=False,
                        priority=tg_gate.PRIORITY_NORMAL,
                        force=True,
                        parse_mode="html",
                        disable_preview=True,
                    )
                    if res is not None:
                        LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SUCCESS")
                        self._last_log_text = log_text
                        self._last_log_buttons_sig = _buttons_signature(self._log_buttons)
                        self._last_log_edit_time = time.time()
                    else:
                        LOGS.debug("[Encoder] TELEGRAM INITIAL LOG PROGRESS EDIT SKIPPED/THROTTLED")
                except Exception as e:
                    LOGS.warning(f"[Encoder] TELEGRAM LOG PROGRESS EDIT FAILED: {e}")

            # Start periodic updater task
            if self._updater_task is None or self._updater_task.done():
                self._updater_task = asyncio.create_task(self._progress_updater())

        except Exception as _exc:
            await logger(_exc)

    async def _cleanup_runtime_state(self):
        """Cancel helper tasks and release encoder registrations/tokens."""
        if getattr(self, "_is_paused", False):
            try:
                self.resume()
            except Exception:
                pass
        tasks = [
            t
            for t in (
                getattr(self, "_updater_task", None),
                getattr(self, "_watchdog_task", None),
                getattr(self, "_stdout_task", None),
                getattr(self, "_stderr_task", None),
            )
            if t and not t.done()
        ]
        for task in tasks:
            task.cancel()
        try:
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        finally:
            if getattr(self, "enc_id", None):
                unregister_encoder(self.enc_id)
            if getattr(self, "log_enc_id", None):
                unregister_encoder(self.log_enc_id)
            if getattr(self, "req_clean", False):
                decode(self.enc_id, pop=True)
                if getattr(self, "log_enc_id", None):
                    decode(self.log_enc_id, pop=True)

    async def abort_unawaited(self, grace_timeout: float = 10.0):
        """Force-kill and release runtime resources if aborted after start() before await_completion()."""
        try:
            await self._force_kill(grace_timeout=grace_timeout)
        finally:
            await self._cleanup_runtime_state()

    async def await_completion(self):
        """Wait for FFmpeg to complete, with guaranteed cleanup.

        Returns: (stdout, stderr) as bytes.

        After this returns:
        - self.process.returncode is set
        - stderr is captured and bounded in memory
        - the watchdog is cancelled
        - stdout and updater tasks are cancelled/stopped
        - the process is cleaned up
        """
        try:
            # Ensure readers are running if not already started
            if self._stderr_task is None or self._stderr_task.done():
                self._stderr_task = asyncio.create_task(self._read_stderr_stream())
            if self._stdout_task is None or self._stdout_task.done():
                self._stdout_task = asyncio.create_task(self._read_stdout_stream())

            # Wait for process to finish
            await self.process.wait()

            # Ensure readers finish
            for task in (self._stderr_task, self._stdout_task):
                if task and not task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=5)
                    except (TimeoutError, Exception):
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass

            if self.process.returncode is None:
                LOGS.error(
                    f"[Encoder] Process has no returncode after wait(). "
                    f"Force killing. enc_id={self.enc_id}"
                )
                await self._force_kill()

            # If successful, do final 100% progress update before updater stops
            if self.process.returncode == 0:
                self._progress_state.progress = "end"
                try:
                    await self._send_final_progress()
                except Exception as e:
                    LOGS.warning(f"[Encoder] Failed to send final progress: {e}")

            stdout_data = b""
            stderr_data = self._build_stderr_bytes()
            return (stdout_data, stderr_data)

        except asyncio.CancelledError:
            LOGS.warning(f"[Encoder] await_completion cancelled; killing FFmpeg process enc_id={self.enc_id}")
            try:
                grace = 1.2 if getattr(_bot, "shutting_down", False) else 10.0
                await self._force_kill(grace_timeout=grace)
            except Exception:
                pass
            raise
        except Exception as e:
            LOGS.error(f"[Encoder] await_completion error: {e}")
            await self._force_kill()
            return (b'', b'')
        finally:
            await self._cleanup_runtime_state()
