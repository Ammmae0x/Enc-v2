"""Manage only dashboard-owned subtitle files, including after a restart."""

import re
import shlex
from pathlib import Path

from bot.utils.os_utils import safe_join_under

ROOT = "temp/web_subs"


def checked(path):
    if not re.fullmatch(r"temp/web_subs/[a-f0-9]{32}\.(srt|ass|ssa|vtt)", str(path)):
        raise ValueError("Invalid subtitle path")
    if Path(path).is_symlink() or Path(ROOT).is_symlink() or Path("temp").is_symlink():
        raise ValueError("Unsafe subtitle path")
    return safe_join_under(ROOT, Path(path).name)


def store(path, data):
    from bot.utils.sub_utils import decode_subtitle_text

    target = Path(checked(path))
    utf8_data = decode_subtitle_text(data).encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = target.open("xb")
    try:
        with handle:
            handle.write(utf8_data)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def missing(meta):
    path = meta.get("web_subtitle") if isinstance(meta, dict) else None
    if not path:
        return False
    try:
        return not Path(checked(path)).is_file()
    except (OSError, ValueError, TypeError):
        return True


def retry_metadata(meta):
    """Preserve the requested subtitle mode and hold retries that need a file."""
    result = dict(meta or {})
    result.pop("subtitle_missing", None)
    if missing(result):
        result["subtitle_missing"] = True
    return result


def discard(meta):
    path = (meta or {}).get("web_subtitle")
    if path:
        try:
            Path(checked(path)).unlink(missing_ok=True)
        except (ValueError, OSError):
            return


def inject(cmd, meta, profile=None, *, style="original", delay_ms=0):
    from bot.utils.intel_settings import validate
    from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd
    from bot.workers.encoders.encode import _cmd_tokens, _find_ffmpeg_output_pos, _has_unquoted_shell_ops

    path = checked(meta["web_subtitle"])
    if meta["subtitle_mode"] == "hardsub":
        indices = [st["index"] for st in (profile or {}).get("subtitle_streams", []) if "index" in st]
        video_indices = [
            stream["index"] for stream in (profile or {}).get("video_streams", [])
            if isinstance(stream, dict) and type(stream.get("index")) is int
        ] or None
        updated, note = inject_hardsub_into_ffmpeg_cmd(
            cmd, sub_path=path, subtitle_stream_indices=indices,
            video_stream_indices=video_indices, style=style, delay_ms=delay_ms,
        )
        if not note:
            raise ValueError("Cannot burn subtitles with this preset")
        # Also exclude absolute maps when called without a probe profile.
        if not profile:
            tokens = list(_cmd_tokens(updated))
            if "-sn" not in [t.lower() for t in tokens] and any(t.lower() == "-map" for t in tokens):
                pos = max(i for i, t in enumerate(tokens) if t.lower() == "-map") + 2
                tokens[pos:pos] = ["-map", "-0:s?"]
                updated = shlex.join(tokens) if isinstance(cmd, str) else tokens
        return updated, note
    if isinstance(cmd, str) and _has_unquoted_shell_ops(cmd):
        raise ValueError("Cannot add subtitles to shell pipelines")
    tokens = list(_cmd_tokens(cmd))
    disabled = any(t.lower() == "-sn" for t in tokens)
    tokens = [token for token in tokens if token.lower() != "-sn"]
    index = max(i for i, t in enumerate(tokens) if t.lower() == "-i") + 2
    count = sum(1 for t in tokens if t.lower() == "-i")
    offset = ["-itsoffset", f'{validate("sub_delay_ms", delay_ms) / 1000:.3f}'] if delay_ms else []
    input_args = [*offset, "-i", path]
    tokens[index:index] = input_args
    output = _find_ffmpeg_output_pos(tokens)
    if output is None or output < index + len(input_args) or output >= len(tokens):
        raise ValueError("Missing subtitle output")
    is_mp4 = tokens[output].lower().endswith((".mp4", ".mov", ".m4v"))
    if is_mp4:
        cleaned: list[str] = []
        i = 0
        while i < len(tokens):
            low = tokens[i].lower()
            nxt = tokens[i + 1].lower() if i + 1 < len(tokens) else ""
            if i >= index + len(input_args) and i < output:
                if (low in ("-c:s", "-codec:s", "-scodec") or low.startswith(("-c:s:", "-codec:s:"))) and nxt == "copy":
                    i += 2
                    continue
                if any(low.startswith(p) and low.split("=", 1)[-1] == "copy" for p in ("-c:s=", "-codec:s=", "-scodec=")):
                    i += 1
                    continue
            cleaned.append(tokens[i])
            i += 1
        delta = len(tokens) - len(cleaned)
        tokens = cleaned
        output -= delta
    has_map = any(t.lower() == "-map" or t.lower().startswith("-map=") for t in tokens)
    has_map_all = any(
        (tokens[i].lower() == "-map" and i + 1 < len(tokens) and tokens[i + 1].rstrip("?") == "0")
        or (tokens[i].lower().startswith("-map=") and tokens[i].split("=", 1)[1].rstrip("?") == "0")
        for i in range(len(tokens))
    )
    mapping = [] if has_map else ["-map", "0"]
    if is_mp4 and (not has_map or has_map_all):
        mapping.extend(["-map", "-0:t?", "-map", "-0:d?"])
    if disabled or (is_mp4 and not profile):
        mapping.extend(["-map", "-0:s?"])
    elif is_mp4:
        from bot.utils.video_intel import BITMAP

        for stream in profile.get("subtitle_streams", []):
            if stream.get("codec_name") in BITMAP:
                mapping.extend(["-map", f"-0:{stream['index']}?"])
    mapping.extend(["-map", f"{count}:s:0"])
    if is_mp4:
        mapping.extend(["-c:s", "mov_text"])
    tokens[output:output] = mapping
    return (shlex.join(tokens) if isinstance(cmd, str) else tokens), None
