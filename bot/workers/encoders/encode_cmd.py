"""FFmpeg command/template sanitization, cgroup & low-memory tuning, progress injection, and nice/ionice wrappers."""

from __future__ import annotations

import math
import os
import re
import shlex
from typing import Any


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



def _cmd_tokens(cmd: Any) -> list[str]:
    if isinstance(cmd, (list, tuple)):
        return [str(x) for x in cmd]
    cleaned = sanitize_ffmpeg_template(cmd)
    try:
        return shlex.split(cleaned, posix=True)
    except ValueError:
        return cleaned.split()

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


def build_oom_hevc_command(cmd, *, memory_limit_bytes=None):
    """Translate a single SVT output while retaining stream maps and filters."""
    if isinstance(cmd, str) and _has_unquoted_shell_ops(cmd):
        return None
    argv = _cmd_tokens(cmd)
    last_in_end = 0
    for j, tok in enumerate(argv[:-1]):
        if str(tok).lower() == "-i":
            last_in_end = j + 2
    codecs = [
        i for i, v in enumerate(argv[:-1])
        if i >= last_in_end
        and (
            str(v).lower() in ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0")
            or (str(v).lower().startswith(("-c:v:", "-codec:v:")) and str(argv[i + 1]).lower() != "copy")
        )
    ]
    ff_idx = _find_ffmpeg_token_index(argv)
    if len(codecs) != 1 or argv[codecs[0] + 1].lower() != "libsvtav1" or ff_idx is None:
        return None
    if memory_limit_bytes is None:
        try:
            from bot.utils.telemetry import read_container_memory

            mem = read_container_memory(require_explicit_limit=True)
            memory_limit_bytes = mem.get("effective_limit_bytes") or mem.get("limit_bytes")
        except Exception:
            memory_limit_bytes = None
    ultra_low = bool(
        isinstance(memory_limit_bytes, (int, float)) and 0 < memory_limit_bytes <= (1024**3)
    )
    pix_fmt = "yuv420p" if ultra_low else "yuv420p10le"
    x265_params = (
        "pools=1:frame-threads=1:rc-lookahead=10"
        if ultra_low
        else "pools=1:frame-threads=1:rc-lookahead=12"
    )
    result = []
    skip = {"-svtav1-params", "-preset", "-crf", "-pix_fmt", "-profile:v", "-tier", "-level:v",
            "-qp", "-b:v", "-tile_columns", "-tile_rows", "-la_depth", "-sc_detection", "-hielevel"}
    i = 0
    while i < len(argv):
        if i == codecs[0]:
            result.extend(["-threads", "2", "-c:v", "libx265", "-preset", "fast", "-crf", "28", "-pix_fmt",
                           pix_fmt, "-x265-params", x265_params])
            i += 2
        elif argv[i].lower() in skip:
            i += 2
        else:
            result.append(argv[i])
            if ultra_low and i == ff_idx:
                result.extend(["-threads:v", "2", "-filter_threads", "1", "-filter_complex_threads", "1"])
            i += 1
    return shlex.join(result) if isinstance(cmd, str) else result


def bound_svtav1_probe_params(params: str = "") -> str:
    """Cap disposable/retry SVT allocation without raising explicit lookahead."""
    keep = []
    lookahead = 8
    for part in params.split(":"):
        k, _, v = part.partition("=")
        if k.lower() == "lookahead" and v.isdecimal():
            lookahead = min(lookahead, int(v))
        elif part and k.lower() not in ("lp", "lookahead"):
            keep.append(part)
    return ":".join([*keep, "lp=1", f"lookahead={lookahead}"])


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
    ff_idx = _find_ffmpeg_token_index(tokens)
    if ff_idx is None:
        return cmd, False, ""

    rewritten: list[str] = []
    i = 0
    first_in_idx = next((j for j, tok in enumerate(tokens[:-1]) if tok.lower() == "-i"), None)
    last_in_end = max((j + 2 for j, tok in enumerate(tokens[:-1]) if tok.lower() == "-i"), default=0)
    seen_first_input_video_threads = False
    seen_output_threads = False
    first_specific_output_pos = None
    seen_filter_options: set[str] = set()
    has_x265_params = False
    has_output_x264_lookahead = False
    target_vcodec = ""

    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if low in ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") and nxt is not None:
            target_vcodec = nxt.lower()
            rewritten.extend([tok, nxt])
            i += 2
            continue
        if any(low.startswith(p) for p in ("-c:v=", "-codec:v=", "-vcodec=", "-c:v:0=", "-codec:v:0=")):
            target_vcodec = low.split("=", 1)[1].strip()
            rewritten.append(tok)
            i += 1
            continue
        if (low == "-threads" or low.startswith("-threads:")) and nxt is not None:
            if first_in_idx is not None and i < first_in_idx and low in ("-threads", "-threads:v"):
                seen_first_input_video_threads = True
            if i >= last_in_end:
                if low == "-threads":
                    seen_output_threads = True
                elif first_specific_output_pos is None:
                    first_specific_output_pos = len(rewritten)
            try:
                cur_t = int(nxt)
                new_t = str(cur_t) if 1 <= cur_t <= 2 else "2"
            except ValueError:
                new_t = "2"
            rewritten.extend([tok, new_t])
            i += 2
            continue
        if low in ("-filter_threads", "-filter_complex_threads") and nxt is not None:
            seen_filter_options.add(low)
            rewritten.extend([tok, "1"])
            i += 2
            continue
        if (low in ("-rc-lookahead", "-lookahead") or low.startswith("-rc-lookahead:")) and nxt is not None:
            if i >= last_in_end and low.startswith("-rc-lookahead"):
                has_output_x264_lookahead = True
            try:
                cur_la = int(nxt)
                # Negative libx264 lookahead is auto rather than a small cap.
                rewritten.extend([tok, str(min(cur_la, 8)) if cur_la >= 0 else "8"])
            except ValueError:
                rewritten.extend([tok, "8"])
            i += 2
            continue
        if low in ("-x264-params", "-x264opts") and nxt is not None and i >= last_in_end:
            parts = []
            for part in nxt.split(":"):
                key, _, value = part.partition("=")
                normalized = key.strip().lower().replace("_", "-")
                if normalized == "rc-lookahead":
                    has_output_x264_lookahead = True
                    try:
                        explicit = int(value.strip())
                        value = str(min(explicit, 8)) if explicit >= 0 else "8"
                    except ValueError:
                        value = "8"
                    part = f"{key.strip()}={value}"
                elif normalized in ("threads", "lookahead-threads"):
                    # The private x264 dictionary overrides FFmpeg's -threads;
                    # zero for these options requests auto rather than no work.
                    cap = 2 if normalized == "threads" else 1
                    try:
                        explicit = int(value.strip())
                        value = str(min(explicit, cap)) if explicit > 0 else str(cap)
                    except ValueError:
                        value = str(cap)
                    part = f"{key.strip()}={value}"
                parts.append(part)
            rewritten.extend([tok, ":".join(parts)])
            i += 2
            continue
        if low == "-x265-params" and nxt is not None:
            has_x265_params = True
            cur_map = {
                p.split("=", 1)[0].strip().lower(): p.split("=", 1)[1].strip()
                for p in nxt.split(":")
                if "=" in p
            }
            # Zero means disabled lookahead, not auto as with thread counts.
            # OOM recovery must never increase a valid smaller lookahead.
            lookahead = 10
            try:
                explicit = int(cur_map.get("rc-lookahead", "10"))
                if explicit >= 0:
                    lookahead = min(lookahead, explicit)
            except ValueError:
                pass
            if (
                cur_map.get("pools") == "1"
                and "numa-pools" not in cur_map
                and cur_map.get("frame-threads") == "1"
                and cur_map.get("rc-lookahead") == str(lookahead)
            ):
                new_params = nxt
            else:
                parts = [
                    p for p in nxt.split(":")
                    if p and p.partition("=")[0].strip().lower() not in ("pools", "numa-pools", "frame-threads", "rc-lookahead")
                ]
                parts.extend(["pools=1", "frame-threads=1", f"rc-lookahead={lookahead}"])
                new_params = ":".join(parts)
            rewritten.extend([tok, new_params])
            i += 2
            continue
        rewritten.append(tok)
        i += 1

    inject: list[str] = []
    # The decoder flag before -i doesn't cap the output encoder; the
    # generic output fallback must precede any specific stream overrides.
    if not seen_output_threads and first_specific_output_pos is None:
        inject.extend(["-threads", "2"])
    for option in ("-filter_threads", "-filter_complex_threads"):
        if option not in seen_filter_options:
            inject.extend([option, "1"])
    # x264 otherwise uses preset-dependent automatic lookahead (often 40).
    # Its private parameter dictionaries can override the FFmpeg flag.
    if target_vcodec in ("libx264", "libx264rgb") and not has_output_x264_lookahead:
        inject.extend(["-rc-lookahead", "8"])
    if target_vcodec == "libsvtav1":
        positions = [j for j, arg in enumerate(rewritten[:-1]) if str(arg).lower() == "-svtav1-params"]
        if not positions:
            inject.extend(["-svtav1-params", bound_svtav1_probe_params()])
        for j in positions:
            rewritten[j + 1] = bound_svtav1_probe_params(rewritten[j + 1])
    if "x265" in target_vcodec and not has_x265_params:
        inject.extend(["-x265-params", "pools=1:frame-threads=1:rc-lookahead=10"])

    if inject:
        out_pos = _find_ffmpeg_output_pos(rewritten)
        rewritten = rewritten[:out_pos] + inject + rewritten[out_pos:]

    if not seen_output_threads and first_specific_output_pos is not None:
        rewritten[first_specific_output_pos:first_specific_output_pos] = ["-threads", "2"]

    # OOM retry needs an input decoder budget as well as the output budget,
    # even when automatic cgroup tuning was off. Insert before specific
    # input flags so a smaller user's explicit setting still takes priority.
    if first_in_idx is not None and not seen_first_input_video_threads and target_vcodec != "copy":
        rewritten[ff_idx + 1:ff_idx + 1] = ["-threads:v", "2"]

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


def _cap_colon_param_ints(
    existing: str, caps: dict[str, int], *, zero_valid: tuple[str, ...] = (),
    normalize_underscores: bool = False,
) -> tuple[str, list[str]]:
    """Cap integer parameters; keep explicit zero only where it disables work."""
    parts = [p.strip() for p in str(existing or "").split(":") if p.strip()]
    changed: list[str] = []
    out_parts: list[str] = []
    for p in parts:
        if "=" in p:
            k, v = p.split("=", 1)
            k_low = k.strip().lower()
            if normalize_underscores:
                k_low = k_low.replace("_", "-")
            if k_low in caps:
                try:
                    iv = int(v.strip())
                    cap_v = caps[k_low]
                    if iv < 0 or (iv == 0 and k_low not in zero_valid) or iv > cap_v:
                        new_pair = f"{k.strip()}={cap_v}"
                        out_parts.append(new_pair)
                        changed.append(new_pair)
                        continue
                except ValueError:
                    pass
        out_parts.append(p)
    return ":".join(out_parts), changed


def _cap_x265_pool_params(existing: str, cap: int) -> tuple[str, list[str]]:
    """Bound x265 NUMA pool syntax, including the documented alias and auto values."""
    parts = [p.strip() for p in str(existing or "").split(":") if p.strip()]
    changed: list[str] = []
    for index, part in enumerate(parts):
        key, sep, value = part.partition("=")
        if not sep or key.strip().lower() not in ("pools", "numa-pools"):
            continue
        value = value.strip().lower()
        if value in ("none", "-"):
            continue
        nodes = [node.strip() for node in value.split(",")]
        # A wildcard can allocate all cores on one or more NUMA nodes.
        # Explicit numeric lists are bounded by their total, not any one node.
        if any(node in ("", "+", "*") for node in nodes):
            needs_cap = True
        else:
            try:
                counts = [0 if node == "-" else int(node) for node in nodes]
                needs_cap = any(n < 0 for n in counts) or sum(counts) > cap or (len(nodes) == 1 and counts[0] == 0)
            except ValueError:
                # Leave unknown/invalid encoder syntax to FFmpeg as before.
                continue
        if needs_cap:
            parts[index] = f"{key.strip()}={cap}"
            changed.append(parts[index])
    return ":".join(parts), changed


def _scaled_dimensions(chain: str, width: int, height: int) -> tuple[int | None, int | None]:
    """Recognize a single predictable scale, never evaluate FFmpeg expressions."""
    if not width or not height or "scale=" not in chain or ";" in chain:
        return None, None
    from bot.utils.video_filters import _split_top_level_commas

    chain = re.sub(r"^\[0:[vV](?::0)?\]|\[\w+\]$", "", chain.strip())
    dimensions = None
    for part in _split_top_level_commas(chain):
        name, _, args = part.strip().partition("=")
        if name in ("setsar", "setdar", "fps", "format", "setpts", "hflip", "vflip"):
            continue
        if name != "scale" or dimensions:
            return None, None
        fields = args.split(":")
        if len(fields) < 2 or any(
            not (opt.startswith("flags=") or opt == "force_original_aspect_ratio=decrease")
            for opt in fields[2:]
        ):
            return None, None
        dimensions = []
        for field, axis, size in zip(fields[:2], "wh", (width, height)):
            value = field.removeprefix(axis + "=").strip("'")
            if re.fullmatch(r"-[12]|[1-9]\d{0,5}", value):
                dimensions.append(int(value))
                continue
            # Built-in presets clamp to an even dimension with trunc(min(...)/2)*2.
            match = re.fullmatch(
                rf"trunc\(min\((?:(\d{{1,6}}),i{axis}|i{axis},(\d{{1,6}}))\)/2\)\*2", value
            )
            if not match:
                return None, None
            dimensions.append(min(size, int(match[1] or match[2])) // 2 * 2)
    if not dimensions or max(dimensions) <= 0:
        return None, None
    w, h = dimensions
    if w < 0:
        w = math.ceil(width * h / (height * -w)) * -w
    elif h < 0:
        h = math.ceil(height * w / (width * -h)) * -h
    return w, h


def _measured_720p_downscale(chain: str, width: int, height: int) -> bool:
    """Recognize the neutral-tested Lanczos/denoise downscale path."""
    from bot.utils.video_filters import _split_top_level_commas

    parts = _split_top_level_commas(chain)
    if len(parts) != 2 or parts[1] != "hqdn3d=1.2:1.2:4:4":
        return False
    scale = parts[0]
    return (
        scale.startswith("scale=")
        and scale.endswith(":flags=lanczos")
        and _scaled_dimensions(scale, width, height) == (1280, 720)
    )


def apply_cgroup_tune(
    cmd: Any,
    *,
    src_width: int = 0,
    src_height: int = 0,
    src_codec: str | None = None,
    src_fps: float | None = None,
    out_width: int | None = None,
    out_height: int | None = None,
    cgroup_mem_bytes: int | None = None,
    cgroup_vcpus: float | None = None,
    pix_fmt: str = "",
    bit_depth: int = 0,
    memory: dict | None = None,
    decisions: dict | None = None,
) -> tuple[Any, str | None]:
    """Proactively bound FFmpeg/x265/SVT-AV1 thread & pool counts to real container cgroup quotas.

    Preserves smaller explicit user `-threads` / codec param values within the CPU
    and low-memory bounds, while capping missing, `0` (auto), or oversized values.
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

    first_in_idx = None
    input_indices: list[int] = []
    last_in_end = ff_idx + 1
    for idx in range(ff_idx + 1, len(tokens)):
        if str(tokens[idx]).lower() == "-i" and idx + 1 < len(tokens):
            if first_in_idx is None:
                first_in_idx = idx
            input_indices.append(idx)
            last_in_end = idx + 2

    target_vcodec = ""
    thread_val_indices: list[int] = []
    filter_thread_val_indices: list[int] = []
    filter_complex_thread_val_indices: list[int] = []
    has_vf = False
    has_fc = False
    chains = []
    out_pix_fmt = ""
    explicit_size = None
    x265_idx: int | None = None
    x264_indices: list[int] = []
    svt_idx: int | None = None
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        if (
            idx >= last_in_end
            and (low in ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0"))
            and idx + 1 < len(tokens)
        ):
            target_vcodec = tokens[idx + 1].lower()
        elif idx >= last_in_end and any(
            low.startswith(p) for p in ("-c:v=", "-codec:v=", "-vcodec=", "-c:v:0=", "-codec:v:0=")
        ):
            target_vcodec = low.split("=", 1)[1].strip()
        elif (low == "-threads" or low.startswith("-threads:")) and idx + 1 < len(tokens):
            thread_val_indices.append(idx + 1)
        elif low == "-filter_threads" and idx + 1 < len(tokens):
            filter_thread_val_indices.append(idx + 1)
        elif low == "-filter_complex_threads" and idx + 1 < len(tokens):
            filter_complex_thread_val_indices.append(idx + 1)
        elif low in ("-vf", "-filter:v"):
            has_vf = True
            if idx + 1 < len(tokens):
                chains.append(tokens[idx + 1])
        elif low in ("-filter_complex", "-lavfi"):
            has_fc = True
            if idx + 1 < len(tokens):
                chains.append(tokens[idx + 1])
        elif low in ("-s", "-s:v", "-s:v:0") and last_in_end <= idx < len(tokens) - 1:
            # An output -s adds a scale at the end of the video filtergraph.
            # Input -s describes raw input geometry, not encoder surfaces.
            match = re.fullmatch(r"([1-9]\d{0,5})x([1-9]\d{0,5})", tokens[idx + 1])
            explicit_size = (int(match[1]), int(match[2])) if match else None
        elif low in ("-pix_fmt", "-pix_fmt:v", "-pix_fmt:v:0") and last_in_end <= idx < len(tokens) - 1:
            out_pix_fmt = tokens[idx + 1]
        elif low in ("-x264-params", "-x264opts") and idx >= last_in_end and idx + 1 < len(tokens):
            x264_indices.append(idx)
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
            if memory is None:
                memory = read_container_memory()
            cgroup_mem_bytes = int(memory.get("effective_limit_bytes") or memory.get("limit_bytes") or 0)

    cpu_budget = float(cgroup_vcpus or 1.0)
    vcpus = max(1, int(math.floor(cpu_budget)))
    mem_b = max(0, int(cgroup_mem_bytes or 0))
    ultra_low_ram = 0 < mem_b <= (1024**3)
    plan = None
    if memory is not None:
        from bot.utils.encode_ram_governor import normalize, plan_launch

        if out_width is None and out_height is None:
            if len(chains) == 1:
                out_width, out_height = _scaled_dimensions(chains[0], src_width, src_height)
                # The measured 1080p-to-720p SVT path uses a dimension-
                # preserving denoiser. Recognize only that exact chain so
                # the AV1 governor can budget the actual encoder surfaces.
                if (
                    target_vcodec == "libsvtav1" and cpu_budget == 2.0
                    and 0 < mem_b <= 1024**3
                    and (src_width, src_height) == (1920, 1080)
                    and (out_width, out_height) == (None, None)
                    and _measured_720p_downscale(chains[0], src_width, src_height)
                ):
                    out_width, out_height = 1280, 720
            # Do not lose a larger known intermediate scale when an output
            # size is appended. Use the greater surface for the estimate.
            if explicit_size and explicit_size[0] * explicit_size[1] >= (out_width or 0) * (out_height or 0):
                out_width, out_height = explicit_size
        if not out_pix_fmt and len(chains) == 1:
            fmt = re.search(r"(?:^|,)format=(?:pix_fmts=)?(\w+)", chains[0])
            if fmt:
                out_pix_fmt = fmt[1]
        av1_presets = [
            tokens[i + 1] for i in range(last_in_end, len(tokens) - 1)
            if tokens[i] == "-preset"
        ] if target_vcodec == "libsvtav1" else []
        av1_private_preset = svt_idx is not None and any(
            part.partition("=")[0].strip().lower().replace("_", "-") in ("preset", "enc-mode")
            for part in tokens[svt_idx + 1].split(":")
        )
        av1_preset = 8 if av1_presets == ["8"] and not av1_private_preset and not any(
            t.startswith(("-preset:", "-preset=", "-svtav1-params:", "-svtav1-params="))
            for t in tokens[last_in_end:]
        ) else None
        if av1_presets == ["9"] and not av1_private_preset:
            from bot.utils.av1_admission import measured_scaled_av1_floor

            measured_source = {
                "width": src_width, "height": src_height, "vcodec": src_codec,
                "pix_fmt": pix_fmt, "bit_depth": bit_depth, "fps": src_fps,
            }
            if measured_scaled_av1_floor(tokens, measured_source) is not None:
                av1_preset = 9
        plan = plan_launch(
            memory, vcpus, target_vcodec, src_width, src_height, pix_fmt, bit_depth,
            out_width=out_width, out_height=out_height, out_pix_fmt=out_pix_fmt,
            encoder_preset=av1_preset,
        )
    if plan:
        ultra_low_ram = plan.strict
        vcpus = plan.threads
        for idx in thread_val_indices:
            if (idx >= last_in_end and tokens[idx - 1] in ("-threads", "-threads:v", "-threads:v:0")
                    and tokens[idx].isdecimal() and 0 < len(tokens[idx]) <= 8 and int(tokens[idx]) > 0):
                vcpus = min(vcpus, int(tokens[idx]))
    elif ultra_low_ram:
        vcpus = min(vcpus, 2)
    boost = bool(plan and plan.tier == "BOOST")
    lookahead = plan.lookahead if plan else 12
    if plan and plan.strict and target_vcodec.startswith("libx264"):
        for idx, token in enumerate(tokens[:-1]):
            if token == "-rc-lookahead" and tokens[idx+1].isdigit():
                lookahead = min(lookahead, int(tokens[idx+1]))
        for idx in x264_indices:
            for value in re.findall(r"(?:^|:)rc[-_]lookahead=(\d+)(?=:|$)", tokens[idx+1]):
                lookahead = min(lookahead, int(value))
    low_ram = 0 < mem_b <= (4 * (1024**3))
    low_ram_or_4k = low_ram or int(src_height or 0) >= 2160 or int(src_width or 0) >= 3840

    rewritten = list(tokens)
    notes: list[str] = []
    inject: list[str] = []
    # FFmpeg decoder auto-threading can follow host CPU visibility rather
    # than the container quota. Even a 2–4 GiB / 2-vCPU container can spend
    # hundreds of MiB on 4K decoder frame buffers before scaling to 720p.
    # Preserve explicit stream-specific overrides and the existing behavior
    # for larger CPU budgets; do not change encoder or filter parameters.
    bound_decoder = ultra_low_ram or (low_ram and vcpus <= 2)
    # WPP workers share encoder frames; automatic input decoder threads do
    # not need to match the larger encoder pool in a 1 GiB container.
    # Leave explicit input thread options and the encoder pool unchanged.
    decoder_threads = (
        min(2, vcpus)
        if plan and plan.strict and 0 < mem_b <= 1024**3 and target_vcodec == "libx265"
        else vcpus
    )
    # On a two-core, one-GiB host, measured 8-bit H.264/HEVC downscales
    # spend less CPU time and memory with one automatic input decoder thread.
    # UHD uses the existing conservative one-pool plan; 1080p H.264 has also
    # been measured together with the existing balanced two-pool x265 preset.
    # Keep all encoder/WPP/rate-control options intact.
    if (
        plan and plan.strict
        and 0 < mem_b <= 1024**3 and cpu_budget == 2.0 and vcpus == 2
        and target_vcodec == "libx265"
        and (
            (plan.reason == "codec_or_resolution" and plan.pools == 1
             and (src_width, src_height) == (3840, 2160) and src_codec in ("h264", "hevc"))
            or (
                plan.tier == "BALANCED" and plan.pools == 2
                and plan.frame_threads == 1 and plan.filters == 1 and plan.lookahead == 12
                and (src_width, src_height) == (1920, 1080) and src_codec == "h264"
                and x265_idx is not None
                and tokens[x265_idx + 1] == "aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0"
                and tokens.count("-preset") == 1 and ("-preset", "fast") in zip(tokens, tokens[1:])
                and tokens.count("-crf") == 1 and ("-crf", "26") in zip(tokens, tokens[1:])
            )
        )
        and pix_fmt == "yuv420p" and bit_depth == 8
        and type(src_fps) in (int, float) and 23.9 <= src_fps <= 30
        and out_pix_fmt == "yuv420p10le" and has_vf and not has_fc
        and explicit_size is None and len(chains) == 1
        and (out_width, out_height) in ((None, None), (1280, 720))
        and _measured_720p_downscale(chains[0], src_width, src_height)
        and len(input_indices) == 1 and first_in_idx is not None
        and not any(
            str(t).lower() == "-c"
            or str(t).lower().startswith(("-hwaccel", "-c:v", "-codec", "-vcodec", "-c=", "-thread_type"))
            for t in tokens[ff_idx + 1:first_in_idx]
        )
        and "://" not in tokens[first_in_idx + 1]
        and os.path.isfile(tokens[first_in_idx + 1])
    ):
        decoder_threads = 1
    decoder_insert_positions = []
    if bound_decoder:
        input_start = ff_idx + 1
        for in_idx in input_indices:
            # FFmpeg resets input options after each -i. The existing
            # primary cap alone leaves additional local video decoders
            # on host-sized auto thread pools. Only add secondary caps
            # for identified local video files, not other input types.
            path = str(tokens[in_idx + 1])
            secondary_video = (
                in_idx != first_in_idx and "://" not in path
                and os.path.splitext(path)[1].lower() in (
                    ".mkv", ".mp4", ".mov", ".m4v", ".webm", ".avi", ".ts", ".m2ts",
                )
                and os.path.isfile(path)
                and not any(str(t).lower().startswith("-hwaccel") for t in tokens[input_start:in_idx])
            )
            if (in_idx == first_in_idx or secondary_video) and not any(
                input_start < t_idx < in_idx
                and rewritten[t_idx - 1].lower() in ("-threads", "-threads:v")
                for t_idx in thread_val_indices
            ):
                decoder_insert_positions.append(input_start)
            input_start = in_idx + 2
    if decoder_insert_positions:
        notes.append(f"decoder_threads={decoder_threads}")

    # FFmpeg's -threads is an input/output option. A decoder limit before
    # the final -i does not constrain the encoder for the output file.
    output_thread_indices = [t_idx for t_idx in thread_val_indices if t_idx >= last_in_end]
    thread_insert_pos = None
    if not any(rewritten[t_idx - 1].lower() == "-threads" for t_idx in output_thread_indices):
        if output_thread_indices:
            # FFmpeg uses the last matching stream option. Keep the generic
            # fallback before specific output overrides, including smaller values.
            thread_insert_pos = min(output_thread_indices) - 1
        else:
            inject.extend(["-threads", str(vcpus)])
        notes.append(f"threads={vcpus}")
    for t_idx in thread_val_indices:
        try:
            cur_threads = int(rewritten[t_idx])
            if cur_threads <= 0 or cur_threads > vcpus:
                rewritten[t_idx] = str(vcpus)
                if f"threads={vcpus}" not in notes:
                    notes.append(f"threads={vcpus}")
        except ValueError:
            pass

    flt_t = min(plan.filters, vcpus) if plan else (1 if ultra_low_ram else min(2, vcpus))
    if filter_thread_val_indices:
        for ft_idx in filter_thread_val_indices:
            try:
                cur_ft = int(rewritten[ft_idx])
                if cur_ft <= 0 or cur_ft > flt_t:
                    rewritten[ft_idx] = str(flt_t)
                    if f"filter_threads={flt_t}" not in notes:
                        notes.append(f"filter_threads={flt_t}")
            except ValueError:
                pass
    elif has_vf:
        inject.extend(["-filter_threads", str(flt_t)])
        notes.append(f"filter_threads={flt_t}")

    if filter_complex_thread_val_indices:
        for fct_idx in filter_complex_thread_val_indices:
            try:
                cur_fct = int(rewritten[fct_idx])
                if cur_fct <= 0 or cur_fct > flt_t:
                    rewritten[fct_idx] = str(flt_t)
                    if f"filter_complex_threads={flt_t}" not in notes:
                        notes.append(f"filter_complex_threads={flt_t}")
            except ValueError:
                pass
    elif has_fc:
        inject.extend(["-filter_complex_threads", str(flt_t)])
        notes.append(f"filter_complex_threads={flt_t}")

    if target_vcodec in ("libx264", "libx264rgb"):
        lookahead_threads = flt_t if ultra_low_ram else min(2, vcpus) if low_ram else vcpus
        x264_caps = {"threads": vcpus, "lookahead-threads": lookahead_threads}
        if ultra_low_ram:
            x264_caps["rc-lookahead"] = lookahead
        for idx in x264_indices:
            capped, changed = _cap_colon_param_ints(
                rewritten[idx + 1],
                x264_caps,
                normalize_underscores=True,
                zero_valid=("rc-lookahead",) if ultra_low_ram else (),
            )
            if changed:
                rewritten[idx + 1] = capped
                notes.append(f"x264:{':'.join(changed)}")
            if ultra_low_ram:
                merged, added = _merge_colon_params(
                    rewritten[idx + 1],
                    [("lookahead-threads", str(lookahead_threads)), ("rc-lookahead", str(lookahead))],
                )
                if added:
                    rewritten[idx + 1] = merged
                    notes.append(f"x264:{':'.join(added)}")
        if ultra_low_ram:
            rc_la_idx = None
            for tok_i in range(len(rewritten) - 1):
                if rewritten[tok_i].lower() == "-rc-lookahead":
                    rc_la_idx = tok_i + 1
                    break
            if rc_la_idx is not None:
                try:
                    if int(rewritten[rc_la_idx]) > lookahead or int(rewritten[rc_la_idx]) < 0:
                        rewritten[rc_la_idx] = str(lookahead)
                        notes.append(f"x264:rc-lookahead={lookahead}")
                except ValueError:
                    pass
            else:
                inject.extend(["-rc-lookahead", str(lookahead)])
                if not x264_indices:
                    notes.append(f"x264:rc-lookahead={lookahead}")
            if not x264_indices:
                inject.extend(["-x264-params", f"lookahead-threads={lookahead_threads}:rc-lookahead={lookahead}"])
                notes.append(f"x264:lookahead-threads={lookahead_threads}")

    if "x265" in target_vcodec:
        frame_threads = flt_t if ultra_low_ram else min(2, vcpus)
        pools = flt_t if ultra_low_ram else vcpus
        if plan and plan.strict:
            pools = min(plan.pools, vcpus)
            frame_threads = min(plan.frame_threads, vcpus)
        cap_map = {}
        x265_defaults = [("pools", str(pools))]
        if ultra_low_ram:
            cap_map["frame-threads"] = frame_threads
            cap_map["rc-lookahead"] = lookahead
            x265_defaults.extend([("frame-threads", str(frame_threads)), ("rc-lookahead", str(lookahead))])
        elif low_ram_or_4k:
            # On a small cgroup, explicit auto or oversized frame concurrency
            # must respect the same bound as the default. For 4K with ample
            # RAM, keep the existing behavior of honoring explicit values.
            if low_ram:
                cap_map["frame-threads"] = frame_threads
            x265_defaults.append(("frame-threads", str(frame_threads)))
        if x265_idx is not None and x265_idx + 1 < len(rewritten):
            cur_x265 = rewritten[x265_idx + 1]
            capped_pools, pool_changes = _cap_x265_pool_params(cur_x265, pools)
            capped_x265, capped_parts = _cap_colon_param_ints(capped_pools, cap_map, zero_valid=("rc-lookahead",))
            changes = pool_changes + capped_parts
            if changes:
                rewritten[x265_idx + 1] = capped_x265
                notes.append(f"x265:{':'.join(changes)}")
            # The library treats numa-pools as the same setting. Do not
            # append a default pools=... that overrides a smaller alias.
            if any(part.partition("=")[0].strip().lower() == "numa-pools"
                   for part in capped_x265.split(":")):
                x265_defaults = [(key, value) for key, value in x265_defaults if key != "pools"]
            merged, added = _merge_colon_params(rewritten[x265_idx + 1], x265_defaults)
            if added:
                rewritten[x265_idx + 1] = merged
                notes.append(f"x265:{':'.join(added)}")
        else:
            params_str = ":".join(f"{k}={v}" for k, v in x265_defaults)
            inject.extend(["-x265-params", params_str])
            notes.append(f"x265:{params_str}")

    if "svtav1" in target_vcodec:
        svt_lp = 1 if ultra_low_ram and not boost else vcpus
        svt_defaults = [("lp", str(svt_lp))]
        svt_caps = {"lp": svt_lp}
        if ultra_low_ram:
            svt_defaults.append(("lookahead", str(lookahead if plan else 8)))
            svt_caps["lookahead"] = lookahead if plan else 8
        if svt_idx is not None and svt_idx + 1 < len(rewritten):
            capped_svt, capped_parts = _cap_colon_param_ints(
                rewritten[svt_idx + 1],
                svt_caps,
                zero_valid=("lookahead",) if ultra_low_ram else (),
            )
            if capped_parts:
                rewritten[svt_idx + 1] = capped_svt
                notes.append(f"svtav1:{':'.join(capped_parts)}")
            merged, added = _merge_colon_params(rewritten[svt_idx + 1], svt_defaults)
            if added:
                rewritten[svt_idx + 1] = merged
                notes.append(f"svtav1:{':'.join(added)}")
        else:
            params_str = ":".join(f"{k}={v}" for k, v in svt_defaults)
            inject.extend(["-svtav1-params", params_str])
            notes.append(f"svtav1:{params_str}")

    if ultra_low_ram and "libaom" in target_vcodec:
        aom_notes: list[str] = []
        lag_idx = next(
            (i + 1 for i in range(len(rewritten) - 1) if rewritten[i].lower() == "-lag-in-frames"),
            None,
        )
        if lag_idx is not None:
            try:
                cur_lag = int(rewritten[lag_idx])
                if cur_lag < 0 or (cur_lag == 0 and not plan) or cur_lag > 8:
                    rewritten[lag_idx] = "8"
                    aom_notes.append("lag-in-frames=8")
            except ValueError:
                pass
        else:
            inject.extend(["-lag-in-frames", "8"])
            aom_notes.append("lag-in-frames=8")
        row_mt_idx = next(
            (i + 1 for i in range(len(rewritten) - 1) if rewritten[i].lower() == "-row-mt"),
            None,
        )
        if row_mt_idx is not None:
            if rewritten[row_mt_idx] != "0":
                rewritten[row_mt_idx] = "0"
                aom_notes.append("row-mt=0")
        else:
            inject.extend(["-row-mt", "0"])
            aom_notes.append("row-mt=0")
        if aom_notes:
            notes.append(f"aom:{':'.join(aom_notes)}")

    if plan:
        import logging

        metrics = {
            "ram_launch_tier": plan.tier, "ram_launch_reason": plan.reason,
            "ram_effective_threads": vcpus, "ram_filter_threads": flt_t,
            "ram_lookahead": lookahead if plan.strict else None,
        }
        # Report lower user caps actually retained in the final private codec options.
        private_keys = {
            "rc-lookahead": "ram_lookahead", "lookahead": "ram_lookahead",
            "lookahead-threads": "ram_lookahead_threads", "lp": "ram_lp",
            "frame-threads": "ram_frame_threads", "pools": "ram_pools", "numa-pools": "ram_pools",
        }
        for options in (rewritten, inject):
            for index, option in enumerate(options[:-1]):
                if option in ("-x264-params", "-x264opts", "-x265-params", "-svtav1-params"):
                    for part in options[index+1].split(":"):
                        key, _, value = part.partition("=")
                        metric = private_keys.get(key.replace("_", "-"))
                        if metric and value.isdecimal() and len(value) <= 8:
                            metrics[metric] = int(value)
        logging.getLogger(__name__).info("encode_ram launch", extra=metrics)
        if decisions is not None:
            decisions.update(metrics, ram_minimum_bytes=plan.minimum_bytes)
        # The normal production log formatter does not display extra fields.
        # Distinguish the detected quota, governor choice and user-limited
        # worker count using only numeric data from this launch snapshot.
        sample = normalize(memory)
        available_mib = int(sample.available // 1024**2) if sample is not None else "unknown"
        notes.append(
            f"tier={plan.tier} reason={plan.reason} cpu_budget={cpu_budget:.2f} "
            f"planned_threads={plan.threads} threads={vcpus} filters={flt_t} "
            f"available_mib={available_mib} lookahead={metrics['ram_lookahead']}"
        )
    add_queue = (boost and first_in_idx is not None and len(input_indices) == 1
                 and "-thread_queue_size" not in tokens and os.path.isfile(tokens[first_in_idx + 1]))
    if not notes:
        return (sanitize_ffmpeg_template(cmd) if not is_list else cmd), None

    if inject:
        out_pos = _find_ffmpeg_output_pos(rewritten)
        rewritten = rewritten[:out_pos] + inject + rewritten[out_pos:]
    if thread_insert_pos is not None:
        rewritten[thread_insert_pos:thread_insert_pos] = ["-threads", str(vcpus)]
    if add_queue:
        rewritten[first_in_idx:first_in_idx] = ["-thread_queue_size", "256"]
    for input_start in reversed(decoder_insert_positions):
        rewritten[input_start:input_start] = ["-threads:v", str(decoder_threads)]

    note_str = ", ".join(notes)
    if is_list:
        return rewritten, note_str
    return " ".join(shlex.quote(t) for t in rewritten), note_str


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


def _resolve_ffmpeg_nice(nice_level: int | None = None) -> int:
    """Resolve effective POSIX nice increment (0..19); returns 0 on Windows or when disabled."""
    from . import encode as facade

    if facade.os.name == "nt":
        return 0
    raw = (
        nice_level
        if nice_level is not None
        else getattr(facade._bot, "ffmpeg_nice", getattr(facade.conf, "FFMPEG_NICE", 15))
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
    from . import encode as facade

    out = [str(a) for a in args]
    if not out:
        return out
    level = _resolve_ffmpeg_nice(nice_level)
    if level <= 0:
        return out
    if facade.os.path.basename(out[0]).lower() == "nice":
        return out
    if not facade.shutil.which("nice"):
        return out
    return ["nice", "-n", str(level), *out]


def apply_ffmpeg_nice_command(
    cmd: str,
    nice_level: int | None = None,
) -> str:
    """Prefix shell-string FFmpeg command with `nice -n <val>` on POSIX when enabled."""
    from . import encode as facade

    raw = str(cmd or "").strip()
    if not raw:
        return raw
    level = _resolve_ffmpeg_nice(nice_level)
    if level <= 0:
        return raw
    if re.match(r"^(?:/usr/bin/|/bin/)?nice\b", raw):
        return raw
    if not facade.shutil.which("nice"):
        return raw
    return f"nice -n {level} {raw}"


def apply_ffmpeg_ionice_args(args: list[str]) -> list[str]:
    """Prefix argv with `ionice -c 2 -n 7` on Linux/POSIX so FFmpeg yields disk I/O politely.

    No-op on Windows/macOS, when `ionice` is unavailable on PATH, or when `ionice`
    already appears in the leading wrapper chain.
    """
    from . import encode as facade

    out = [str(a) for a in args]
    if not out or facade.os.name == "nt" or facade.sys.platform == "darwin":
        return out
    ff_idx = _find_ffmpeg_token_index(out)
    prefix_end = ff_idx if ff_idx is not None else len(out)
    for tok in out[:prefix_end]:
        if facade.os.path.basename(tok.replace("\\", "/")).lower() == "ionice":
            return out
    if not facade.shutil.which("ionice"):
        return out
    return ["ionice", "-c", "2", "-n", "7", *out]


def apply_ffmpeg_ionice_command(cmd: str) -> str:
    """Prefix shell-string FFmpeg command with `ionice -c 2 -n 7` on Linux/POSIX when available."""
    from . import encode as facade

    raw = str(cmd or "").strip()
    if not raw or facade.os.name == "nt" or facade.sys.platform == "darwin":
        return raw
    try:
        toks = shlex.split(raw, posix=True)
    except ValueError:
        toks = raw.split()
    ff_idx = _find_ffmpeg_token_index(toks)
    prefix_end = ff_idx if ff_idx is not None else len(toks)
    for tok in toks[:prefix_end]:
        if facade.os.path.basename(tok.replace("\\", "/")).lower() == "ionice":
            return raw
    if re.match(r"^(?:/usr/bin/|/bin/)?ionice\b", raw):
        return raw
    if not facade.shutil.which("ionice"):
        return raw
    return f"ionice -c 2 -n 7 {raw}"


def apply_visual_restore(
    cmd: Any,
    *,
    mode: str = "off",
    category: str | None = None,
    hdr_passthrough: bool = False,
) -> tuple[Any, str | None]:
    """Wire content-aware visual restoration filter (`gradfun` / `hqdn3d`) into FFmpeg `-vf`."""
    from bot.utils.video_filters import apply_visual_restore_to_cmd

    return apply_visual_restore_to_cmd(
        cmd, mode=mode, category=category, hdr_passthrough=hdr_passthrough
    )


def apply_smart_audio_mode(
    cmd: Any,
    audio_streams: list[dict[str, Any]] | None,
    *,
    mode: str = "off",
    explicit_audio_override: bool = False,
) -> tuple[Any, str | None]:
    """Wire `smart_audio_mode` (`off`/`auto`/`opus`/`aac`) optimizer into an FFmpeg command."""
    from bot.utils.audio_utils import optimize_audio_args

    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_ops(str(cmd or "")):
        return cmd, None
    rewritten, note = optimize_audio_args(
        cmd,
        audio_streams,
        mode=mode,
        explicit_audio_override=explicit_audio_override,
    )
    if note is None:
        return cmd, None
    if is_list:
        return rewritten, note
    return " ".join(shlex.quote(str(t)) for t in rewritten), note
