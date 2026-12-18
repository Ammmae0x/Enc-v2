"""Runtime defaults and validation shared by settings, workers and previews."""

import re
from types import MappingProxyType

TOGGLES = [
    "smart_fps_cap",
    "auto_rotation_fix",
    "preserve_color_tags",
    "stream_faststart_gop",
    "auto_deinterlace",
    "auto_edge_trim",
    "smart_low_bitrate_bypass",
    "subtitle_hygiene",
    "sample_crf_tuner",
    "auto_quality_check",
    "auto_quality_retry",
    "auto_visual_diff",
    "visual_diff_log_channel",
    "queue_dedup_enabled",
    "series_grouping_enabled",
    "quick_wins_first",
    "day_night_size_split",
]
LIMITS = {
    "smart_fps_max": (60, 1, 240),
    "low_bitrate_720p_kbps": (700, 1, 100000),
    "low_bitrate_1080p_kbps": (1200, 1, 100000),
    "quality_ssim_threshold": (0.93, 0, 1),
    "quarantine_max_failures": (3, 1, 100),
    "quick_wins_max_mb": (150, 1, 100000),
    "day_night_heavy_mb": (1024, 1, 100000),
}
DEFAULTS = MappingProxyType(
    {
        **dict.fromkeys(TOGGLES, False),
        **{k: v[0] for k, v in LIMITS.items()},
        "post_encode_sanity_gate": True,
        "audio_lang_filter": "",
        "subtitle_lang_filter": "",
        "content_classifier_mode": "off",
    }
)


def snapshot(state):
    return {k: getattr(state, k, v) for k, v in DEFAULTS.items()}


def validate(key, value):
    raw = str(value).strip().lower()
    if key in LIMITS:
        default, lo, hi = LIMITS[key]
        n = type(default)(raw)
        if lo <= n <= hi:
            return n
    elif isinstance(DEFAULTS[key], bool):
        if raw in ("on", "true", "1", "off", "false", "0"):
            return raw in ("on", "true", "1")
    elif key == "content_classifier_mode":
        if raw in ("off", "detect_only", "auto_tune"):
            return raw
    elif isinstance(value, str):
        if raw in ("", "off"):
            return ""
        codes = [v.strip() for v in raw.split(",")]
        if len(codes) <= 32 and all(re.fullmatch("[a-z]{2,3}", v) for v in codes):
            return ",".join(dict.fromkeys(codes))
    raise ValueError(f"Invalid value for {key}")
