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
    target = Path(checked(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = target.open("xb")
    try:
        with handle:
            handle.write(data)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def retry_metadata(meta):
    """Detach stale owned files from a retry without changing the failed record."""
    result = dict(meta or {})
    try:
        if result.get("web_subtitle") and Path(checked(result["web_subtitle"])).is_file():
            return result
    except (OSError, ValueError, TypeError):
        pass
    result.pop("web_subtitle", None)
    result.pop("subtitle_mode", None)
    return result


def discard(meta):
    path = (meta or {}).get("web_subtitle")
    if path:
        try:
            Path(checked(path)).unlink(missing_ok=True)
        except (ValueError, OSError):
            return


def inject(cmd, meta, profile=None):
    from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd
    from bot.workers.encoders.encode import _cmd_tokens, _has_unquoted_shell_ops

    path = checked(meta["web_subtitle"])
    if meta["subtitle_mode"] == "hardsub":
        indices = [st["index"] for st in (profile or {}).get("subtitle_streams", []) if "index" in st]
        updated, note = inject_hardsub_into_ffmpeg_cmd(
            cmd, sub_path=path, subtitle_stream_indices=indices
        )
        if not note:
            raise ValueError("Cannot burn subtitles with this preset")
        # Also exclude absolute maps when called without a probe profile.
        if not profile:
            tokens = list(_cmd_tokens(updated))
            if "-sn" not in tokens and "-map" in tokens:
                pos = max(i for i, t in enumerate(tokens) if t == "-map") + 2
                tokens[pos:pos] = ["-map", "-0:s?"]
                updated = shlex.join(tokens) if isinstance(cmd, str) else tokens
        return updated, note
    if isinstance(cmd, str) and _has_unquoted_shell_ops(cmd):
        raise ValueError("Cannot add subtitles to shell pipelines")
    tokens = list(_cmd_tokens(cmd))
    disabled = "-sn" in tokens
    tokens = [token for token in tokens if token != "-sn"]
    index = max(i for i, t in enumerate(tokens) if t == "-i") + 2
    count = tokens.count("-i")
    tokens[index:index] = ["-i", path]
    output = len(tokens) - 1
    while output >= 0 and tokens[output] in ("-y", "-n", "-nostdin", "-hide_banner"):
        output -= 1
    if output < index + 2:
        raise ValueError("Missing subtitle output")
    is_mp4 = tokens[output].lower().endswith((".mp4", ".mov", ".m4v"))
    has_map = any(t == "-map" or t.startswith("-map=") for t in tokens)
    has_map_all = any(
        (tokens[i] == "-map" and i + 1 < len(tokens) and tokens[i + 1].rstrip("?") == "0")
        or (tokens[i].startswith("-map=") and tokens[i].split("=", 1)[1].rstrip("?") == "0")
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
