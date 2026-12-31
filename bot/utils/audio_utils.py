"""EBU R128 2-pass audio loudness normalization helpers (`P10`: `/norm` & `-norm`)."""

from __future__ import annotations

from bot.utils.file_io import file_io
import json
import math
import os
import re
import shlex
import stat
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
_NORM_CHANNEL_LAYOUTS = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}
_LOUDNESS_CACHE_MAX = 32
_LOUDNESS_CACHE: OrderedDict[tuple, dict[str, Any]] = OrderedDict()

_CODEC_ALIASES: dict[str, tuple[str, str]] = {
    "aac": ("aac", "192k"),
    "opus": ("libopus", "128k"),
    "libopus": ("libopus", "128k"),
    "ac3": ("ac3", "384k"),
    "eac3": ("eac3", "384k"),
    "flac": ("flac", ""),
}

_NORM_FLAG_ALIASES: dict[str, tuple[bool, str | None, str | None]] = {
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


def build_studio_audio_filters(stereo_mode, loudness_mode, streams):
    """Create a shared surround mix only when every selected track supports it."""
    if streams == []:
        return []
    filters = []
    layouts = {stream.get("channel_layout") for stream in (streams or ())}
    surround = {"5.1", "5.1(side)", "7.1"}
    if stereo_mode in ("standard", "dialogue_boost") and layouts and layouts <= surround:
        center = 1.1 if stereo_mode == "dialogue_boost" else 0.707
        filters.append(
            f"pan=stereo|FL<FL+{center}*FC+0.5*SL+0.5*BL+0.2*LFE|"
            f"FR<FR+{center}*FC+0.5*SR+0.5*BR+0.2*LFE"
        )
    if loudness_mode == "dynaudnorm":
        filters.append("dynaudnorm=f=250:g=15:p=0.9")
    elif loudness_mode == "loudnorm":
        filters.extend([
            "loudnorm=I=-16:LRA=11:TP=-1.5",
            "aresample=48000",
            "aeval='if(isnan(val(ch))+isinf(val(ch)),0,val(ch))':channel_layout=same",
        ])
    return filters


def _norm_channel_filter(channels: int | None) -> str:
    layout = _NORM_CHANNEL_LAYOUTS.get(channels)
    return f"aformat=channel_layouts={layout}" if layout else ""


def _parse_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
    except (ValueError, TypeError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _parse_norm_target_lufs(raw: Any) -> float | None:
    """Parse numeric LUFS target (e.g. `-14`, `-16.0`, `-14lufs`) in [-36.0, -5.0]."""
    if isinstance(raw, bool):
        return None
    s = str(raw or "").strip().lower()
    if s.endswith("lufs"):
        s = s[:-4].strip()
    elif s.endswith("db"):
        s = s[:-2].strip()
    if not s or not s.startswith("-"):
        return None
    val = _parse_finite_float(s)
    if val is None or val < -36.0 or val > -5.0:
        return None
    return round(val, 2)


def parse_norm_flag(value: Any) -> dict[str, Any] | None:
    """Normalize per-job `-norm` metadata/flag value into a config dict or None.

    - `True` / `"on"` / `"auto"`: enable 2-pass loudnorm, skipping when `-c:a copy`.
    - `"aac"` / `"opus"` / `"libopus"` / `"force"`: enable 2-pass loudnorm and
      force stereo AAC/Opus re-encode if template specifies `-c:a copy`.
    - Numeric target LUFS in `[-36, -5]` (e.g. `"-14"`, `"-16lufs"`): enable
      2-pass loudnorm targeting that integrated loudness (`target_i`).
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
        out: dict[str, Any] = {
            "enabled": True,
            "force_reencode_audio": bool(value.get("force_reencode_audio", False)),
            "codec": codec_name,
            "bitrate": str(value.get("bitrate") or def_br or "192k"),
        }
        if value.get("target_i") is not None:
            ti = _parse_finite_float(value.get("target_i"))
            if ti is not None and -36.0 <= ti <= -5.0:
                out["target_i"] = round(ti, 2)
        return out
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
    target_i = _parse_norm_target_lufs(key)
    if target_i is not None:
        return {
            "enabled": True,
            "force_reencode_audio": False,
            "codec": "aac",
            "bitrate": "192k",
            "target_i": target_i,
        }
    raise ValueError(
        f"Invalid -norm mode {value!r}. Use -norm, -norm aac, -norm opus, or LUFS target (-14)."
    )


def parse_loudness_json(
    stderr_text: str,
    *,
    target_i: float = DEFAULT_TARGET_I,
    target_tp: float = DEFAULT_TARGET_TP,
    target_lra: float = DEFAULT_TARGET_LRA,
) -> dict[str, Any] | None:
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

    parsed: dict[str, Any] | None = None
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
    target_i: float | None = None,
    target_tp: float | None = None,
    target_lra: float | None = None,
    linear: bool = True,
    sample_rate: int | None = 48000,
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
        # FFmpeg 5/6 can fail to negotiate the AAC layout when aresample
        # follows loudnorm directly. Constrain only the rate, leaving channels free.
        rate = int(sample_rate)
        expr = f"{expr},aformat=sample_rates={rate},aresample={rate}"
    return expr


def _local_loudness_identity(path):
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (os.path.abspath(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except (OSError, TypeError, ValueError):
        return None


async def analyze_loudness(
    src_path: str,
    *,
    target_i: float = DEFAULT_TARGET_I,
    target_tp: float = DEFAULT_TARGET_TP,
    target_lra: float = DEFAULT_TARGET_LRA,
    audio_stream: int | str | None = None,
    stream_spec: str | None = None,
    stereo: bool = False,
    channels: int | None = None,
    timeout: float = 240.0,
) -> dict[str, Any] | None:
    """Run FFmpeg EBU R128 Pass-1 analysis (`loudnorm=...:print_format=json`) on `src_path`."""
    if not src_path:
        return None
    remote = is_http_url(src_path)
    identity = None if remote else await file_io(_local_loudness_identity, src_path)
    if not remote and identity is None:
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
    channel_filter = _norm_channel_filter(channels if channels is not None else (2 if stereo else None))
    if channel_filter:
        flt = f"{channel_filter},{flt}"
    argv.extend(["-af", flt, "-f", "null", "-"])
    argv = apply_ffmpeg_nice_args(argv)

    # A repeated local encode or normalization pass may measure the exact
    # same unchanged audio again. Reuse only successful measurements of a
    # single (explicit or automatic) stream and the identical filter/targets.
    # Do not share ambiguous maps, remote inputs, failed or silent analyses.
    map_spec = argv[argv.index("-map") + 1] if "-map" in argv else None
    cacheable = identity is not None and (map_spec is None or re.fullmatch(r"0:(?:a:)?\d+", map_spec))
    key = (identity, tuple(argv), float(target_i), float(target_tp), float(target_lra))
    if cacheable and key in _LOUDNESS_CACHE:
        _LOUDNESS_CACHE.move_to_end(key)
        return dict(_LOUDNESS_CACHE[key])

    try:
        rc, _, stderr_txt = await run_subprocess_exec(argv, timeout=timeout, max_stderr=131_072)
    except Exception as exc:
        LOGS.debug(f"[loudnorm] Pass-1 analysis failed for {src_path}: {exc}")
        return None

    if rc != 0:
        LOGS.debug(f"[loudnorm] Pass-1 exited with rc={rc} for {src_path}")
        return None

    result = parse_loudness_json(
        stderr_txt,
        target_i=target_i,
        target_tp=target_tp,
        target_lra=target_lra,
    )
    if cacheable and result is not None and await file_io(_local_loudness_identity, src_path) == identity:
        _LOUDNESS_CACHE[key] = dict(result)
        _LOUDNESS_CACHE.move_to_end(key)
        while len(_LOUDNESS_CACHE) > _LOUDNESS_CACHE_MAX:
            _LOUDNESS_CACHE.popitem(last=False)
    return result


def single_direct_audio_map(
    tokens: list[str], audio_stream_indices: Iterable[int] | None = None
) -> str | None:
    """Return a single explicit source audio map, or None when it is ambiguous."""
    indices = set(audio_stream_indices) if audio_stream_indices is not None else None
    audio_specs = []
    for idx, token in enumerate(tokens):
        low = token.lower()
        if low == "-map" and idx + 1 < len(tokens):
            spec = tokens[idx + 1].strip().removesuffix("?")
        elif low.startswith("-map="):
            spec = token[5:].strip().removesuffix("?")
        else:
            continue
        if re.fullmatch(r"0:a:\d+", spec):
            audio_specs.append(spec)
        elif re.fullmatch(r"0:[vVsdt](?::\d+)?", spec):
            continue
        elif (absolute := re.fullmatch(r"0:(\d+)", spec)) is not None and indices is not None:
            if int(absolute[1]) in indices:
                audio_specs.append(spec)
        else:
            return None
    return audio_specs[0] if len(audio_specs) == 1 else None


def _detect_audio_cmd_state(tokens: list[str]) -> dict[str, Any]:
    """Inspect FFmpeg argv tokens for audio codec(s), `-an`, and existing audio filters."""
    acodec = ""
    global_codec = ""
    has_an = False
    has_ac = False
    has_ba = False
    af_idx: int | None = None
    fc_idx: int | None = None
    acodec_indices: list[int] = []
    audio_copy_flags: dict[str, int] = {}
    global_codec_idx: int | None = None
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
            # Broad codec options replace all earlier audio choices; indexed
            # options only replace an earlier choice for the same selector.
            selector = low.partition(":a:")[2]
            if not selector:
                audio_copy_flags.clear()
            if val == "copy":
                audio_copy_flags[selector] = idx
            else:
                audio_copy_flags.pop(selector, None)
        elif low in ("-c", "-codec") and nxt is not None:
            global_codec = nxt.strip().lower()
            global_codec_idx = idx
            audio_copy_flags.clear()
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

    global_applies_last = global_codec_idx is not None and (
        not acodec_indices or global_codec_idx > acodec_indices[-1]
    )
    eff_codec = global_codec if global_applies_last else acodec
    acodec_copy_indices = sorted(audio_copy_flags.values())
    is_copy = bool(acodec_copy_indices) or (global_applies_last and global_codec == "copy")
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
    audio_stream_indices: Iterable[int] | None = None,
) -> str | None:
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
    audio_stream_indices: Iterable[int] | None = None,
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
    audio_stream_indices: Iterable[int] | None = None,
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


# Let FFmpeg negotiate independently for each encoded stream. libopus accepts
# Vorbis channel order, but rejects layouts such as 5.1(side) and 3.0(back).
_OPUS_LAYOUTS = "aformat=channel_layouts=mono|stereo|3.0|quad|5.0|5.1|6.1|7.1"


def apply_loudnorm_to_ffmpeg_cmd(
    cmd: Any,
    stats: dict[str, Any] | None,
    *,
    force_reencode_audio: bool = False,
    fallback_codec: str = DEFAULT_NORM_CODEC,
    fallback_bitrate: str = DEFAULT_NORM_BITRATE,
    target_i: float | None = None,
    target_tp: float | None = None,
    target_lra: float | None = None,
    audio_stream_indices: Iterable[int] | None = None,
) -> tuple[Any, str | None]:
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

    if "libopus" in rewritten:
        ln_filter += "," + _OPUS_LAYOUTS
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
    channels: int | None = None


def parse_norm_args(args: str | None) -> tuple[NormOptions, list[str]]:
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
            if not -36.0 <= val <= -5.0:
                raise ValueError("Target integrated loudness (-i) must be between -36 and -5 LUFS.")
            opts.target_i = val
            i += 2
            continue
        if low in ("-tp", "--tp"):
            if nxt is None:
                raise ValueError(f"Missing value after {tok}.")
            val = float(nxt)
            if not -9.0 <= val <= 0.0:
                raise ValueError("True peak (-tp) must be between -9.0 and 0.0 dBTP.")
            opts.target_tp = val
            i += 2
            continue
        if low in ("-lra", "--lra"):
            if nxt is None:
                raise ValueError(f"Missing value after {tok}.")
            val = float(nxt)
            if not 1.0 <= val <= 20.0:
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
    *,
    track_stats: list[dict[str, Any] | None] | None = None,
    subtitle_streams: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Build FFmpeg argv for fast `-c:v copy` + 2-pass linear `loudnorm` audio remux."""
    is_opus = str(opts.codec or "").strip().lower() in _OPUS_FAMILY_CODECS

    def make_filter(measured: dict[str, Any] | None) -> str:
        if measured is None:
            return _OPUS_LAYOUTS if is_opus else ""
        filt = build_loudnorm_filter(
            measured,
            target_i=opts.target_i,
            target_tp=opts.target_tp,
            target_lra=opts.target_lra,
            linear=True,
        )
        channel_filter = _norm_channel_filter(opts.channels)
        if channel_filter:
            filt = f"{channel_filter},{filt}"
        return f"{filt},{_OPUS_LAYOUTS}" if is_opus else filt

    filters: list[str] = []
    if track_stats is None:
        filters.extend(["-af", make_filter(stats)])
    else:
        for index, measured in enumerate(track_stats):
            filt = make_filter(measured)
            if filt:
                filters.extend([f"-filter:a:{index}", filt])

    subtitle_codecs = ["-c:s", "copy"]
    is_mkv = str(out_path).lower().endswith(".mkv")
    if is_mkv:
        for index, stream in enumerate(subtitle_streams or []):
            if str(stream.get("codec_name") or "").lower() == "mov_text":
                # Matroska cannot copy MP4 timed text. Convert that track only.
                subtitle_codecs.extend([f"-c:s:{index}", "ass"])

    argv: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if is_http_url(src_path):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend([
        "-i", str(src_path),
        "-map", "0:v?",
        "-map", "0:a",
        "-map", "0:s?",
        *(["-map", "0:t?", "-c:t", "copy"] if is_mkv else []),
        "-c:v", "copy",
        *subtitle_codecs,
        *filters,
        "-c:a", opts.codec,
    ])
    if opts.channels:
        argv.extend(["-ac", str(int(opts.channels))])
    if is_opus and (not opts.channels or int(opts.channels) > 2):
        argv.extend(["-mapping_family", "1"])
    if opts.codec != "flac" and opts.bitrate:
        argv.extend(["-b:a", str(opts.bitrate)])
    if str(out_path).lower().endswith(".mp4"):
        argv.extend(["-movflags", "+faststart"])
    argv.append(str(out_path))
    return argv


async def normalize_audio_remux(
    src_path: str,
    work_dir: str,
    opts: NormOptions | None = None,
    *,
    output_name: str | None = None,
    on_status: Callable[[str], Any] | None = None,
    timeout: float = 600.0,
) -> tuple[str, dict[str, Any]]:
    """Run 2-pass EBU R128 loudness normalization with stream-copied video into `work_dir`."""
    from bot.workers.encoders.encode import apply_ffmpeg_nice_args

    eff_opts = opts or NormOptions()
    await file_io(os.makedirs, work_dir, exist_ok=True)

    meta = await probe_media_details(src_path)
    if not meta.get("has_audio"):
        raise ValueError("Input video has no audio stream to normalize.")

    if on_status:
        res = on_status("Pass 1/2: Analyzing EBU R128 loudness…")
        if hasattr(res, "__await__"):
            await res

    async with get_media_tool_semaphore():
        track_count = len(meta.get("audio_streams") or meta.get("audio_tracks") or []) or 1
        analysis_budget = min(timeout, 240.0)
        deadline = time.monotonic() + analysis_budget
        track_stats: list[dict[str, Any] | None] = [None] * track_count
        for index in range(track_count):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            track_stats[index] = await analyze_loudness(
                src_path,
                target_i=eff_opts.target_i,
                target_tp=eff_opts.target_tp,
                target_lra=eff_opts.target_lra,
                timeout=remaining if track_count > 1 else analysis_budget,
                **({"audio_stream": index} if track_count > 1 else {}),
                **({"channels": eff_opts.channels} if eff_opts.channels else {}),
            )
        stats = next((item for item in track_stats if item is not None), None)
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

        argv = build_standalone_norm_argv(
            src_path, out_path, stats, eff_opts,
            track_stats=track_stats if track_count > 1 else None,
            subtitle_streams=meta.get("subtitle_streams") or meta.get("subtitle_tracks"),
        )
        argv = apply_ffmpeg_nice_args(argv)
        rc, _, err_txt = await run_subprocess_exec(argv, timeout=timeout)
        if rc != 0 or not await file_io(os.path.isfile, out_path) or await file_io(os.path.getsize, out_path) <= 0:
            raise RuntimeError(
                f"FFmpeg loudnorm Pass-2 failed (rc={rc}): {(err_txt or '').strip()[-300:]}"
            )

    if track_count > 1:
        first_measured = next(index for index, item in enumerate(track_stats) if item is not None)
        stats = {
            **stats,
            "measured_track": first_measured + 1,
            "normalized_track_count": sum(item is not None for item in track_stats),
            "audio_track_count": track_count,
        }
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
    track = stats.get("measured_track")
    measured_label = f"Measured (track {track})" if track else "Measured"
    track_count = stats.get("audio_track_count", 1)
    track_line = ""
    if track_count > 1:
        normalized = stats["normalized_track_count"]
        track_line = f"• <b>Audio tracks normalized:</b> {normalized}/{track_count}\n"
    return (
        f"<b>🔊 EBU R128 2-Pass Normalized</b>\n"
        f"<code>{safe_name}</code>\n"
        f"• <b>{measured_label}:</b> <code>{stats['input_i']:.1f} LUFS</code> | "
        f"<b>TP:</b> <code>{stats['input_tp']:.1f} dBTP</code> | "
        f"<b>LRA:</b> <code>{stats['input_lra']:.1f} LU</code>\n"
        f"• <b>Target:</b> <code>{opts.target_i:g} LUFS</code> / <code>{opts.target_tp:g} dBTP</code> "
        f"(linear 2-pass)\n"
        f"{track_line}"
        f"• <b>Audio:</b> <code>{html_escape(codec_lbl)}</code> | <b>Video:</b> <code>Copy</code>{sz_bit}"
    )


# ======================================================================
# Smart Audio Passthrough & Multi-Channel Surround Policy (`smart_audio`)
# ======================================================================

VALID_SMART_AUDIO_POLICIES = ("off", "copy_compact", "copy_and_surround")
_COMPACT_AUDIO_CODECS = frozenset({"opus", "libopus", "aac", "mp4a"})
_COMPACT_AUDIO_MAX_BPS = 144_000
_OPUS_FAMILY_CODECS = frozenset({"libopus", "opus"})


def normalize_smart_audio_policy(value: Any) -> str:
    """Normalize `smart_audio_policy` setting into `off`, `copy_compact`, or `copy_and_surround`."""
    if value is None or value is False:
        return "off"
    if value is True:
        return "copy_and_surround"
    low = str(value).strip().lower()
    if low in ("", "0", "false", "off", "no", "none"):
        return "off"
    if low in ("copy_compact", "copy", "compact", "passthrough", "smart"):
        return "copy_compact"
    if low in ("copy_and_surround", "surround", "on", "1", "true", "full", "all"):
        return "copy_and_surround"
    return "off"


def parse_smart_audio_flag(value: Any) -> str | None:
    """Strictly parse per-job `-sa` CLI flag (`off`, `copy`, `surround`)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "copy_and_surround" if value else "off"
    low = str(value).strip().lower()
    if not low:
        return None
    if low in ("off", "0", "false", "no", "none"):
        return "off"
    if low in ("copy", "compact", "copy_compact", "passthrough"):
        return "copy_compact"
    if low in ("surround", "copy_and_surround", "on", "full"):
        return "copy_and_surround"
    raise ValueError(
        f"Invalid -sa mode {value!r}. Use -sa off, -sa copy, or -sa surround."
    )


def _norm_audio_codec_name(raw: Any) -> str:
    low = str(raw or "").strip().lower()
    if low in ("libopus", "opus"):
        return "opus"
    if low in ("mp4a", "aac"):
        return "aac"
    return low


def _extract_audio_stream_bps(stream: dict[str, Any]) -> float:
    """Extract stream bitrate in bps from `bit_rate` or container `tags['BPS*']`."""
    for key in ("bit_rate", "bitrate_bps"):
        v = _parse_finite_float(stream.get(key))
        if v is not None and v > 0:
            return v
    tags = stream.get("tags")
    if isinstance(tags, dict):
        for tk, tv in tags.items():
            if str(tk or "").strip().upper() == "BPS" or str(tk or "").strip().upper().startswith("BPS-"):
                v = _parse_finite_float(tv)
                if v is not None and v > 0:
                    return v
    return 0.0


def _simple_implicit_audio_stream(tokens: list[str], streams: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Identify FFmpeg's auto-selected audio for a plain single-input command."""
    options = [str(token).lower().split("=", 1)[0] for token in tokens]
    if not streams or options.count("-i") != 1 or any(
        option in ("-map", "-filter_complex", "-filter_complex_script", "-lavfi", "-discard")
        or option.startswith("-discard:") for option in options
    ):
        return None
    # Use the same default-disposition / channel-count ordering already
    # verified for the target-size predictor. Explicit/complex paths retain
    # their existing stream handling.
    from bot.utils.target_size import _auto_audio_index

    return streams[_auto_audio_index(streams)]


def _resolve_mapped_audio_streams(
    tokens: list[str],
    profile: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Determine which input audio streams are mapped into the output in order."""
    if not isinstance(profile, dict):
        return []
    raw_streams = profile.get("audio_streams") or profile.get("audio_tracks") or []
    streams = [s for s in raw_streams if isinstance(s, dict)]
    if not streams:
        return []

    by_abs: dict[int, dict[str, Any]] = {}
    for pos, st in enumerate(streams):
        abs_i = st.get("index")
        if abs_i is not None and not isinstance(abs_i, bool):
            try:
                by_abs[int(abs_i)] = st
                continue
            except (TypeError, ValueError):
                pass
        by_abs[pos] = st

    map_specs: list[str] = []
    for idx, tok in enumerate(tokens):
        low = str(tok).strip().lower()
        if low == "-map" and idx + 1 < len(tokens):
            map_specs.append(str(tokens[idx + 1]).strip())
        elif low.startswith("-map="):
            map_specs.append(str(tok).split("=", 1)[1].strip())

    if not map_specs:
        automatic = _simple_implicit_audio_stream(tokens, streams)
        return [automatic] if automatic is not None else streams[:1]

    selected: list[dict[str, Any]] = []
    for spec in map_specs:
        clean = spec.rstrip("?").strip()
        low = clean.lower()
        if low in ("-0", "-0:a"):
            selected.clear()
            continue
        m_neg_rel = re.fullmatch(r"-0:a:(\d+)", low)
        if m_neg_rel:
            r_idx = int(m_neg_rel.group(1))
            if 0 <= r_idx < len(streams):
                target_st = streams[r_idx]
                selected = [s for s in selected if s is not target_st]
            continue
        m_neg_abs = re.fullmatch(r"-0:(\d+)", low)
        if m_neg_abs:
            a_idx = int(m_neg_abs.group(1))
            if a_idx in by_abs:
                target_st = by_abs[a_idx]
                selected = [s for s in selected if s is not target_st]
            continue
        if low.startswith("-"):
            # Negative non-audio selectors (-0:s:0, -0:v:0, -0:d:0, -0:t:0, etc.) never drop audio
            continue
        if low == "0" or low == "0:a":
            selected.extend(streams)
            continue
        m_rel = re.fullmatch(r"0:a:(\d+)", low)
        if m_rel:
            r_idx = int(m_rel.group(1))
            if 0 <= r_idx < len(streams):
                selected.append(streams[r_idx])
            continue
        m_abs = re.fullmatch(r"0:(\d+)", low)
        if m_abs:
            a_idx = int(m_abs.group(1))
            if a_idx in by_abs:
                selected.append(by_abs[a_idx])
    return selected


def output_needs_audio(cmd, profile):
    from bot.workers.encoders.encode import _cmd_tokens

    tokens = list(_cmd_tokens(cmd))
    low_tokens = [str(t).strip().lower() for t in tokens]
    if "-an" in low_tokens:
        return False
    if not any(t == "-map" or t.startswith("-map=") for t in low_tokens):
        return bool(profile.get("has_audio") or profile.get("audio_streams"))
    if _resolve_mapped_audio_streams(tokens, profile):
        return True
    indices = [s["index"] for s in profile.get("audio_streams", []) if "index" in s]
    for i, flag in enumerate(low_tokens):
        if flag in ("-filter_complex", "-lavfi") and i + 1 < len(tokens):
            if _find_audio_fc_pad(tokens[i + 1], audio_stream_indices=indices):
                return True
        elif flag.startswith(("-filter_complex=", "-lavfi=")):
            val = str(tokens[i]).split("=", 1)[1]
            if _find_audio_fc_pad(val, audio_stream_indices=indices):
                return True
    return False


def apply_smart_audio_policy(
    cmd: Any,
    profile: dict[str, Any] | None,
    policy: str = "off",
    *,
    norm_active: bool = False,
) -> tuple[Any, str | None]:
    """Rewrite mapped audio streams before encode (`~0 MB` RAM) according to `smart_audio_policy`.

    - `copy_compact`: stream-copy compact stereo `opus`/`aac` tracks (`<= 144 kbps`) when
      normalization and audio filters are inactive.
    - `copy_and_surround`: also handles multi-channel (`channels > 2`) tracks by keeping
      explicit stereo `-ac:a:<rel> 2` downmix when template targets stereo, or injecting
      `-b:a:<rel> 224k` (and `-mapping_family:a:<rel> 1` for Opus) when surround is kept.
    """
    eff_policy = normalize_smart_audio_policy(policy)
    if eff_policy == "off" or norm_active or not cmd or not isinstance(profile, dict):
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

    tokens = list(_cmd_tokens(cmd))
    ff_idx = _find_ffmpeg_token_index(tokens)
    if not tokens or ff_idx is None:
        return cmd, None

    state = _detect_audio_cmd_state(tokens)
    if state["has_an"] or state["af_idx"] is not None:
        return cmd, None

    audio_streams = profile.get("audio_streams") or profile.get("audio_tracks") or []
    aud_abs_indices = [
        int(st["index"])
        for st in audio_streams
        if isinstance(st, dict) and st.get("index") is not None and not isinstance(st.get("index"), bool)
    ]
    if state["fc_idx"] is not None and state["fc_idx"] + 1 < len(tokens):
        fc_val = str(tokens[state["fc_idx"] + 1])
        if _find_audio_fc_pad(fc_val, audio_stream_indices=aud_abs_indices) is not None:
            return cmd, None

    mapped = _resolve_mapped_audio_streams(tokens, profile)
    if not mapped:
        return cmd, None

    # Parse per-stream & global audio flags already on `tokens`
    global_acodec = ""
    global_ac_val: int | None = None
    global_mapping_family = False
    per_codec: dict[int, str] = {}
    per_ba: set[int] = set()
    per_ac: dict[int, int] = {}
    per_mf: set[int] = set()
    per_af: set[int] = set()

    for idx in range(ff_idx + 1, len(tokens)):
        low = str(tokens[idx]).strip().lower()
        nxt = str(tokens[idx + 1]).strip().lower() if idx + 1 < len(tokens) else ""
        if low in ("-c:a", "-codec:a", "-acodec") and nxt or low in ("-c", "-codec") and nxt and not global_acodec:
            global_acodec = nxt
        elif any(low.startswith(p) for p in ("-c:a=", "-codec:a=", "-acodec=")):
            global_acodec = low.split("=", 1)[1].strip()
        elif (low.startswith("-c:a:") or low.startswith("-codec:a:")) and nxt:
            try:
                per_codec[int(low.rsplit(":", 1)[-1])] = nxt
            except ValueError:
                pass
        elif low == "-ac" and nxt:
            try:
                global_ac_val = int(nxt)
            except ValueError:
                pass
        elif low.startswith("-ac:a:") and nxt:
            try:
                per_ac[int(low.rsplit(":", 1)[-1])] = int(nxt)
            except ValueError:
                pass
        elif low.startswith("-b:a:") and nxt:
            try:
                per_ba.add(int(low.rsplit(":", 1)[-1]))
            except ValueError:
                pass
        elif low == "-mapping_family" and nxt:
            global_mapping_family = True
        elif low.startswith("-mapping_family:a:") and nxt:
            try:
                per_mf.add(int(low.rsplit(":", 1)[-1]))
            except ValueError:
                pass
        elif low.startswith(("-filter:a:", "-af:")) and nxt:
            try:
                per_af.add(int(low.rsplit(":", 1)[-1].split("=", 1)[0]))
            except ValueError:
                pass

    copied_rel: list[int] = []
    downmix_rel: list[int] = []
    surround_rel: list[tuple[int, bool, bool]] = []  # (rel_idx, needs_opus_mf, needs_opus_aformat)

    for rel_i, st in enumerate(mapped):
        eff_out_codec = (per_codec.get(rel_i) or global_acodec or "").lower()
        if eff_out_codec == "copy":
            continue

        src_codec = _norm_audio_codec_name(st.get("codec") or st.get("codec_name") or "")
        raw_ch = st.get("channels")
        try:
            channels = int(float(raw_ch)) if raw_ch not in (None, "", "N/A") and not isinstance(raw_ch, bool) else 0
        except (TypeError, ValueError):
            channels = 0
        bps = _extract_audio_stream_bps(st)

        if (
            rel_i not in per_codec
            and rel_i not in per_af
            and src_codec in _COMPACT_AUDIO_CODECS
            and 1 <= channels <= 2
            and 0 < bps <= _COMPACT_AUDIO_MAX_BPS
        ):
            copied_rel.append(rel_i)
            continue

        if channels > 2:
            target_ac = per_ac.get(rel_i, global_ac_val)
            if target_ac is not None and target_ac <= 2:
                if eff_policy == "copy_and_surround" and rel_i not in per_ac:
                    downmix_rel.append(rel_i)
            else:
                needs_mf = (
                    eff_out_codec in _OPUS_FAMILY_CODECS
                    and not global_mapping_family
                    and rel_i not in per_mf
                )
                needs_aformat = (
                    eff_out_codec in _OPUS_FAMILY_CODECS
                    and rel_i not in per_af
                )
                if eff_policy == "copy_and_surround" and (rel_i not in per_ba or needs_mf or needs_aformat):
                    surround_rel.append((rel_i, needs_mf, needs_aformat))
                elif needs_mf or needs_aformat:
                    surround_rel.append((rel_i, needs_mf, needs_aformat))

    if not copied_rel and not downmix_rel and not surround_rel:
        return cmd, None

    all_mapped_copied = (
        len(copied_rel) == len(mapped)
        and not downmix_rel
        and not surround_rel
        and not per_codec
    )

    out_pos = _find_ffmpeg_output_pos(tokens)
    note_parts: list[str] = []

    if all_mapped_copied:
        # Cleanly rewrite global audio options -> `-c:a copy` so no dangling `-b:a`/`-ac` remain
        rebuilt: list[str] = []
        replaced_ca = False
        idx = 0
        while idx < len(tokens):
            low = str(tokens[idx]).strip().lower()
            has_next = idx + 1 < len(tokens)
            if idx < out_pos and low in ("-c:a", "-codec:a", "-acodec") and has_next:
                if not replaced_ca:
                    rebuilt.extend([tokens[idx], "copy"])
                    replaced_ca = True
                idx += 2
                continue
            if idx < out_pos and re.fullmatch(
                r"-(?:b:a|ab|vbr|ac|ar|mapping_family|compression_level|application|q:a|profile:a)(?::a)?(?::[0-9]+)?", low
            ) and has_next:
                idx += 2
                continue
            if idx == out_pos and not replaced_ca:
                rebuilt.extend(["-c:a", "copy"])
                replaced_ca = True
            rebuilt.append(tokens[idx])
            idx += 1
        if not replaced_ca:
            rebuilt.extend(["-c:a", "copy"])
        tokens = rebuilt
        codecs_lbl = "+".join(
            sorted({_norm_audio_codec_name(s.get("codec") or s.get("codec_name") or "") for s in mapped})
        )
        note_parts.append(f"copy({codecs_lbl or 'compact'})")
    else:
        # Scope global audio encoder options to tracks that are actually encoded.
        if copied_rel:
            scoped = []
            idx = 0
            while idx < out_pos:
                flag = str(tokens[idx]).lower()
                match = re.fullmatch(
                    r"-(b:a|ab|vbr|ac|ar|mapping_family|compression_level|application|q:a|profile:a)(?::a)?(?::([0-9]+))?",
                    flag,
                )
                if not match or idx+1 >= out_pos:
                    scoped.append(tokens[idx])
                    idx += 1
                    continue
                base, index = match.groups()
                if index is None:
                    base = "b:a" if base == "ab" else base
                    prefix = "-" + base + ("" if base.endswith(":a") else ":a")
                    for n in range(len(mapped)):
                        if n in copied_rel or (
                            base == "b:a"
                            and eff_policy == "copy_and_surround"
                            and (n in per_ba or any(i == n for i, _, _ in surround_rel))
                        ):
                            continue
                        if base != "ac" or n not in downmix_rel:
                            scoped.extend([f"{prefix}:{n}", tokens[idx + 1]])
                elif int(index) not in copied_rel:
                    scoped.extend(tokens[idx:idx+2])
                idx += 2
            tokens = scoped + tokens[out_pos:]
            out_pos = len(scoped)
        inject_args: list[str] = []
        for rel_i in copied_rel:
            inject_args.extend([f"-c:a:{rel_i}", "copy"])
        for rel_i in downmix_rel:
            inject_args.extend([f"-ac:a:{rel_i}", "2"])
        for rel_i, needs_mf, needs_aformat in surround_rel:
            if eff_policy == "copy_and_surround" and rel_i not in per_ba:
                inject_args.extend([f"-b:a:{rel_i}", "224k"])
            if needs_mf:
                inject_args.extend([f"-mapping_family:a:{rel_i}", "1"])
            if needs_aformat:
                inject_args.extend([f"-filter:a:{rel_i}", _OPUS_LAYOUTS])
        tokens = tokens[:out_pos] + inject_args + tokens[out_pos:]
        if copied_rel:
            note_parts.append(f"copy:{','.join(str(i) for i in copied_rel)}")
        if downmix_rel:
            note_parts.append(f"downmix2ch:{','.join(str(i) for i in downmix_rel)}")
        if surround_rel:
            note_parts.append(f"surround224k:{','.join(str(i) for i, _, _ in surround_rel)}")

    summary = ", ".join(note_parts)
    LOGS.info(f"[smart_audio] ({eff_policy}) applied: {summary}")
    out_cmd = tokens if is_list else " ".join(shlex.quote(str(t)) for t in tokens)
    return out_cmd, f"Audio: {summary}"


VALID_SMART_AUDIO_MODES = ("off", "auto", "opus", "aac")
_LOSSLESS_OR_BLOATED_AUDIO_CODECS = frozenset({"flac", "truehd", "dts", "dca"})
_AUDIO_TRANSCODE_PAIR_FLAGS = frozenset(
    {
        "-c:a",
        "-codec:a",
        "-acodec",
        "-b:a",
        "-ab",
        "-ac",
        "-ar",
        "-q:a",
        "-vbr",
        "-mapping_family",
        "-compression_level",
        "-application",
        "-profile:a",
    }
)


def _stream_kbps_and_channels(stream: dict[str, Any]) -> tuple[str, float, int]:
    codec = _norm_audio_codec_name(
        stream.get("codec") or stream.get("codec_name") or ""
    )
    raw_bps = stream.get("bitrate_bps")
    if raw_bps is None:
        raw_bps = stream.get("bit_rate")
    if raw_bps is None and isinstance(stream.get("tags"), dict):
        for tk, tv in stream["tags"].items():
            tk_u = str(tk).upper()
            if tk_u == "BPS" or tk_u.startswith("BPS-"):
                raw_bps = tv
                break
    kbps = 0.0
    if raw_bps is not None:
        try:
            bps_val = float(str(raw_bps).strip())
            if math.isfinite(bps_val) and bps_val > 0:
                kbps = bps_val / 1000.0 if bps_val > 2000 else bps_val
        except (ValueError, TypeError):
            kbps = 0.0
    raw_ch = stream.get("channels")
    try:
        ch = int(raw_ch) if raw_ch is not None and not isinstance(raw_ch, bool) else 2
    except (ValueError, TypeError):
        ch = 2
    return codec, kbps, max(1, ch)


def optimize_audio_args(
    cmd_args: Any,
    audio_streams: list[dict[str, Any]] | None,
    mode: str = "off",
    *,
    explicit_audio_override: bool = False,
) -> tuple[list[str], str | None]:
    """Optimize FFmpeg audio args based on probed primary audio stream (`smart_audio_mode`).

    - `auto`: stream-copy already efficient Opus (<=128k stereo / <=192k 5.1) or AAC
      (<=160k stereo / <=256k 5.1); transcode lossless/bloated audio (FLAC/TrueHD/DTS/PCM/AC3>384k)
      to `libopus` (96k stereo / 192k 5.1).
    - `opus`: transcode lossless/bloated audio to `libopus` (96k stereo / 192k 5.1).
    - `aac`: transcode lossless/bloated audio to `aac` (128k stereo / 256k 5.1).
    """
    from bot.workers.encoders.encode import _cmd_tokens, _find_ffmpeg_output_pos

    tokens = [str(t) for t in (cmd_args if isinstance(cmd_args, (list, tuple)) else _cmd_tokens(cmd_args))]
    eff_mode = str(mode or "off").strip().lower()
    if (
        eff_mode == "off"
        or eff_mode not in VALID_SMART_AUDIO_MODES
        or explicit_audio_override
        or not tokens
        or not audio_streams
    ):
        return tokens, None

    low_tokens = [t.strip().lower() for t in tokens]
    if "-an" in low_tokens or "-af" in low_tokens or "-filter:a" in low_tokens:
        return tokens, None
    for idx_t, tok_t in enumerate(low_tokens):
        if tok_t in ("-filter_complex", "-lavfi") and idx_t + 1 < len(tokens):
            if _find_audio_fc_pad(str(tokens[idx_t + 1])) is not None:
                return tokens, None

    streams = [s for s in audio_streams if isinstance(s, dict)]
    if not streams:
        return tokens, None
    if any(x.startswith(("-c:a:", "-codec:a:", "-b:a:", "-filter:a:", "-af:")) for x in low_tokens):
        return tokens, None
    mapped = _resolve_mapped_audio_streams(tokens, {"audio_streams": streams})
    if low_tokens.count("-i") != 1:
        # Keep the legacy multi-input policy when only one profile was supplied.
        mapped = streams[:1] if len(streams) == 1 else []
    if not mapped:
        return tokens, None
    if len(mapped) > 1:
        # Only override a selected bloated stereo track, preserving all other mappings.
        pos = _find_ffmpeg_output_pos(tokens)
        if pos >= len(tokens):
            return tokens, None
        extra = []
        for i, track in enumerate(mapped):
            codec, rate, channels = _stream_kbps_and_channels(track)
            if channels != 2 or not (rate > 256 or codec.startswith("pcm_") or codec == "flac"):
                continue
            aac = eff_mode == "aac" or (eff_mode == "auto" and tokens[pos].lower().endswith((".mp4", ".mov", ".m4v")))
            extra.extend([f"-c:a:{i}", "aac" if aac else "libopus", f"-b:a:{i}", "128k" if aac else "96k"])
        if not extra:
            return tokens, None
        return tokens[:pos] + extra + tokens[pos:], f"Smart Audio: capped {len(extra)//4} stereo tracks"
    primary = mapped[0]

    codec, kbps, channels = _stream_kbps_and_channels(primary)
    is_surround = channels >= 5

    # Determine target action
    replacement: list[str] | None = None
    note: str | None = None

    is_efficient_opus = codec in ("opus", "libopus") and kbps > 0 and (
        kbps <= (192.0 if is_surround else 128.0)
    )
    is_efficient_aac = codec == "aac" and kbps > 0 and (
        kbps <= (256.0 if is_surround else 160.0)
    )
    is_bloated = (
        codec in _LOSSLESS_OR_BLOATED_AUDIO_CODECS
        or codec.startswith("pcm_")
        or (channels == 2 and kbps > 256.0)
        or (codec in ("ac3", "eac3") and kbps > 384.0)
    )

    if eff_mode == "auto" and (is_efficient_opus or is_efficient_aac):
        replacement = ["-c:a", "copy"]
        note = f"Smart Audio: copy ({codec} {int(round(kbps))}k)"
    elif is_bloated:
        if eff_mode in ("auto", "opus"):
            br = "192k" if is_surround else "96k"
            replacement = ["-c:a", "libopus", "-b:a", br]
            if is_surround:
                replacement.extend(["-mapping_family", "1"])
            note = f"Smart Audio: {codec} -> libopus {br}"
        elif eff_mode == "aac":
            br = "256k" if is_surround else "128k"
            replacement = ["-c:a", "aac", "-b:a", br]
            note = f"Smart Audio: {codec} -> aac {br}"

    if replacement is None:
        return tokens, None

    out_pos = _find_ffmpeg_output_pos(tokens)
    if out_pos is None or out_pos <= 0:
        out_pos = len(tokens) - 1 if len(tokens) > 1 else len(tokens)

    last_in_end = 0
    for idx_in, tok_in in enumerate(tokens):
        if tok_in.strip().lower() == "-i" and idx_in + 1 < len(tokens):
            last_in_end = idx_in + 2

    cleaned: list[str] = []
    idx = 0
    while idx < out_pos:
        low = tokens[idx].strip().lower()
        is_stream_audio_flag = (
            idx >= last_in_end
            and (
                low in _AUDIO_TRANSCODE_PAIR_FLAGS
                or low.startswith(("-c:a:", "-codec:a:", "-b:a:", "-q:a:", "-profile:a:", "-mapping_family:a:"))
            )
        )
        if is_stream_audio_flag and idx + 1 < out_pos:
            idx += 2
            continue
        cleaned.append(tokens[idx])
        idx += 1

    rewritten = cleaned + replacement + tokens[out_pos:]
    if "libopus" in replacement:
        rewritten = list(inject_af_filter(rewritten, _OPUS_LAYOUTS))
    return rewritten, note
