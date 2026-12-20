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


def discard(meta):
    path = (meta or {}).get("web_subtitle")
    if path:
        try:
            Path(checked(path)).unlink(missing_ok=True)
        except (ValueError, OSError):
            return


def inject(cmd, meta):
    from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd
    from bot.workers.encoders.encode import _cmd_tokens, _has_unquoted_shell_ops

    path = checked(meta["web_subtitle"])
    if meta["subtitle_mode"] == "hardsub":
        updated, note = inject_hardsub_into_ffmpeg_cmd(cmd, sub_path=path)
        if not note:
            raise ValueError("Cannot burn subtitles with this preset")
        return updated, note
    if isinstance(cmd, str) and _has_unquoted_shell_ops(cmd):
        raise ValueError("Cannot add subtitles to shell pipelines")
    tokens = list(_cmd_tokens(cmd))
    disabled = "-sn" in tokens
    tokens = [token for token in tokens if token != "-sn"]
    index = max(i for i, t in enumerate(tokens) if t == "-i") + 2
    count = tokens.count("-i")
    tokens[index:index] = ["-i", path]
    mapping = [] if "-map" in tokens else ["-map", "0"]
    if disabled:
        mapping.extend(["-map", "-0:s?"])
    mapping.extend(["-map", f"{count}:s:0"])
    output = len(tokens) - 1
    while output >= 0 and tokens[output] in ("-y", "-n", "-nostdin", "-hide_banner"):
        output -= 1
    if output < index + 2:
        raise ValueError("Missing subtitle output")
    if tokens[output].lower().endswith((".mp4", ".mov", ".m4v")):
        mapping.extend(["-c:s", "mov_text"])
    tokens[output:output] = mapping
    return (shlex.join(tokens) if isinstance(cmd, str) else tokens), None
