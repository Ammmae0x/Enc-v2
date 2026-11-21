"""EBU R128 2-pass audio loudness normalization helpers (`P10`: `/norm` & `-norm`)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shlex
from typing import Any, Callable, Iterable, Optional

from bot import LOGS
from bot.utils.bot_utils import hbs
from bot.utils.os_utils import sanitize_filename
from bot.utils.sample_utils import (
    get_media_tool_semaphore,
    is_http_url,
    probe_media_details,
    run_subprocess_exec,
)
from bot.utils.ui_utils import html_escape

DEFAULT_TARGET_I = -16.0
DEFAULT_TARGET_TP = -1.5
DEFAULT_TARGET_LRA = 11.0
DEFAULT_NORM_CODEC = "aac"
DEFAULT_NORM_BITRATE = "192k"

_CODEC_ALIASES: dict[str, tuple[str, str]] = {
    "aac": ("aac", "192k"),
    "opus": ("libopus", "128k"),
    "libopus": ("libopus", "128k"),
    "ac3": ("ac3", "384k"),
    "eac3": ("eac3", "384k"),
    "flac": ("flac", ""),
}

_NORM_FLAG_ALIASES: dict[str, tuple[bool, Optional[str], Optional[str]]] = {
    # mode -> (force_reencode_audio, fallback_codec, fallback_bitrate)
    "1": (False, None, None),
    "true": (False, None, None),
    "on": (False, None, None),
    "auto": (False, None, None),
    "yes": (False, None, None),
    "aac": (True, "aac", "192k"),
    "stereo": (True, "aac", "192k"),
    "force": (True, "aac", "192k"),
    "opus": (True, "libopus", "128k"),
    "libopus": (True, "libopus", "128k"),
}

_JSON_BLOCK_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


def _parse_finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
    except (ValueError, TypeError):
        return None
    if not math.isfinite(num):
        return None
    return num


def parse_norm_flag(value: Any) -> Optional[dict[str, Any]]:
    """Normalize per-job `-norm` metadata/flag value into a config dict or None.

    - `True` / `"on"` / `"auto"`: enable 2-pass loudnorm, skipping when `-c:a copy`.
    - `"aac"` / `"opus"` / `"libopus"` / `"force"`: enable 2-pass loudnorm and
      force stereo AAC/Opus re-encode if template specifies `-c:a copy`.
    - `False` / `None` / `"off"`: disabled.
    """
    if value is None or value is False:
        return None
    if value is True:
        return {"enabled": True, "force_reencode_audio": False, "codec": "aac", "bitrate": "192k"}
    if isinstance(value, dict):
        if not value.get("enabled", True):
            return None
        codec_key = str(value.get("codec") or "aac").strip().lower()
        codec_name, def_br = _CODEC_ALIASES.get(codec_key, ("aac", "192k"))
        return {
            "enabled": True,
            "force_reencode_audio": bool(value.get("force_reencode_audio", False)),
            "codec": codec_name,
            "bitrate": str(value.get("bitrate") or def_br or "192k"),
        }
    key = str(value).strip().lower()
    if not key or key in ("0", "false", "off", "no", "none"):
        return None
    if key in _NORM_FLAG_ALIASES:
        force_re, codec, br = _NORM_FLAG_ALIASES[key]
        return {
            "enabled": True,
            "force_reencode_audio": force_re,
            "codec": codec or "aac",
            "bitrate": br or "192k",
        }
    raise ValueError(
        f"Invalid -norm mode {value!r}. Use -norm, -norm aac, or -norm opus."
    )


def parse_loudness_json(
    stderr_text: str,
    *,
    target_i: float = DEFAULT_TARGET_I,
    target_tp: float = DEFAULT_TARGET_TP,
    target_lra: float = DEFAULT_TARGET_LRA,
) -> Optional[dict[str, Any]]:
    """Parse EBU R128 Pass-1 `loudnorm=...:print_format=json` stats from FFmpeg stderr.

    Returns `None` if no valid JSON block is found or if required measurements are
    non-finite (e.g. silent audio track returning `"-inf"`).
    """
    raw = str(stderr_text or "")
    if not raw:
        return None
    matches = _JSON_BLOCK_RE.findall(raw)
    if not matches:
        return None

    parsed: Optional[dict[str, Any]] = None
    for candidate in reversed(matches):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and "input_i" in obj:
                parsed = obj
                break
        except json.JSONDecodeError:
            continue
    if parsed is None:
        return None

    input_i = _parse_finite_float(parsed.get("input_i"))
    input_tp = _parse_finite_float(parsed.get("input_tp"))
    input_lra = _parse_finite_float(parsed.get("input_lra"))
    input_thresh = _parse_finite_float(parsed.get("input_thresh"))
    target_offset = _parse_finite_float(parsed.get("target_offset"))

    if any(v is None for v in (input_i, input_tp, input_lra, input_thresh, target_offset)):
        return None

    return {
        "input_i": input_i,
        "input_tp": input_tp,
        "input_lra": input_lra,
        "input_thresh": input_thresh,
        "target_offset": target_offset,
        "output_i": _parse_finite_float(parsed.get("output_i")),
        "output_tp": _parse_finite_float(parsed.get("output_tp")),
        "output_lra": _parse_finite_float(parsed.get("output_lra")),
        "output_thresh": _parse_finite_float(parsed.get("output_thresh")),
        "normalization_type": str(parsed.get("normalization_type") or "dynamic"),
        "target_i": float(target_i),
        "target_tp": float(target_tp),
        "target_lra": float(target_lra),
    }


def build_loudnorm_filter(
    stats: dict[str, Any],
    *,
    target_i: Optional[float] = None,
    target_tp: Optional[float] = None,
    target_lra: Optional[float] = None,
    linear: bool = True,
    sample_rate: Optional[int] = 48000,
) -> str:
    """Construct the Pass-2 linear `loudnorm` FFmpeg audio filter expression."""
    if not isinstance(stats, dict):
        raise ValueError("Loudness stats dict is required.")

    mi = _parse_finite_float(stats.get("input_i"))
    mtp = _parse_finite_float(stats.get("input_tp"))
    mlra = _parse_finite_float(stats.get("input_lra"))
    mth = _parse_finite_float(stats.get("input_thresh"))
    off = _parse_finite_float(stats.get("target_offset"))
    if any(v is None for v in (mi, mtp, mlra, mth, off)):
        raise ValueError("Loudness stats contain missing or non-finite measurements.")

    ti = float(target_i if target_i is not None else stats.get("target_i", DEFAULT_TARGET_I))
    tp = float(target_tp if target_tp is not None else stats.get("target_tp", DEFAULT_TARGET_TP))
    lra = float(target_lra if target_lra is not None else stats.get("target_lra", DEFAULT_TARGET_LRA))
    lin = "true" if linear else "false"
    expr = (
        f"loudnorm=I={ti:g}:TP={tp:g}:LRA={lra:g}:"
        f"measured_I={mi:.2f}:measured_TP={mtp:.2f}:"
        f"measured_LRA={mlra:.2f}:measured_thresh={mth:.2f}:"
        f"offset={off:.2f}:linear={lin}:print_format=summary"
    )
    if sample_rate and int(sample_rate) > 0:
        expr = f"{expr},aresample={int(sample_rate)}"
    return expr


async def analyze_loudness(
    src_path: str,
    *,
    target_i: float = DEFAULT_TARGET_I,
    target_tp: float = DEFAULT_TARGET_TP,
    target_lra: float = DEFAULT_TARGET_LRA,
    audio_stream: Optional[int | str] = None,
    stream_spec: Optional[str] = None,
    timeout: float = 240.0,
) -> Optional[dict[str, Any]]:
    """Run FFmpeg EBU R128 Pass-1 analysis (`loudnorm=...:print_format=json`) on `src_path`."""
    if not src_path or (not is_http_url(src_path) and not os.path.isfile(src_path)):
        return None

    from bot.workers.encoders.encode import apply_ffmpeg_nice_args

    flt = f"loudnorm=I={float(target_i):g}:TP={float(target_tp):g}:LRA={float(target_lra):g}:print_format=json"
    argv: list[str] = ["ffmpeg", "-hide_banner", "-nostats"]
    if is_http_url(src_path):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend(["-i", str(src_path), "-vn", "-sn", "-dn"])
    if stream_spec is not None and str(stream_spec).strip():
        spec = str(stream_spec).strip().rstrip("?")
        argv.extend(["-map", spec if spec.startswith("0:") else f"0:{spec}"])
    elif audio_stream is not None:
        if isinstance(audio_stream, str) and ":" in audio_stream:
            spec = audio_stream.strip().rstrip("?")
            argv.extend(["-map", spec if spec.startswith("0:") else f"0:{spec}"])
        else:
            argv.extend(["-map", f"0:a:{int(audio_stream)}"])
    argv.extend(["-af", flt, "-f", "null", "-"])
    argv = apply_ffmpeg_nice_args(argv)

    try:
        rc, _, stderr_txt = await run_subprocess_exec(argv, timeout=timeout, max_stderr=131_072)
    except Exception as exc:
        LOGS.debug(f"[loudnorm] Pass-1 analysis failed for {src_path}: {exc}")
        return None

    if rc != 0:
        LOGS.debug(f"[loudnorm] Pass-1 exited with rc={rc} for {src_path}")
        return None

    return parse_loudness_json(
        stderr_txt,
        target_i=target_i,
        target_tp=target_tp,
        target_lra=target_lra,
    )


def _detect_audio_cmd_state(tokens: list[str]) -> dict[str, Any]:
    """Inspect FFmpeg argv tokens for audio codec(s), `-an`, and existing audio filters."""
    acodec = ""
    global_codec = ""
    has_an = False
    has_ac = False
    has_ba = False
    af_idx: Optional[int] = None
    fc_idx: Optional[int] = None
    acodec_indices: list[int] = []
    acodec_copy_indices: list[int] = []
    global_codec_idx: Optional[int] = None
    filter_texts: list[str] = []

    has_ar = False
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None
        if low == "-an":
            has_an = True
        elif low == "-ar" and nxt is not None:
            has_ar = True
        elif (low in ("-c:a", "-codec:a", "-acodec") or low.startswith(("-c:a:", "-codec:a:"))) and nxt is not None:
            val = nxt.strip().lower()
            acodec = val
            acodec_indices.append(idx)
            if val == "copy":
                acodec_copy_indices.append(idx)
        elif low in ("-c", "-codec") and nxt is not None:
            global_codec = nxt.strip().lower()
            global_codec_idx = idx
        elif low == "-ac" and nxt is not None:
            has_ac = True
        elif low in ("-b:a", "-ab") and nxt is not None:
            has_ba = True
        elif low in ("-af", "-filter:a") and nxt is not None:
            af_idx = idx
            filter_texts.append(nxt.lower())
        elif low in ("-filter_complex", "-lavfi") and nxt is not None:
            fc_idx = idx
            filter_texts.append(nxt.lower())

    eff_codec = acodec or global_codec
    is_copy = bool(acodec_copy_indices) or (not acodec_indices and global_codec == "copy")
    return {
        "acodec": acodec,
        "global_codec": global_codec,
        "effective_codec": eff_codec,
        "is_copy": is_copy,
        "has_an": has_an,
        "has_ac": has_ac,
        "has_ar": has_ar,
        "has_ba": has_ba,
        "af_idx": af_idx,
        "fc_idx": fc_idx,
        "acodec_indices": acodec_indices,
        "acodec_copy_indices": acodec_copy_indices,
        "global_codec_idx": global_codec_idx,
        "existing_filters": " ".join(filter_texts),
    }


_VIDEO_ONLY_FC_MARKERS = (
    "scale", "crop", "overlay", "zscale", "subtitles=", "ass=", "drawtext",
    "hwupload", "hwdownload", "format=yuv", "format=nv12", "format=rgb", "format=rgba", "palette",
)


def _find_audio_fc_pad(
    fc_str: str,
    *,
    audio_stream_indices: Optional[Iterable[int]] = None,
) -> Optional[str]:
    """Return the first audio input pad label in `-filter_complex` (e.g. `[0:a]`, `[0:a:0]`, `[0:1]`)."""
    raw = str(fc_str or "")
    m_aud = re.search(r"\[0:a(?::\d+)?\??\]", raw, flags=re.IGNORECASE)
    if m_aud:
        return m_aud.group(0)

    if audio_stream_indices is not None:
        idx_set = {int(i) for i in audio_stream_indices}
        for m_num in re.finditer(r"\[0:(\d+)\??\]", raw):
            if int(m_num.group(1)) in idx_set:
                return m_num.group(0)
        return None

    has_video_pad = bool(re.search(r"\[0:v(?::\d+)?\??\]", raw, flags=re.IGNORECASE))
    for chain in raw.split(";"):
        m_num = re.search(r"\[0:(\d+)\??\]", chain)
        if not m_num:
            continue
        idx = int(m_num.group(1))
        if idx == 0 and not has_video_pad:
            continue
        chain_low = chain.lower()
        if any(mk in chain_low for mk in _VIDEO_ONLY_FC_MARKERS) and not any(
            ak in chain_low for ak in ("aresample", "loudnorm", "volume", "amerge", "amix", "pan=", "atempo", "dynaudnorm", "acompressor", "anull")
        ):
            continue
        return m_num.group(0)
    return None


def _insert_into_audio_filter_complex(
    fc_str: str,
    filter_expr: str,
    *,
    audio_stream_indices: Optional[Iterable[int]] = None,
) -> str:
    raw = str(fc_str or "").strip()
    target = _find_audio_fc_pad(raw, audio_stream_indices=audio_stream_indices)
    if not target:
        return raw
    n = 1
    while f"[apre{n}]" in raw:
        n += 1
    pad = f"[apre{n}]"
    updated = raw.replace(target, pad, 1)
    return f"{target}{filter_expr}{pad};{updated}"


def inject_af_filter(
    cmd: Any,
    filter_expr: str,
    *,
    audio_stream_indices: Optional[Iterable[int]] = None,
) -> Any:
    """Inject an audio filter expression into `-af` (or audio `-filter_complex`) cleanly."""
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
    state = _detect_audio_cmd_state(rewritten)
    af_idx = state["af_idx"]
    fc_idx = state["fc_idx"]

    if af_idx is not None:
        cur_af = rewritten[af_idx + 1].strip()
        rewritten[af_idx + 1] = f"{cur_af},{expr}" if cur_af else expr
    elif fc_idx is not None and _find_audio_fc_pad(
        rewritten[fc_idx + 1], audio_stream_indices=audio_stream_indices
    ):
        rewritten[fc_idx + 1] = _insert_into_audio_filter_complex(
            rewritten[fc_idx + 1], expr, audio_stream_indices=audio_stream_indices
        )
    else:
        out_pos = _find_ffmpeg_output_pos(rewritten)
        rewritten = rewritten[:out_pos] + ["-af", expr] + rewritten[out_pos:]

    if is_list:
        return rewritten
    return " ".join(shlex.quote(t) for t in rewritten)


def apply_loudnorm_to_ffmpeg_cmd(
    cmd: Any,
    stats: Optional[dict[str, Any]],
    *,
    force_reencode_audio: bool = False,
    fallback_codec: str = DEFAULT_NORM_CODEC,
    fallback_bitrate: str = DEFAULT_NORM_BITRATE,
    target_i: Optional[float] = None,
    target_tp: Optional[float] = None,
    target_lra: Optional[float] = None,
    audio_stream_indices: Optional[Iterable[int]] = None,
) -> tuple[Any, Optional[str]]:
    """Inject 2-pass linear `loudnorm` into `cmd` if compatible with audio codec settings.

    Skips cleanly when `-an` is present, when `loudnorm=` is already configured, or
    when audio is stream-copied (`-c:a copy` / `-c copy`) unless `force_reencode_audio=True`
    forces stereo AAC/Opus re-encoding.
    """
    if not cmd or not isinstance(stats, dict):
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
    if not tokens or _find_ffmpeg_token_index(tokens) is None:
        return cmd, None

    state = _detect_audio_cmd_state(tokens)
    if state["has_an"] or "loudnorm=" in state["existing_filters"]:
        return cmd, None

    try:
        ln_filter = build_loudnorm_filter(
            stats,
            target_i=target_i,
            target_tp=target_tp,
            target_lra=target_lra,
            linear=True,
            sample_rate=None if state["has_ar"] else 48000,
        )
    except ValueError:
        return cmd, None

    rewritten = list(tokens)
    codec_note = ""
    if state["is_copy"]:
        if not force_reencode_audio:
            return cmd, None
        eff_codec, def_br = _CODEC_ALIASES.get(str(fallback_codec or "aac").strip().lower(), ("aac", "192k"))
        eff_br = str(fallback_bitrate or def_br or "192k")
        extras: list[str] = []
        if not state["has_ac"]:
            extras.extend(["-ac", "2"])
        if eff_codec != "flac" and not state["has_ba"] and eff_br:
            extras.extend(["-b:a", eff_br])

        if state["acodec_copy_indices"]:
            copy_idxs = list(state["acodec_copy_indices"])
            last_copy = copy_idxs[-1]
            for idx in reversed(copy_idxs):
                rewritten[idx + 1] = eff_codec
                if idx == last_copy and extras:
                    rewritten[idx + 2 : idx + 2] = extras
        elif state["global_codec_idx"] is not None:
            idx = state["global_codec_idx"]
            rewritten[idx + 2 : idx + 2] = ["-c:a", eff_codec, *extras]
        else:
            out_pos = _find_ffmpeg_output_pos(rewritten)
            rewritten[out_pos:out_pos] = ["-c:a", eff_codec, *extras]
        codec_note = f" → {eff_codec} 2ch"

    final_tokens = inject_af_filter(
        rewritten, ln_filter, audio_stream_indices=audio_stream_indices
    )
    ti = float(target_i if target_i is not None else stats.get("target_i", DEFAULT_TARGET_I))
    note = f"R128 {stats['input_i']:.1f}→{ti:g} LUFS{codec_note}"
    if is_list:
        return final_tokens, note
    return " ".join(shlex.quote(t) for t in final_tokens), note


@dataclass
class NormOptions:
    target_i: float = DEFAULT_TARGET_I
    target_tp: float = DEFAULT_TARGET_TP
    target_lra: float = DEFAULT_TARGET_LRA
    codec: str = DEFAULT_NORM_CODEC
    bitrate: str = DEFAULT_NORM_BITRATE
    channels: Optional[int] = None


def parse_norm_args(args: Optional[str]) -> tuple[NormOptions, list[str]]:
    """Parse `/norm [-i -16] [-tp -1.5] [-lra 11] [-c aac|opus|flac] [-b 192k] [-stereo] [url]`."""
    opts = NormOptions()
    positionals: list[str] = []
    raw = str(args or "").strip()
    if not raw:
        return opts, positionals

    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    explicit_bitrate = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if low in ("-i", "--i", "-lufs", "--target-i"):
            if nxt is None:
                raise ValueError(f"Missing value after {tok}.")
            val = float(nxt)
            if val < -36.0 or val > -5.0:
                raise ValueError("Target integrated loudness (-i) must be between -36 and -5 LUFS.")
            opts.target_i = val
            i += 2
            continue
        if low in ("-tp", "--tp"):
            if nxt is None:
                raise ValueError(f"Missing value after {tok}.")
            val = float(nxt)
            if val < -9.0 or val > 0.0:
                raise ValueError("True peak (-tp) must be between -9.0 and 0.0 dBTP.")
            opts.target_tp = val
            i += 2
            continue
        if low in ("-lra", "--lra"):
            if nxt is None:
                raise ValueError(f"Missing value after {tok}.")
            val = float(nxt)
            if val < 1.0 or val > 20.0:
                raise ValueError("Loudness range (-lra) must be between 1 and 20 LU.")
            opts.target_lra = val
            i += 2
            continue
        if low in ("-c", "-c:a", "--codec"):
            if nxt is None:
                raise ValueError(f"Missing codec after {tok}.")
            ckey = nxt.strip().lower()
            if ckey not in _CODEC_ALIASES:
                raise ValueError(f"Unsupported codec {nxt!r}. Use aac, opus, ac3, eac3, or flac.")
            c_name, def_br = _CODEC_ALIASES[ckey]
            opts.codec = c_name
            if not explicit_bitrate:
                opts.bitrate = def_br
            i += 2
            continue
        if low in ("-b", "-b:a", "--bitrate"):
            if nxt is None:
                raise ValueError(f"Missing bitrate after {tok}.")
            if not re.fullmatch(r"\d+[kKmM]?", nxt.strip()):
                raise ValueError(f"Invalid audio bitrate {nxt!r} (e.g. 128k, 192k).")
            opts.bitrate = nxt.strip()
            explicit_bitrate = True
            i += 2
            continue
        if low in ("-stereo", "--stereo", "-2ch"):
            opts.channels = 2
            i += 1
            continue
        if low in ("-ac", "--channels"):
            if nxt is None or not nxt.isdigit() or int(nxt) not in (1, 2, 6, 8):
                raise ValueError("Channel count (-ac) must be 1, 2, 6, or 8.")
            opts.channels = int(nxt)
            i += 2
            continue
        if low in _CODEC_ALIASES and not positionals:
            c_name, def_br = _CODEC_ALIASES[low]
            opts.codec = c_name
            if not explicit_bitrate:
                opts.bitrate = def_br
            i += 1
            continue
        if tok.startswith("-"):
            raise ValueError(f"Unknown flag {tok!r}. Use -i, -tp, -lra, -c, -b, or -stereo.")
        positionals.append(tok)
        i += 1

    return opts, positionals


def build_standalone_norm_argv(
    src_path: str,
    out_path: str,
    stats: dict[str, Any],
    opts: NormOptions,
) -> list[str]:
    """Build FFmpeg argv for fast `-c:v copy` + 2-pass linear `loudnorm` audio remux."""
    ln_filter = build_loudnorm_filter(
        stats,
        target_i=opts.target_i,
        target_tp=opts.target_tp,
        target_lra=opts.target_lra,
        linear=True,
    )
    argv: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if is_http_url(src_path):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend([
        "-i", str(src_path),
        "-map", "0:v?",
        "-map", "0:a",
        "-map", "0:s?",
        "-c:v", "copy",
        "-c:s", "copy",
        "-af", ln_filter,
        "-c:a", opts.codec,
    ])
    if opts.channels:
        argv.extend(["-ac", str(int(opts.channels))])
    if opts.codec != "flac" and opts.bitrate:
        argv.extend(["-b:a", str(opts.bitrate)])
    if str(out_path).lower().endswith(".mp4"):
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(out_path))
    return argv


async def normalize_audio_remux(
    src_path: str,
    work_dir: str,
    opts: Optional[NormOptions] = None,
    *,
    output_name: Optional[str] = None,
    on_status: Optional[Callable[[str], Any]] = None,
    timeout: float = 600.0,
) -> tuple[str, dict[str, Any]]:
    """Run 2-pass EBU R128 loudness normalization with stream-copied video into `work_dir`."""
    from bot.workers.encoders.encode import apply_ffmpeg_nice_args

    eff_opts = opts or NormOptions()
    os.makedirs(work_dir, exist_ok=True)

    meta = await probe_media_details(src_path)
    if not meta.get("has_audio"):
        raise ValueError("Input video has no audio stream to normalize.")

    if on_status:
        res = on_status("Pass 1/2: Analyzing EBU R128 loudness…")
        if hasattr(res, "__await__"):
            await res

    async with get_media_tool_semaphore():
        stats = await analyze_loudness(
            src_path,
            target_i=eff_opts.target_i,
            target_tp=eff_opts.target_tp,
            target_lra=eff_opts.target_lra,
            timeout=min(timeout, 240.0),
        )
        if stats is None:
            raise RuntimeError(
                "EBU R128 Pass-1 loudness analysis failed (audio stream may be silent or unreadable)."
            )

        base_name = sanitize_filename(output_name or os.path.basename(src_path) or "video.mkv")
        stem = Path(base_name).stem
        src_ext = Path(base_name).suffix.lower() or ".mkv"
        # libopus/flac or MKV subtitles remux most reliably in .mkv
        if eff_opts.codec in ("libopus", "flac") or src_ext not in (".mp4", ".m4v", ".mov"):
            out_ext = ".mkv"
        else:
            out_ext = ".mp4"
        out_path = os.path.join(work_dir, f"{stem}_[norm]{out_ext}")

        if on_status:
            res = on_status(
                f"Pass 2/2: Normalizing {stats['input_i']:.1f} → {eff_opts.target_i:g} LUFS ({eff_opts.codec})…"
            )
            if hasattr(res, "__await__"):
                await res

        argv = build_standalone_norm_argv(src_path, out_path, stats, eff_opts)
        argv = apply_ffmpeg_nice_args(argv)
        rc, _, err_txt = await run_subprocess_exec(argv, timeout=timeout)
        if rc != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) <= 0:
            raise RuntimeError(
                f"FFmpeg loudnorm Pass-2 failed (rc={rc}): {(err_txt or '').strip()[-300:]}"
            )

    return out_path, stats


def format_loudness_report_html(
    filename: str,
    stats: dict[str, Any],
    opts: NormOptions,
    *,
    out_size: int = 0,
) -> str:
    """Format a concise Telegram HTML caption summarizing 2-pass R128 normalization."""
    safe_name = html_escape(str(filename or "video")[:180])
    codec_lbl = opts.codec.upper()
    if opts.codec != "flac" and opts.bitrate:
        codec_lbl = f"{codec_lbl} {opts.bitrate}"
    if opts.channels:
        codec_lbl += f" ({opts.channels}ch)"
    sz_bit = f" | <b>Size:</b> <code>{html_escape(hbs(out_size))}</code>" if out_size > 0 else ""
    return (
        f"<b>🔊 EBU R128 2-Pass Normalized</b>\n"
        f"<code>{safe_name}</code>\n"
        f"• <b>Measured:</b> <code>{stats['input_i']:.1f} LUFS</code> | "
        f"<b>TP:</b> <code>{stats['input_tp']:.1f} dBTP</code> | "
        f"<b>LRA:</b> <code>{stats['input_lra']:.1f} LU</code>\n"
        f"• <b>Target:</b> <code>{opts.target_i:g} LUFS</code> / <code>{opts.target_tp:g} dBTP</code> "
        f"(linear 2-pass)\n"
        f"• <b>Audio:</b> <code>{html_escape(codec_lbl)}</code> | <b>Video:</b> <code>Copy</code>{sz_bit}"
    )
