"""Named encoding preset store, FFmpeg flag summarizer, and interactive switcher UI."""

from __future__ import annotations

from bot.utils.file_io import file_io, temporary_directory
import asyncio
import json
import math
import os
import re
import shlex
import stat
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from bot import config_lock, ffmpeg_file
from bot.config import _bot, conf
from bot.utils.av1_trial import (
    TRIAL_CADENCE_NAME,
    TRIAL_CADENCE_TEMPLATE,
    TRIAL_LOW_WORKERS_NAME,
    TRIAL_LOW_WORKERS_TEMPLATE,
    TRIAL_NAME,
    TRIAL_TEMPLATE,
)
from bot.utils.bot_utils import atomic_write_bytes, atomic_write_text
from bot.utils.ui_utils import html_escape, ui_button

PRESETS_FILE = ".presets.json"
_PRESET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_presets_lock = threading.Lock()
# Only the read-only dashboard selector/matching projection is cached.
# One bounded file identity, never used for command execution or writes.
_PROJECTION_CACHE_MAX_BYTES = 256 * 1024
_PROJECTION_CACHE_MAX_NAMES = 1024
_projection_cache = None

BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "hevc720_railway": {
        "command": '''ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 -pix_fmt yuv420p10le -x265-params "pools=2:frame-threads=1:rc-lookahead=15:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos" -map 0:V:0 -map 0:a? -map 0:s? -c:a libopus -b:a 64k -ac 2 -c:s copy "{}" -y''',
        "description": "Railway low-RAM 10-bit HEVC up to 720p (Opus 64k)",
    },
    "anime10": {
        "command": 'ffmpeg -i "{}" -c:v libx265 -preset slow -crf 22 -pix_fmt yuv420p10le -map 0:V -c:a libopus -b:a 128k -map 0:a? -c:s copy -map 0:s? "{}" -y',
        "description": "10-bit HEVC balanced anime preset (Opus 128k)",
    },
    "fast720": {
        "command": 'ffmpeg -i "{}" -vf scale=-2:720 -c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p -map 0:V -c:a aac -b:a 128k -map 0:a? -c:s copy -map 0:s? "{}" -y',
        "description": "Fast 720p H.264 encode (AAC 128k)",
    },
    "mobile_h264": {
        "command": 'ffmpeg -i "{}" -vf "scale=\'trunc(min(1280,iw)/2)*2\':-2" -c:v libx264 -preset medium -crf 24 -pix_fmt yuv420p -movflags +faststart -map 0:V -c:a aac -b:a 96k -map 0:a? -c:s copy -map 0:s? "{}" -y',
        "description": "Broad-compatibility mobile MP4/H.264 preset",
    },
    "svtav1": {
        "command": 'ffmpeg -i "{}" -c:v libsvtav1 -preset 6 -crf 28 -pix_fmt yuv420p10le -map 0:V -c:a libopus -b:a 128k -map 0:a? -c:s copy -map 0:s? "{}" -y',
        "description": "High-efficiency 10-bit SVT-AV1 preset",
    },
    TRIAL_NAME: {
        "command": TRIAL_TEMPLATE,
        "description": "Opt-in AV1 VMAF trial for measured 1080p30 H.264 SDR; HEVC reference fallback otherwise (sharpening tradeoff)",
    },
    TRIAL_LOW_WORKERS_NAME: {
        "command": TRIAL_LOW_WORKERS_TEMPLATE,
        "description": "Opt-in AV1 VMAF trial, decoder/filter workers 1; same 576 MiB admission and HEVC fallback",
    },
    TRIAL_CADENCE_NAME: {
        "command": TRIAL_CADENCE_TEMPLATE,
        "description": "Opt-in AV1 VMAF trial for measured Matroska 1080p30 millisecond cadence; workers1 and same 576 MiB floor",
    },
    "av1_railway720": {
        "command": '''ffmpeg -threads:v 2 -i "{}" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4" -filter_threads 2 -c:v libsvtav1 -preset 8 -crf 40 -pix_fmt yuv420p10le -threads 2 -svtav1-params lp=2:lookahead=10 -map 0:V:0 -map 0:a? -map 0:s? -c:a copy -c:s copy "{}" -y''',
        "description": "Railway 720p-height 10-bit AV1, balanced speed and compression (audio copy)",
    },
    "av1_railway720_hq": {
        "command": '''ffmpeg -threads:v 2 -i "{}" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4" -filter_threads 2 -c:v libsvtav1 -preset 8 -crf 38 -pix_fmt yuv420p10le -threads 2 -svtav1-params lp=2:lookahead=10 -map 0:V:0 -map 0:a? -map 0:s? -c:a copy -c:s copy "{}" -y''',
        "description": "Railway 720p-height 10-bit AV1, higher-fidelity option (audio copy)",
    },
    "av1_railway720_hq_lowmem": {
        "command": '''ffmpeg -threads:v 2 -i "{}" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4" -filter_threads 2 -c:v libsvtav1 -preset 8 -crf 38 -pix_fmt yuv420p10le -threads 2 -svtav1-params lp=2:lookahead=10:hierarchical-levels=4 -map 0:V:0 -map 0:a? -map 0:s? -c:a copy -c:s copy "{}" -y''',
        "description": "Railway 720p-height 10-bit AV1 HQ, measured lower RAM with 1080p30 H.264 SDR (mini-GOP 16, audio copy)",
    },
    "av1_railway720_fast": {
        "command": '''ffmpeg -threads:v 2 -i "{}" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4" -filter_threads 2 -c:v libsvtav1 -preset 9 -crf 38 -pix_fmt yuv420p10le -threads 2 -svtav1-params lp=2:lookahead=10 -map 0:V:0 -map 0:a? -map 0:s? -c:a copy -c:s copy "{}" -y''',
        "description": "Railway 720p-height 10-bit AV1, speed-first measured option (audio copy)",
    },
    "av1_railway720_uhd8": {
        "command": '''ffmpeg -threads:v 1 -i "{}" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4" -filter_threads 1 -c:v libsvtav1 -preset 9 -crf 38 -pix_fmt yuv420p10le -threads 2 -svtav1-params lp=1:lookahead=8 -map 0:V:0 -map 0:a? -map 0:s? -c:a copy -c:s copy "{}" -y''',
        "description": "Railway UHD HEVC 8-bit source option: 720p-height 10-bit AV1 P9/38, one decoder thread and LP1 (audio copy)",
    },
    "hevc720_fast": {
        "command": 'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 -pix_fmt yuv420p -x265-params "frame-threads=2:rc-lookahead=15:aq-mode=3:aq-strength=0.8:rskip=2:rskip-edge-threshold=2:limit-tu=4:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0:open-gop=0" -vf "scale=\'if(gte(iw,ih),-2,min(720,trunc(iw/2)*2))\':\'if(gte(iw,ih),min(720,trunc(ih/2)*2),-2)\':flags=lanczos" -map 0:V:0 -map 0:a? -map 0:s? -c:a libopus -b:a 96k -ac 2 -c:s copy "{}"',
        "description": "8-bit Universal 720p HEVC tuned for speed & Telegram compatibility (Opus 96k)",
    },
    "hevc720_10bit": {
        "command": 'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 -pix_fmt yuv420p10le -x265-params "frame-threads=2:rc-lookahead=20:aq-mode=2:aq-strength=0.9:rskip=2:rskip-edge-threshold=2:limit-tu=4:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0:open-gop=0" -vf "scale=\'if(gte(iw,ih),-2,min(720,trunc(iw/2)*2))\':\'if(gte(iw,ih),min(720,trunc(ih/2)*2),-2)\':flags=lanczos" -map 0:V:0 -map 0:a? -map 0:s? -c:a libopus -b:a 96k -ac 2 -c:s copy "{}"',
        "description": "10-bit Max-Efficiency 720p HEVC with HDR pass-through & lower bitrate (Opus 96k)",
    },
}


def normalize_preset_name(name: Any) -> str:
    cleaned = str(name or "").strip().lower()
    if not _PRESET_NAME_RE.match(cleaned):
        raise ValueError(
            "Preset name must be 1-32 chars of [a-z0-9_-] starting with alphanumeric."
        )
    return cleaned


def summarize_preset_command(cmd: str) -> str:
    """Return a concise summary, reusing only bounded exact command strings."""
    # Overview/SSE and preset lists repeatedly summarize unchanged commands.
    # Avoid holding an unbounded cache of unusual, very long templates.
    if isinstance(cmd, str) and len(cmd) <= 4096:
        return _cached_preset_summary(cmd)
    return _summarize_preset_command(cmd)


@lru_cache(maxsize=64)
def _cached_preset_summary(cmd: str) -> str:
    return _summarize_preset_command(cmd)


def _summarize_preset_command(cmd: str) -> str:
    from bot.utils.video_filters import _detect_cmd_video_target
    from bot.workers.encoders.encode import sanitize_ffmpeg_template

    raw = sanitize_ffmpeg_template(cmd)
    if not raw:
        return "(empty)"
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        tokens = raw.split()

    vcodec, _, _ = _detect_cmd_video_target(tokens)
    preset = None
    quality = None
    scale_tag = None

    i = 0
    while i < len(tokens):
        tok = tokens[i].lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if tok in ("-preset", "-quality") and nxt:
            preset = nxt
            i += 2
            continue
        if tok in ("-crf", "-cq", "-qp", "-global_quality") and nxt:
            quality = f"{tok.lstrip('-')}={nxt}"
            i += 2
            continue
        if tok == "-b:v" and nxt and not quality:
            quality = f"bv={nxt}"
            i += 2
            continue
        if tok == "-vf" and nxt and "720" in nxt:
            scale_tag = "720p"
            i += 2
            continue
        i += 1

    if vcodec == "libsvtav1":
        from bot.utils.svt_rate_control import svt_nested_crf

        try:
            nested = svt_nested_crf(tokens)
        except ValueError:
            # A conflicting or malformed custom dictionary must not show
            # the shadowed wrapper value as verified effective quality.
            quality = "crf=unverified"
        else:
            if nested is not None:
                quality = f"crf={nested:.10g}"

    parts = [p for p in (vcodec, quality, preset, scale_tag) if p]
    if parts:
        return " | ".join(parts)
    exe = os.path.basename(tokens[0]) if tokens else "ffmpeg"
    return f"{exe} ({len(tokens)} args)"


def _preset_timestamp(value: Any) -> float:
    """Normalize optional legacy metadata without discarding usable commands."""
    if isinstance(value, bool):
        return 0.0
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return stamp if math.isfinite(stamp) and stamp >= 0 else 0.0


def _read_raw_store(path: str | None = None, *, read_ok: list[bool] | None = None) -> tuple[dict[str, dict[str, Any]], set[str]]:
    store_path = PRESETS_FILE if path is None else path
    custom: dict[str, dict[str, Any]] = {}
    deleted_builtins: set[str] = set()
    if not store_path or not os.path.isfile(store_path):
        return custom, deleted_builtins
    try:
        with open(store_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return custom, deleted_builtins

    if not isinstance(raw, dict):
        return custom, deleted_builtins

    if "presets" in raw and isinstance(raw["presets"], dict):
        items = raw["presets"]
        raw_del = raw.get("deleted_builtins") or []
        if isinstance(raw_del, list):
            deleted_builtins = {str(x).strip().lower() for x in raw_del if x}
    else:
        items = raw

    for k, v in items.items():
        try:
            key = normalize_preset_name(k)
        except ValueError:
            continue
        if isinstance(v, str) and v.strip():
            custom[key] = {"command": v.strip(), "updated_at": 0.0, "custom": True}
        elif isinstance(v, dict) and str(v.get("command") or "").strip():
            custom[key] = {
                "command": str(v["command"]).strip(),
                "description": str(v.get("description") or "").strip(),
                "updated_at": _preset_timestamp(v.get("updated_at")),
                "custom": True,
            }
    if read_ok is not None:
        read_ok.append(True)
    return custom, deleted_builtins


def _write_raw_store(
    custom: dict[str, dict[str, Any]],
    deleted_builtins: set[str],
    path: str | None = None,
    *,
    mirror: bool = True,
) -> None:
    store_path = PRESETS_FILE if path is None else path
    payload = {
        "presets": custom,
        "deleted_builtins": sorted(deleted_builtins),
    }
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if atomic_write_text(store_path, serialized) is False:
        raise RuntimeError('Failed to save presets')
    if mirror and (path is None or store_path == PRESETS_FILE):
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(serialized.rstrip("\n"), "presets")
        except Exception:
            pass


def _preset_view(name: str, info: dict[str, Any], *, custom: bool) -> dict[str, Any]:
    command = info["command"]
    result = {
        "name": name,
        "command": command,
        "description": info.get("description", ""),
        "builtin": name in BUILTIN_PRESETS,
        "custom": custom,
        "summary": summarize_preset_command(command),
    }
    if custom:
        result["updated_at"] = info.get("updated_at", 0.0)
    return result


def _catalog_names(custom, deleted_builtins) -> list[str]:
    return sorted((BUILTIN_PRESETS.keys() - deleted_builtins) | custom.keys())


def _projection_identity(path: str):
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _PROJECTION_CACHE_MAX_BYTES:
            return None
        return (os.path.abspath(path), info.st_dev, info.st_ino, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)
    except (OSError, TypeError, ValueError):
        return None


def _dashboard_projection_locked(store_path):
    """Read only label metadata; cache only a successful stable file read."""
    global _projection_cache
    identity = _projection_identity(store_path)
    if identity is not None and _projection_cache is not None and _projection_cache[0] == identity:
        return _projection_cache[1], _projection_cache[2]
    _projection_cache = None
    read_ok = []
    custom, deleted_builtins = _read_raw_store(store_path, read_ok=read_ok)
    names = tuple(_catalog_names(custom, deleted_builtins))
    command_names = {}
    for name in names:
        info = custom[name] if name in custom else BUILTIN_PRESETS[name]
        # Preserve the first alphabetical match for duplicate commands.
        command_names.setdefault(info["command"].strip(), name)
    if (read_ok and len(names) <= _PROJECTION_CACHE_MAX_NAMES
            and identity is not None and identity == _projection_identity(store_path)):
        _projection_cache = (identity, names, command_names)
    return names, command_names


def list_preset_names(path: str | None = None) -> list[str]:
    """Read the current selector names without parsing encoding commands."""
    store_path = PRESETS_FILE if path is None else path
    with _presets_lock:
        names, _ = _dashboard_projection_locked(store_path)
        return list(names)


def find_matching_preset_name(command: str, path: str | None = None) -> str | None:
    """Resolve the active command by exact text, without building catalog summaries."""
    command = command.strip()
    if not command:
        return None
    store_path = PRESETS_FILE if path is None else path
    with _presets_lock:
        _, command_names = _dashboard_projection_locked(store_path)
        return command_names.get(command)


def load_presets(path: str | None = None) -> dict[str, dict[str, Any]]:
    """Return merged dict `{name: {name, command, description, builtin, custom, summary}}`."""
    store_path = PRESETS_FILE if path is None else path
    with _presets_lock:
        custom, deleted_builtins = _read_raw_store(store_path)
    return {
        name: _preset_view(name, custom[name] if name in custom else BUILTIN_PRESETS[name],
                           custom=name in custom)
        for name in _catalog_names(custom, deleted_builtins)
    }


def get_preset(name: Any, path: str | None = None) -> dict[str, Any] | None:
    try:
        key = normalize_preset_name(name)
    except ValueError:
        return None
    store_path = PRESETS_FILE if path is None else path
    with _presets_lock:
        custom, deleted_builtins = _read_raw_store(store_path)
    if key in custom:
        return _preset_view(key, custom[key], custom=True)
    if key in BUILTIN_PRESETS and key not in deleted_builtins:
        return _preset_view(key, BUILTIN_PRESETS[key], custom=False)
    return None


def validate_preset_command(command: str) -> str:
    """Sanitize and strictly validate a preset FFmpeg command template."""
    from bot.workers.encoders.encode import (
        _cmd_tokens,
        _find_ffmpeg_output_pos,
        _find_ffmpeg_token_index,
        sanitize_ffmpeg_template,
    )

    cmd = sanitize_ffmpeg_template(command)
    if not cmd:
        raise ValueError("Preset command cannot be empty.")
    if _has_unsafe_shell_syntax(cmd):
        raise ValueError("Preset command contains forbidden shell syntax or operators.")
    tokens = _cmd_tokens(cmd)
    ff_idx = _find_ffmpeg_token_index(tokens)
    if ff_idx != 0:
        raise ValueError("Preset command must invoke `ffmpeg` directly as the first token.")
    if cmd.count("{}") < 2:
        raise ValueError("Preset command must include `{}` input and output placeholders.")
    unsafe_reason = _check_unsafe_ffmpeg_template_tokens(tokens, _find_ffmpeg_output_pos(tokens))
    if unsafe_reason:
        raise ValueError(unsafe_reason)
    return cmd


def save_preset(
    name: Any,
    command: str,
    *,
    description: str = "",
    path: str | None = None,
) -> dict[str, Any]:
    store_path = PRESETS_FILE if path is None else path
    key = normalize_preset_name(name)
    cmd = validate_preset_command(command)

    with _presets_lock:
        custom, deleted_builtins = _read_raw_store(store_path)
        deleted_builtins.discard(key)
        custom[key] = {
            "command": cmd,
            "description": str(description or "").strip(),
            "updated_at": time.time(),
            "custom": True,
        }
        if _write_raw_store(custom, deleted_builtins, path=store_path) is False:
            raise RuntimeError('Failed to save presets')

    return get_preset(key, path=store_path) or {
        "name": key,
        "command": cmd,
        "description": description,
        "builtin": key in BUILTIN_PRESETS,
        "custom": True,
        "summary": summarize_preset_command(cmd),
    }


def delete_preset(name: Any, path: str | None = None) -> bool:
    store_path = PRESETS_FILE if path is None else path
    key = normalize_preset_name(name)
    with _presets_lock:
        custom, deleted_builtins = _read_raw_store(store_path)
        existed = key in custom or (key in BUILTIN_PRESETS and key not in deleted_builtins)
        if not existed:
            return False
        custom.pop(key, None)
        if key in BUILTIN_PRESETS:
            deleted_builtins.add(key)
        if _write_raw_store(custom, deleted_builtins, path=store_path) is False:
            raise RuntimeError('Failed to save presets')
    return True


def get_active_ffmpeg_command() -> str:
    if os.path.isfile(ffmpeg_file):
        try:
            with open(ffmpeg_file, "r", encoding="utf-8") as fh:
                content = fh.read().strip()
            if content:
                return content
        except Exception:
            pass
    return str(getattr(conf, "FFMPEG", "") or "").strip()


async def persist_override(path, value, store, save):
    """Caller holds config_lock across reading, editing and committing the override."""
    target = Path(path)
    try:
        previous = await asyncio.to_thread(target.read_bytes)
    except FileNotFoundError:
        previous = None

    def write():
        if value is None:
            return target.unlink(missing_ok=True)
        suffix = "" if store in ("filter", "autoname") else "\n"
        return atomic_write_text(path, str(value) + suffix)

    try:
        if await file_io(write) is False or await save(value, store) is False:
            raise RuntimeError("Override persistence failed")
    except (Exception, asyncio.CancelledError) as exc:
        # The same lock must cover the lifetime of BOTH write and rollback.
        # Repeated cancellation cannot release it while a thread still owns the file.
        if previous is None:
            await file_io(target.unlink, missing_ok=True)
        else:
            await file_io(atomic_write_bytes, path, previous)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return False
    return True


class PresetChangedError(ValueError):
    """The preset no longer matches what an interactive preview used."""


async def activate_preset(
    name: Any, path: str | None = None, *, expected_command: str | None = None,
) -> dict[str, Any]:
    """Activate a preset, optionally checking the previewed command under the same lock."""
    from bot.utils.bot_utils import encode_job as ejob
    from bot.utils.db_utils import save2db2

    async with config_lock:
        entry = await asyncio.to_thread(get_preset, name, path=path)
        if expected_command is not None and (not entry or entry.get("command") != expected_command):
            raise PresetChangedError(f"Preset {name!r} changed since comparison.")
        if entry is None:
            raise KeyError(f"Preset {name!r} not found.")
        if not await persist_override(ffmpeg_file, entry["command"], "ffmpeg", save2db2):
            raise RuntimeError("Failed to persist active preset")
        if not ejob.busy:
            ejob.reset()
        return entry


def resolve_job_preset_command(queue_id: Any, path: str | None = None) -> tuple[str | None, str | None]:
    """Return `(preset_name, command)` when `queue_id` specifies a per-job `-pre` override."""
    if queue_id is None:
        return None, None
    meta_map = getattr(_bot, "queue_meta", None)
    if not isinstance(meta_map, dict):
        return None, None
    meta = meta_map.get(queue_id)
    if not isinstance(meta, dict):
        return None, None
    pre_name = meta.get("preset")
    if not pre_name:
        return None, None
    entry = get_preset(pre_name, path=path)
    if entry and entry.get("command"):
        return entry["name"], str(entry["command"])
    return str(pre_name), None


def resolve_night_preset_override(
    *,
    has_explicit_or_autorule_preset: bool = False,
    now: Any | None = None,
    path: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return `(preset_name, command, window_spec)` when inside configured `night_window` (#8).

    Respects explicit per-job `-pre` or autorule preset overrides (`has_explicit_or_autorule_preset=True`).
    Handles midnight-wrapping windows (e.g. `23:00-07:00`) via `TZ` / `Africa/Cairo`.
    """
    if has_explicit_or_autorule_preset:
        return None, None, None
    night_pre = str(
        getattr(_bot, "night_preset_name", getattr(conf, "NIGHT_PRESET_NAME", "")) or ""
    ).strip().lower()
    if not night_pre or night_pre in ("off", "none", "false", "0"):
        return None, None, None

    win_spec = str(
        getattr(_bot, "night_window", getattr(conf, "NIGHT_WINDOW", "01:00-08:00")) or "01:00-08:00"
    ).strip() or "01:00-08:00"
    try:
        from datetime import datetime

        from bot.utils.time_utils import get_display_tz
        from bot.workers.auto.schedule import (
            format_window_hm,
            is_within_window,
            parse_window_spec,
        )

        start_hm, end_hm = parse_window_spec(win_spec)
        tz = get_display_tz()
        ref_dt = now if now is not None else datetime.now(tz)
        if not is_within_window(ref_dt, start_hm, end_hm):
            return None, None, None
        norm_win = f"{format_window_hm(start_hm)}-{format_window_hm(end_hm)}"
    except Exception:
        return None, None, None

    entry = get_preset(night_pre, path=path)
    if entry and entry.get("command"):
        return entry["name"], str(entry["command"]), norm_win
    return None, None, None


def build_presets_view(
    *,
    selected: str | None = None,
    note: str | None = None,
    active_command: str | None = None,
    path: str | None = None,
) -> tuple[str, list[list[Any]]]:
    """Build Telegram HTML panel + inline keyboard for `/preset`."""
    presets = load_presets(path=path)
    active_cmd = (active_command if active_command is not None else get_active_ffmpeg_command()).strip()
    active_summary = summarize_preset_command(active_cmd)

    lines = [
        f"<b>🎛 Named Encoding Presets</b> (<code>{len(presets)}</code> saved)",
        f"<b>Active FFmpeg:</b> <code>{html_escape(active_summary)}</code>",
        "",
    ]

    if not presets:
        lines.append("<i>No presets saved. Use <code>/preset save &lt;name&gt; &lt;ffmpeg args&gt;</code>.</i>")
    else:
        for nm, entry in list(presets.items())[:12]:
            is_act = bool(active_cmd and entry["command"].strip() == active_cmd)
            badge = "✅ " if is_act else "• "
            tag = "custom" if entry.get("custom") else "built-in"
            lines.append(
                f"{badge}<b>{html_escape(nm)}</b> [<i>{tag}</i>] — <code>{html_escape(entry['summary'])}</code>"
            )
        if len(presets) > 12:
            lines.append(f"<i>…and {len(presets) - 12} more presets.</i>")

    sel_entry = None
    if selected:
        sel_entry = presets.get(str(selected).strip().lower())
    if sel_entry:
        lines.extend(
            [
                "",
                f"<b>👁 Inspecting:</b> <code>{html_escape(sel_entry['name'])}</code>",
                f"<pre><code>{html_escape(sel_entry['command'])}</code></pre>",
            ]
        )

    if note:
        lines.extend(["", f"<i>{note}</i>"])

    lines.extend(
        [
            "",
            "<i>Tip: <code>/preset save &lt;name&gt; &lt;cmd&gt;</code> | Per-job: <code>/l -pre &lt;name&gt; &lt;url&gt;</code></i>",
        ]
    )

    buttons: list[list[Any]] = []
    for nm, entry in list(presets.items())[:8]:
        is_act = bool(active_cmd and entry["command"].strip() == active_cmd)
        buttons.append(
            [
                ui_button(
                    f"✅ {nm}" if is_act else f"▶ {nm}",
                    data=f"pre_use_{nm}",
                    style="success" if is_act else "primary",
                ),
                ui_button("👁", data=f"pre_ins_{nm}", style="default"),
                ui_button("🗑", data=f"pre_del_{nm}", style="danger"),
            ]
        )

    if sel_entry:
        copy_btn = ui_button(f"📋 Copy {sel_entry['name']}", copy_text=sel_entry["command"], style="primary")
        if copy_btn is not None:
            buttons.append([copy_btn])

    buttons.append(
        [
            ui_button("🔄 Refresh", data="pre_ref", style="default"),
            ui_button("✖ Close", data="pre_x", style="default"),
        ]
    )
    return "\n".join(lines), buttons


async def validate_ffmpeg_template(
    cmd_str: str,
    *,
    timeout_s: float = 12.0,
) -> tuple[bool, float, str]:
    """Dry-run an FFmpeg command template against a 0.5s synthetic lavfi clip before saving.

    Returns `(ok, elapsed_seconds, summary_or_error)`.
    """

    from bot.utils.sample_utils import get_media_tool_semaphore, run_subprocess_exec
    from bot.workers.encoders.encode import (
        _find_ffmpeg_token_index,
        _find_ffmpeg_output_pos,
        _has_unquoted_shell_ops,
        sanitize_ffmpeg_template,
    )

    raw = sanitize_ffmpeg_template(cmd_str)
    if not raw:
        return False, 0.0, "Command template is empty."

    if _has_unquoted_shell_ops(raw) or _has_unsafe_shell_syntax(raw):
        return False, 0.0, "Command template must not contain shell operators, redirection, or command substitution."

    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError as exc:
        return False, 0.0, f"Shell quoting syntax error: {exc}"

    if not tokens:
        return False, 0.0, "Command template is empty."

    ff_idx = _find_ffmpeg_token_index(tokens)
    if ff_idx is None:
        return False, 0.0, f"Dry-run validator supports direct `ffmpeg` templates only (got `{tokens[0]}`)."
    if ff_idx != 0:
        return False, 0.0, f"Direct `ffmpeg` command must be the first token (wrappers/env assignments rejected: got `{tokens[0]}`)."

    if raw.count("{}") < 2:
        return False, 0.0, "Template must include at least two `{}` placeholders for input and output files."

    ff_tokens = tokens[ff_idx:]
    unsafe_reason = _check_unsafe_ffmpeg_template_tokens(ff_tokens, _find_ffmpeg_output_pos(ff_tokens))
    if unsafe_reason:
        return False, 0.0, unsafe_reason

    t0 = time.monotonic()
    async with temporary_directory(prefix="enc_testcmd_") as td:
        test_in = os.path.join(td, "synthetic_in.mkv")
        test_out = os.path.join(td, "synthetic_out.mkv")

        gen_argv = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=24:duration=0.5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            test_in,
        ]
        replaced: list[str] = []
        placeholder_idx = 0
        idx = 0
        while idx < len(ff_tokens):
            tok = ff_tokens[idx]
            nxt = ff_tokens[idx + 1] if idx + 1 < len(ff_tokens) else None
            if tok == "-disposition:a" and nxt == "auto":
                replaced.extend(["-disposition:a", "0", "-disposition:a:0", "default"])
                idx += 2
                continue
            if tok == "-disposition:s" and nxt == "auto":
                replaced.extend(["-disposition:s", "0"])
                idx += 2
                continue
            if "{}" in tok:
                if placeholder_idx == 0:
                    replaced.append(tok.replace("{}", test_in, 1))
                elif placeholder_idx == 1:
                    replaced.append(tok.replace("{}", test_out, 1))
                else:
                    replaced.append(tok.replace("{}", "TestMetadata", 1))
                placeholder_idx += 1
            else:
                val = tok.replace("This Episode", "Test Episode").replace("Fileinfo", "Test Info")
                replaced.append(val)
            idx += 1

        # Restrict protocols during dry-run while preserving output path position at end.
        replaced = [replaced[0], "-protocol_whitelist", "file,pipe", *replaced[1:]]
        if "-y" not in replaced:
            replaced.append("-y")

        async with get_media_tool_semaphore():
            try:
                g_rc, _, g_err = await run_subprocess_exec(gen_argv, timeout=min(8.0, timeout_s))
            except TimeoutError:
                return False, round(time.monotonic() - t0, 2), "Synthetic test-input generation timed out."
            if g_rc != 0 or not await file_io(os.path.isfile, test_in):
                return False, round(time.monotonic() - t0, 2), f"Synthetic test-input generation failed: {g_err.strip()[:220]}"

            t_run = time.monotonic()
            try:
                rc, _, err_txt = await run_subprocess_exec(replaced, timeout=timeout_s)
            except TimeoutError:
                elapsed = round(time.monotonic() - t_run, 2)
                return False, elapsed, f"Dry-run timed out after {elapsed:.1f}s (template too slow or hung)."
        elapsed = round(time.monotonic() - t_run, 2)
        if rc == 0 and await file_io(os.path.isfile, test_out) and await file_io(os.path.getsize, test_out) > 0:
            summary = summarize_preset_command(raw)
            return True, elapsed, f"Validated in {elapsed:.2f}s ({summary})"

        err_lines = [ln.strip() for ln in (err_txt or "").splitlines() if ln.strip()]
        reason = next(
            (
                ln
                for ln in reversed(err_lines)
                if any(
                    kw in ln.lower()
                    for kw in (
                        "error",
                        "unknown",
                        "invalid",
                        "unrecognized",
                        "not found",
                        "no such",
                        "failed",
                        "unable",
                        "cannot",
                    )
                )
            ),
            err_lines[-1] if err_lines else f"FFmpeg exited with code {rc}",
        )
        return False, elapsed, reason[:320]


_FORBIDDEN_TEMPLATE_FLAGS = frozenset(
    {
        "-filter_complex_script",
        "-filter_script",
        "-vstats",
        "-vstats_file",
        "-pre",
        "-pass",
        "-passlogfile",
        "-report",
        "-sdp_file",
        "-dump_attachment",
        "-protocol_whitelist",
        "-vpre",
        "-apre",
        "-spre",
        "-fpre",
        "-attach",
        "-stats_file",
    }
)
_FORBIDDEN_TEMPLATE_PREFIXES = (
    "-filter_complex_script:",
    "-filter_script:",
    "-pre:",
    "-pass:",
    "-passlogfile:",
    "-dump_attachment:",
    "-vstats_file:",
    "-attach:",
    "-stats_file:",
)
_FORBIDDEN_MUXERS = frozenset(
    {
        "tee", "segment", "ssegment", "stream_segment", "fifo", "hls", "dash",
        "image2", "image2pipe", "webm_dash_manifest", "smoothstreaming", "hds",
        "webm_chunk", "singlejpeg",
    }
)
_FORBIDDEN_FILTER_KEY_RE = re.compile(
    r"(?i)(?:^|[,;\s'\":=])(?:a?movie|textfile|fontfile|subtitles|ass|stats_file|csv|sendcmd|asendcmd|psfile|filename|file|f|log_path|model_path|lut3d|removelogo|model)(?:@[A-Za-z0-9_.-]+)?\s*="
)
_FORBIDDEN_CODEC_PARAM_RE = re.compile(
    r"(?i)(?:^|:)\s*(?:csv|stats|analysis-save|analysis-load|qpfile|lambda-file|dhdr10-info)\s*="
)
_CODEC_PARAM_FLAGS = frozenset({"-x265-params", "-x264-params", "-x264opts"})
_DISALLOWED_PROTO_RE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|(?:^|[\s=,'\":;])(?:concat|subfile|file|tcp|udp|http|https|rtmp|rtsp|ftp|sftp|smb|tls|data|pipe|cache|crypto|fd|mmst|mmsh|rtp|srt|gopher):)"
)
_SAFE_PROGRESS_TARGETS = frozenset({"pipe:1", "pipe:2", "-"})
_METADATA_KV_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}=.*$", re.DOTALL)


def _is_filter_flag(base_flag: str) -> bool:
    return base_flag in ("-vf", "-af", "-filter", "-filter_complex", "-lavfi") or base_flag.startswith(
        ("-vf:", "-af:", "-filter:", "-filter_complex:", "-lavfi:")
    )


def _is_metadata_flag(base_flag: str) -> bool:
    return base_flag == "-metadata" or base_flag.startswith("-metadata:")


def _has_unsafe_shell_syntax(cmd_str: str) -> bool:
    """Reject unquoted redirection/separators/newlines and unescaped `$(` or backticks outside single quotes."""
    text = str(cmd_str or "")
    quote: str | None = None
    escaped = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("\n", "\r"):
            return True
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
            elif ch == "`" or text[i : i + 2] == "$(":
                return True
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
        if ch in ("<", ">", ";", "|", "&", "`") or text[i : i + 2] == "$(":
            return True
        i += 1
    return quote is not None


def _check_unsafe_ffmpeg_template_tokens(ff_tokens: list[str], output_pos: int) -> str | None:
    """Block file-read/write flags, dangerous filters/muxers, stray placeholders, extra inputs, and protocols."""
    from bot.workers.encoders.encode_cmd import _FFMPEG_STANDALONE_FLAGS

    input_count = 0
    i = 1
    n = len(ff_tokens)
    while i < n:
        tok = str(ff_tokens[i])
        low = tok.lower()
        if low.startswith("-/"):
            return f"Forbidden FFmpeg file-loading option in template: `{tok}`."
        base_flag = low.split("=", 1)[0]
        if base_flag in _FORBIDDEN_TEMPLATE_FLAGS or base_flag.startswith(_FORBIDDEN_TEMPLATE_PREFIXES):
            return f"Forbidden FFmpeg flag in template: `{tok}`."
        if base_flag.split(":", 1)[0] in _CODEC_PARAM_FLAGS:
            param = tok.partition("=")[2] if "=" in tok else (
                str(ff_tokens[i + 1]) if i + 1 < n else ""
            )
            if _FORBIDDEN_CODEC_PARAM_RE.search(param):
                return f"Forbidden file-accessing codec parameter in `{base_flag}`."
        if _is_filter_flag(base_flag):
            fval = tok.split("=", 1)[1] if "=" in tok else (str(ff_tokens[i + 1]) if i + 1 < n else "")
            if "{}" in fval:
                return f"Placeholder `{{}}` is only allowed after `-i` or as the output path (got `{fval}`)."
            if _FORBIDDEN_FILTER_KEY_RE.search(fval):
                return f"Forbidden file-accessing filter option in `{tok}`."
            if _DISALLOWED_PROTO_RE.search(fval):
                return f"Forbidden protocol in filter argument `{tok}`."
            i += 1 if "=" in tok else 2
            continue
        if _is_metadata_flag(base_flag):
            if "=" in tok:
                mval = tok.split("=", 1)[1]
                if "{}" in mval:
                    return f"Placeholder `{{}}` is only allowed after `-i` or as the output path (got `{tok}`)."
                if not _METADATA_KV_RE.fullmatch(mval):
                    return f"Invalid `-metadata` argument in template: `{tok}`."
                if _DISALLOWED_PROTO_RE.search(mval):
                    return f"Network or file protocol not allowed in template metadata: `{tok}`."
                i += 1
                continue
            if i + 1 >= n:
                return f"Missing metadata key=value after `{tok}`."
            mval = str(ff_tokens[i + 1])
            if "{}" in mval:
                return f"Placeholder `{{}}` is only allowed after `-i` or as the output path (got `{mval}`)."
            if not _METADATA_KV_RE.fullmatch(mval):
                return f"Invalid `-metadata` value in template: `{mval}`."
            if _DISALLOWED_PROTO_RE.search(mval):
                return f"Network or file protocol not allowed in template metadata: `{mval}`."
            i += 2
            continue
        if base_flag == "-progress":
            val = tok.split("=", 1)[1] if "=" in tok else (str(ff_tokens[i + 1]) if i + 1 < n else "")
            if val.lower() not in _SAFE_PROGRESS_TARGETS:
                return "Template `-progress` target must be `pipe:1`, `pipe:2`, or `-`."
            i += 1 if "=" in tok else 2
            continue
        if base_flag == "-f":
            val = tok.split("=", 1)[1] if "=" in tok else (str(ff_tokens[i + 1]) if i + 1 < n else "")
            if val.strip().lower() in _FORBIDDEN_MUXERS:
                return f"Forbidden FFmpeg muxer `{val}` in template."
            i += 1 if "=" in tok else 2
            continue
        if low == "-i":
            input_count += 1
            if i + 1 >= n:
                return "Missing input argument after `-i`."
            in_arg = str(ff_tokens[i + 1])
            if _DISALLOWED_PROTO_RE.search(in_arg.strip()) or in_arg.strip() != "{}":
                return "Template `-i` must reference the `{}` input placeholder only."
            i += 2
            continue
        if "{}" in tok and i != output_pos:
            return f"Placeholder `{{}}` is only allowed after `-i` or as the output path (got `{tok}`)."
        if i < output_pos and _DISALLOWED_PROTO_RE.search(tok.strip()):
            return f"Network or file protocol not allowed in template argument: `{tok}`."
        i += 1

    if input_count != 1:
        return f"Template must contain exactly one `-i` input placeholder (found {input_count})."
    if output_pos <= 0 or output_pos >= n:
        return "Template must end with a single `{}` output placeholder."
    out_tok = str(ff_tokens[output_pos])
    if out_tok.strip() != "{}":
        return "Template output target must be the `{}` placeholder."
    for tail in ff_tokens[output_pos + 1 :]:
        if str(tail).lower() not in _FFMPEG_STANDALONE_FLAGS:
            return f"Multiple output files or trailing arguments not allowed in template (got `{tail}`)."
    return None
