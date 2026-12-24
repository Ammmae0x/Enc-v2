"""Smart visual pre-processing studio: HDR->SDR tonemap, light denoise, auto-deinterlace, auto-chapters."""

from __future__ import annotations

import re
import subprocess
import threading
from dataclasses import asdict, dataclass
from typing import Any

from bot.utils import video_filters

DENOISE_PRESETS: dict[str, str | None] = {
    "off": None,
    "light": "hqdn3d=1.2:1.2:4:4",
    "medium": "atadenoise=0a=0.02:0b=0.04:1a=0.02:1b=0.04,hqdn3d=1.5:1.2:5:5",
}
DEINTERLACE_FILTERS = ("bwdif", "yadif")
_SHOWINFO_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)")
_FILTER_CACHE_LOCK = threading.Lock()
_CACHED_FFMPEG_FILTERS: frozenset[str] | None = None


def is_enabled(state: Any = None) -> bool:
    """Return True when any Media OS Studio pre-processing option is enabled on `_bot` (or `conf`)."""
    from bot.utils.intel_settings import get_runtime_media_setting

    hdr = str(get_runtime_media_setting("studio_hdr_tonemap_mode", "off", state) or "off").strip().lower()
    denoise = str(get_runtime_media_setting("studio_denoise_preset", "off", state) or "off").strip().lower()
    loudness = str(get_runtime_media_setting("studio_loudness_profile", "passthrough", state) or "passthrough").strip().lower()
    return bool(
        hdr not in ("", "off")
        or denoise not in ("", "off")
        or loudness not in ("", "passthrough")
        or get_runtime_media_setting("studio_auto_chapters", False, state)
        or get_runtime_media_setting("studio_dialogue_boost_downmix", False, state)
        or get_runtime_media_setting("studio_track_hygiene", False, state)
    )


def clear_ffmpeg_filter_cache() -> None:
    """Clear cached FFmpeg filter probe results (for tests and recovery)."""
    global _CACHED_FFMPEG_FILTERS
    with _FILTER_CACHE_LOCK:
        _CACHED_FFMPEG_FILTERS = None


def detect_ffmpeg_filters() -> frozenset[str]:
    """Probe available FFmpeg filters, caching ONLY non-empty successful probe results."""
    global _CACHED_FFMPEG_FILTERS
    with _FILTER_CACHE_LOCK:
        if _CACHED_FFMPEG_FILTERS is not None:
            return _CACHED_FFMPEG_FILTERS
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if proc.returncode != 0:
        return frozenset()
    names: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and re.fullmatch(r"[A-Za-z0-9_]+", parts[1]):
            names.add(parts[1])
    if not names:
        return frozenset()
    result = frozenset(names)
    with _FILTER_CACHE_LOCK:
        _CACHED_FFMPEG_FILTERS = result
    return result


detect_ffmpeg_filters.cache_clear = clear_ffmpeg_filter_cache  # type: ignore[attr-defined]


@dataclass(frozen=True)
class PreprocessPlan:
    video_filters: list[str]
    applied_steps: list[str]
    warnings: list[str]
    hdr_detected: bool
    tonemapped: bool
    deinterlaced: bool
    denoise_preset: str

    def vf_string(self) -> str:
        return ",".join(self.video_filters)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_tonemap_filter(
    profile: dict[str, Any] | None,
    mode: str = "hable",
    *,
    available_filters: frozenset[str] | None = None,
) -> tuple[str | None, str | None]:
    """Return (filter_expr, warning) for HDR10/HLG/PQ -> SDR tone-mapping with safe fallback."""
    mode_norm = video_filters.normalize_hdr_mode(mode)
    if mode_norm in ("off", "preserve"):
        return None, None
    if not video_filters.is_hdr_profile(profile):
        return None, None

    filters = available_filters if available_filters is not None else detect_ffmpeg_filters()
    algo = "hable" if mode_norm == "auto" else mode_norm
    if "zscale" in filters and "tonemap" in filters:
        return video_filters.build_hdr_tonemap_filter(algo, src_profile=profile), None
    if "tonemap" in filters:
        return f"format=gbrpf32le,tonemap={algo}:desat=0,format=yuv420p", "zscale unavailable; using basic tonemap fallback"
    return None, "HDR stream detected but neither zscale nor tonemap filter is available"


def build_denoise_filter(
    preset: str = "off",
    *,
    available_filters: frozenset[str] | None = None,
) -> tuple[str | None, str | None]:
    """Return (filter_expr, warning) for low-overhead light/medium denoise."""
    norm = str(preset or "off").strip().lower()
    if norm not in DENOISE_PRESETS:
        raise ValueError(f"Unsupported denoise preset: {preset!r}")
    if norm == "off":
        return None, None
    filters = available_filters if available_filters is not None else detect_ffmpeg_filters()
    if norm == "medium" and "atadenoise" not in filters:
        return "hqdn3d=2.0:1.5:6:6", "atadenoise unavailable; using hqdn3d medium fallback"
    return DENOISE_PRESETS[norm], None


def build_deinterlace_filter(
    interlaced_detected: bool,
    *,
    preferred: str = "bwdif",
    available_filters: frozenset[str] | None = None,
) -> tuple[str | None, str | None]:
    """Apply bwdif/yadif strictly when interlaced frames are actually detected."""
    if not interlaced_detected:
        return None, None
    pref = str(preferred or "bwdif").strip().lower()
    if pref not in DEINTERLACE_FILTERS:
        pref = "bwdif"
    filters = available_filters if available_filters is not None else detect_ffmpeg_filters()
    if pref in filters:
        return f"{pref}=mode=send_frame:parity=auto:deint=interlaced", None
    fallback = "yadif" if pref == "bwdif" else "bwdif"
    if fallback in filters:
        return f"{fallback}=mode=send_frame:parity=auto:deint=interlaced", f"{pref} unavailable; using {fallback}"
    return None, "Interlaced frames detected but neither bwdif nor yadif filter is available"


_SCALE_FORBIDDEN_CHARS = set(",;'\"`[]\\\n\r\t\x00$|&<>() ")
_SCALE_ALLOWED_FLAGS = frozenset(
    {
        "lanczos",
        "bicubic",
        "bilinear",
        "spline",
        "fast_bilinear",
        "area",
        "neighbor",
        "gauss",
        "sinc",
        "accurate_rnd",
        "full_chroma_int",
        "full_chroma_inp",
    }
)
_SCALE_ASPECT_MODES = frozenset({"disable", "decrease", "increase"})


def _validate_scale_dim(raw: str, name: str) -> str:
    if not re.fullmatch(r"(?:-1|-2|[1-9][0-9]{0,4})", raw):
        raise ValueError(f"Invalid scale {name} dimension: {raw!r}")
    val = int(raw)
    if val not in (-1, -2) and not (16 <= val <= 15360):
        raise ValueError(f"Scale {name} out of bounds (16..15360 or -1/-2): {raw!r}")
    return str(val)


def validate_scale_filter(scale_filter: Any) -> str | None:
    """Validate and normalize an FFmpeg scale filter against a strict allowlist (prevents filtergraph injection)."""
    if scale_filter is None:
        return None
    if not isinstance(scale_filter, str):
        raise ValueError("scale_filter must be a string")
    raw = scale_filter.strip()
    if not raw or raw.lower() == "keep":
        return None
    if len(raw) > 128 or any(ch in _SCALE_FORBIDDEN_CHARS or ord(ch) < 32 for ch in raw):
        raise ValueError("Invalid characters in scale_filter")
    expr = raw[6:] if raw.startswith("scale=") else raw
    if not expr or "=" in expr.split(":", 1)[0] and not expr.split(":", 1)[0].startswith(("w=", "h=")):
        raise ValueError("Invalid scale_filter syntax")

    parts = expr.split(":")
    if len(parts) < 2 or len(parts) > 5:
        raise ValueError("scale_filter must specify width:height with at most 3 safe options")

    seen_keys: set[str] = set()
    w_val: str | None = None
    h_val: str | None = None
    extra_opts: list[str] = []

    if "=" not in parts[0] and "=" not in parts[1]:
        w_val = _validate_scale_dim(parts[0], "width")
        h_val = _validate_scale_dim(parts[1], "height")
        opt_parts = parts[2:]
    else:
        opt_parts = parts

    for part in opt_parts:
        if "=" not in part:
            raise ValueError(f"Unexpected positional scale option: {part!r}")
        key, val = part.split("=", 1)
        if not key or not val or key in seen_keys:
            raise ValueError(f"Invalid or duplicate scale option: {part!r}")
        seen_keys.add(key)
        if key == "w":
            if w_val is not None:
                raise ValueError("Duplicate width in scale_filter")
            w_val = _validate_scale_dim(val, "width")
        elif key == "h":
            if h_val is not None:
                raise ValueError("Duplicate height in scale_filter")
            h_val = _validate_scale_dim(val, "height")
        elif key == "flags":
            flag_tokens = val.split("+")
            if not flag_tokens or any(tok not in _SCALE_ALLOWED_FLAGS for tok in flag_tokens):
                raise ValueError(f"Unsupported scale flags: {val!r}")
            extra_opts.append(f"flags={'+'.join(flag_tokens)}")
        elif key == "force_original_aspect_ratio":
            if val not in _SCALE_ASPECT_MODES:
                raise ValueError(f"Unsupported force_original_aspect_ratio: {val!r}")
            extra_opts.append(f"force_original_aspect_ratio={val}")
        elif key == "force_divisible_by":
            if not re.fullmatch(r"[1-9][0-9]?", val) or not (1 <= int(val) <= 64):
                raise ValueError(f"Invalid force_divisible_by: {val!r}")
            extra_opts.append(f"force_divisible_by={int(val)}")
        else:
            raise ValueError(f"Unsupported scale option: {key!r}")

    if w_val is None or h_val is None:
        raise ValueError("scale_filter must specify both width and height")
    if int(w_val) < 0 and int(h_val) < 0:
        raise ValueError("scale_filter cannot set both width and height negative")

    normalized = f"scale={w_val}:{h_val}"
    if extra_opts:
        normalized = f"{normalized}:{':'.join(extra_opts)}"
    return normalized


def plan_preprocessing(
    profile: dict[str, Any] | None = None,
    *,
    hdr_mode: str = "off",
    denoise_preset: str = "off",
    auto_deinterlace: bool = False,
    interlaced_detected: bool = False,
    deinterlace_filter: str = "bwdif",
    scale_filter: str | None = None,
    available_filters: frozenset[str] | None = None,
) -> PreprocessPlan:
    """Assemble ordered, collision-free FFmpeg video filter chain."""
    vfilters: list[str] = []
    steps: list[str] = []
    warnings: list[str] = []
    hdr_hit = bool(video_filters.is_hdr_profile(profile))
    tonemapped = False
    deinterlaced = False

    if auto_deinterlace and interlaced_detected:
        di_flt, di_warn = build_deinterlace_filter(
            True, preferred=deinterlace_filter, available_filters=available_filters
        )
        if di_flt:
            vfilters.append(di_flt)
            steps.append(f"deinterlace:{deinterlace_filter}")
            deinterlaced = True
        if di_warn:
            warnings.append(di_warn)

    tm_flt, tm_warn = build_tonemap_filter(
        profile, mode=hdr_mode, available_filters=available_filters
    )
    if tm_flt:
        vfilters.append(tm_flt)
        steps.append(f"hdr_tonemap:{hdr_mode}")
        tonemapped = True
    if tm_warn:
        warnings.append(tm_warn)

    dn_flt, dn_warn = build_denoise_filter(
        denoise_preset, available_filters=available_filters
    )
    if dn_flt:
        vfilters.append(dn_flt)
        steps.append(f"denoise:{denoise_preset}")
    if dn_warn:
        warnings.append(dn_warn)

    sc = validate_scale_filter(scale_filter)
    if sc:
        vfilters.append(sc)
        steps.append(f"scale:{sc}")

    return PreprocessPlan(
        video_filters=vfilters,
        applied_steps=steps,
        warnings=warnings,
        hdr_detected=hdr_hit,
        tonemapped=tonemapped,
        deinterlaced=deinterlaced,
        denoise_preset=str(denoise_preset or "off").strip().lower(),
    )


def detect_chapter_points(
    ffmpeg_log: str,
    duration_seconds: float,
    *,
    min_gap_sec: float = 45.0,
    max_chapters: int = 32,
) -> list[dict[str, Any]]:
    """Parse scene-change (`showinfo`) and silence (`silencedetect`) logs into clean chapter markers."""
    dur = max(0.0, float(duration_seconds or 0.0))
    if dur <= 0:
        return []
    candidates: list[float] = []
    for match in _SHOWINFO_PTS_RE.finditer(ffmpeg_log or ""):
        candidates.append(float(match.group(1)))
    starts = [float(m.group(1)) for m in _SILENCE_START_RE.finditer(ffmpeg_log or "")]
    ends = [float(m.group(1)) for m in _SILENCE_END_RE.finditer(ffmpeg_log or "")]
    for s_ts, e_ts in zip(starts, ends):
        if e_ts >= s_ts:
            candidates.append((s_ts + e_ts) / 2.0)

    marks: list[float] = [0.0]
    for ts in sorted(candidates):
        if ts < min_gap_sec or ts > dur - 5.0:
            continue
        if ts - marks[-1] >= min_gap_sec:
            marks.append(round(ts, 3))
        if len(marks) >= max_chapters:
            break

    chapters: list[dict[str, Any]] = []
    for idx, start in enumerate(marks):
        end = marks[idx + 1] if idx + 1 < len(marks) else round(dur, 3)
        if end <= start:
            continue
        chapters.append(
            {
                "index": idx + 1,
                "start_sec": start,
                "end_sec": end,
                "title": f"Chapter {idx + 1}",
            }
        )
    return chapters


def render_ffmetadata_chapters(chapters: list[dict[str, Any]]) -> str:
    """Format chapters as FFMETADATA1 suitable for `-f ffmetadata` MKV/MP4 muxing."""
    lines = [";FFMETADATA1"]
    for ch in chapters:
        start_ms = max(0, round(float(ch["start_sec"]) * 1000))
        end_ms = max(start_ms + 1, round(float(ch["end_sec"]) * 1000))
        title = str(ch.get("title") or f"Chapter {ch.get('index', 1)}").replace("=", "\\=").replace(";", "\\;").replace("\n", " ")
        lines.extend(
            [
                "",
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={start_ms}",
                f"END={end_ms}",
                f"title={title}",
            ]
        )
    return "\n".join(lines) + "\n"
