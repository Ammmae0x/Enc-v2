"""Runtime defaults and validation shared by settings, workers and previews."""

import json
import re
from types import MappingProxyType

from bot.utils.media_registry import MAX_PLAYLIST_ITEMS_LIMIT

CONTENT_FLAGS = ("smart_skip_efficient", "smart_skip_cross_codec", "auto_content_tune", "content_complexity_sample")
CONTENT_LIMITS = {
    "smart_skip_h264_bppf": (0.060, 0.001, 0.25),
    "smart_skip_hevc_bppf": (0.040, 0.001, 0.25),
    "smart_skip_av1_bppf": (0.030, 0.001, 0.25),
    "smart_skip_min_savings_pct": (5, 0, 50),
}

TOGGLES = [
    *CONTENT_FLAGS,
    "smart_container_fastpath", "auto_preview_clip", "metadata_strip_spam_tags",
    "oom_codec_fallback", "anomaly_alerts_enabled",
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
    "auto_compare_sheet",
    "visual_diff_log_channel",
    "queue_dedup_enabled",
    "series_grouping_enabled",
    "quick_wins_first",
    "day_night_size_split",
    "quality_guard_enabled",
    "job_timeline_enabled",
    "alerts_hub_enabled",
    "telegram_webapp_enabled",
    "studio_auto_chapters",
    "studio_dialogue_boost_downmix",
    "studio_track_hygiene",
    "workflow_engine_enabled",
    "rbac_enabled",
    "storyboard_enabled",
    "wrapped_report_enabled",
    "video_cover_grid_timestamps",
    "video_cover_grid_header",
    "video_cover_companion_hd_photo",
    "preferred_keep_only",
    "preferred_default_subtitle",
    "batch_completion_digest",
    "telegram_video_chapters",
    "telegram_expandable_details",
    "telegram_caption_above_media",
    "telegram_start_at_chapter",
]
ENUMS = {
    "queue_scheduler": ("fifo", "sjf", "smart_hybrid"),
    "content_classifier_mode": ("off", "detect_only", "auto_tune"),
    "nsfw_visual_mode": ("off", "balanced", "thorough"),
    "visual_diff_spoiler": ("nsfw_only", "always", "off"),
    "visual_diff_delivery": ("dm_only", "log_only", "both"),
    "screenshot_source": ("original", "encoded"),
    "contact_sheet_source": ("original", "encoded"),
    "sample_crf_profile": ("balanced", "compact", "quality"),
    "low_bitrate_codecs": ("any", "modern_only", "h264_plus"),
    "queue_dedup_scope": ("both", "queue_only", "history_only"),
    "hd_photo_mode": ("off", "hd", "document"),
    "video_cover_grid_layout": ("4x4", "3x3", "2x2"),
    "size_guard_policy": ("legacy", "keep_encoded", "prefer_smaller_remux", "warn_only", "upload_original"),
    "video_cover_mode": ("smart_frame", "source", "grid_4x4", "custom"),
    "visual_restore": ("off", "auto", "anime_deband", "denoise"),
    "audio_stereo_downmix_mode": ("off", "standard", "dialogue_boost"),
    "audio_loudness_mode": ("off", "dynaudnorm", "loudnorm"),
    "sub_burn_style": ("original", "clean", "cinema", "high_contrast"),
    "smart_audio_mode": ("off", "auto", "opus", "aac"),
    "ytdlp_default_quality": ("best", "1080", "720"),
    "adaptive_per_title_mode": ("off", "recommend", "auto"),
    "studio_hdr_tonemap_mode": ("off", "auto", "hable", "mobius", "preserve"),
    "studio_denoise_preset": ("off", "light", "medium"),
    "studio_loudness_profile": ("passthrough", "cinema", "streaming", "voice"),
    "studio_auto_sub_mode": ("off", "soft", "hard"),
}
PROFILE_PRESERVED = (
    "queue_scheduler",
    "screenshot_source",
    "contact_sheet_source",
    "hd_video_cover",
    "hd_photo_mode",
    "video_cover_mode",
    "video_cover_grid_timestamps",
    "video_cover_grid_header",
    "video_cover_companion_hd_photo",
    "video_cover_grid_layout",
    "filename_template",
    "workflow_preset",
    "workflow_delivery_chat",
    "workflow_profiles",
    "telegram_video_chapters",
    "telegram_expandable_details",
    "telegram_caption_above_media",
    "telegram_start_at_chapter",
    "chapter_skip_frames",
    "anilist_video_cover",
    "nsfw_visual_mode",
    "ytdlp_default_quality",
    "ytdlp_concurrent_fragments",
    "ytdlp_max_playlist_items",
)
MAINTENANCE = (
    "oom_codec_fallback", "prefetch_max_ram_pct", "anomaly_alerts_enabled",
    "auto_backup_enabled",
    "auto_backup_interval_hours",
    "orphan_cleanup_interval_hours",
    "disk_min_free_mb",
)
LIMITS = {
    **CONTENT_LIMITS,
    "auto_generate_chapters_min_duration": (0, 0, 86400),
    "sub_delay_ms": (0, -30000, 30000),
    "prefetch_max_ram_pct": (80, 50, 95),
    "auto_backup_interval_hours": (24, 6, 168),
    "orphan_cleanup_interval_hours": (6, 0, 72),
    "disk_min_free_mb": (0, 0, 1048576),
    "visual_diff_frames": (3, 2, 4),
    "quality_retry_crf_step": (2, 1, 6),
    "quality_min_crf": (18, 10, 35),
    "quality_max_retries": (1, 1, 2),
    "sample_crf_min_duration": (120, 30, 600),
    "sample_crf_min_delta": (-2, -4, 0),
    "sample_crf_max_delta": (3, 0, 6),
    "edge_trim_max_pct": (15, 1, 40),
    "sanity_duration_tol_pct": (2.5, 0.5, 15),
    "sampling_min_free_ram_mb": (128, 64, 1024),
    "low_bitrate_480p_kbps": (400, 1, 100000),
    "low_bitrate_4k_kbps": (4000, 1, 100000),
    "quick_wins_fairness_streak": (3, 1, 20),
    "queue_dedup_size_tol_pct": (1.0, 0.1, 10),
    "queue_dedup_dur_tol_sec": (2, 0, 30),
    "size_guard_min_savings_pct": (0.0, 0, 100),
    "smart_fps_max": (60, 1, 240),
    "low_bitrate_720p_kbps": (700, 1, 100000),
    "low_bitrate_1080p_kbps": (1200, 1, 100000),
    "quality_ssim_threshold": (0.93, 0, 1),
    "min_ssim_threshold": (0.93, 0.85, 0.98),
    "quarantine_max_failures": (3, 1, 100),
    "quick_wins_max_mb": (150, 1, 100000),
    "day_night_heavy_mb": (1024, 1, 100000),
    "ytdlp_concurrent_fragments": (6, 1, 12),
    "ytdlp_max_playlist_items": (MAX_PLAYLIST_ITEMS_LIMIT, 1, MAX_PLAYLIST_ITEMS_LIMIT),
    "dl_per_host_concurrency": (4, 1, 8),
    "dl_post_429_pace_s": (2.0, 0.0, 30.0),
    "dl_probe_ttl_s": (120, 15, 600),
    "adaptive_min_ssim_floor": (0.93, 0.85, 0.99),
    "adaptive_probe_slices": (2, 2, 3),
}
DEFAULTS = MappingProxyType(
    {
        **dict.fromkeys(TOGGLES, False),
        **{k: v[0] for k, v in LIMITS.items()},
        "post_encode_sanity_gate": True,
        "auto_backup_enabled": False,
        "smart_frame_avoid_black": True,
        "smart_auto_thumb_enabled": True,
        "filename_template": "",
        "workflow_profiles": {},
        "workflow_preset": "",
        "workflow_delivery_chat": "",
        "preferred_audio_languages": "",
        "preferred_subtitle_languages": "",
        "video_cover_grid_timestamps": True,
        "audio_lang_filter": "",
        "subtitle_lang_filter": "",
        **{k: v[0] for k, v in ENUMS.items()},
        "hd_video_cover": True,
        "hd_photo_mode": "hd",
        "chapter_skip_frames": True,
        "anilist_video_cover": False,
        "visual_diff_hd": False,
        "classifier_visual_probe": True,
        "classifier_overrides": {},
    }
)


STUDIO_OUTPUT_KEYS = ("audio_stereo_downmix_mode", "audio_loudness_mode", "sub_delay_ms", "sub_burn_style")
JOB_PRESENTATION_KEYS = (
    "video_cover_mode", "telegram_caption_above_media", "caption_template",
    *STUDIO_OUTPUT_KEYS, "auto_compare_sheet",
)


def studio_output_policy(policies):
    return {
        key: policies[key] for key in STUDIO_OUTPUT_KEYS
        if key in policies and policies[key] != DEFAULTS[key]
    }


def validate_delivery_chat(value):
    if value in (None, ""):
        return ""
    if type(value) not in (str, int) or not re.fullmatch(r"-?[0-9]{1,16}", str(value)):
        raise ValueError("Enter a numeric Telegram chat ID.")
    chat = int(value)
    if not 0 < abs(chat) < 2**52:
        raise ValueError("Enter a valid Telegram chat ID.")
    return str(chat)


_MISSING = object()


def get_runtime_flag(key: str, default=_MISSING, state=None):
    """Read a mutable runtime Media OS setting from `_bot` first, falling back to `conf`."""
    fallback = DEFAULTS.get(key, False) if default is _MISSING else default
    return get_runtime_media_setting(key, fallback, state=state)


def get_runtime_media_setting(key: str, default, state=None):
    """Read an ordinary encoding or workflow control, preserving explicit OFF."""
    if state is not None:
        return getattr(state, key, default)
    from bot.config import _bot, conf

    value = getattr(_bot, key, _MISSING)
    return getattr(conf, key, default) if value is _MISSING else value


def media_output_policy(policies):
    """Settings that may alter a Studio or adaptive/workflow output.

    Report-only options intentionally do not invalidate equivalent media.
    """
    active = (
        policies.get("adaptive_per_title_mode", "off") != "off"
        or bool(policies.get("workflow_engine_enabled"))
        or policies.get("studio_hdr_tonemap_mode", "off") != "off"
        or policies.get("studio_denoise_preset", "off") != "off"
        or policies.get("studio_loudness_profile", "passthrough") != "passthrough"
        or policies.get("studio_auto_sub_mode", "off") != "off"
        or any(policies.get(k) for k in (
            "studio_auto_chapters", "studio_dialogue_boost_downmix", "studio_track_hygiene",
        ))
    )
    content = {key: policies.get(key, DEFAULTS[key]) for key in (*CONTENT_FLAGS, *CONTENT_LIMITS)} if (
        policies.get("smart_skip_efficient") or policies.get("auto_content_tune")
    ) else {}
    content.update(studio_output_policy(policies))
    content.update({key: policies[key] for key in (
        "smart_container_fastpath", "metadata_strip_spam_tags", "auto_generate_chapters_min_duration",
    ) if policies.get(key)})
    if not active:
        return content
    keys = (
        "adaptive_per_title_mode", "adaptive_min_ssim_floor", "adaptive_probe_slices",
        "workflow_engine_enabled", "studio_hdr_tonemap_mode", "studio_denoise_preset",
        "studio_loudness_profile", "studio_auto_sub_mode", "studio_auto_chapters",
        "studio_dialogue_boost_downmix", "studio_track_hygiene", "auto_deinterlace",
    )
    return content | {key: policies.get(key, DEFAULTS.get(key)) for key in keys}


def snapshot(state):
    return {k: getattr(state, k, v) for k, v in DEFAULTS.items()}


def validate(key, value):
    raw = str(value).strip().lower()
    if key == "workflow_profiles":
        from bot.utils.workflow_profiles import validate_library

        return validate_library(json.loads(value) if isinstance(value, str) else value)
    if key == "workflow_delivery_chat":
        return validate_delivery_chat(value)
    if key == "workflow_preset":
        from bot.utils.preset_utils import normalize_preset_name

        return normalize_preset_name(value) if raw else ""
    if key in ("filename_template", "caption_template"):
        from bot.utils.caption_template import validate_media_template

        return validate_media_template(key, value)
    if key == "classifier_overrides":
        from bot.utils.content_classifier import validate_overrides

        return validate_overrides(
            json.loads(value) if isinstance(value, str) else value
        )
    if key == "prefetch_max_ram_pct" and raw == "0":
        return 0
    if key in LIMITS:
        default, lo, hi = LIMITS[key]
        n = type(default)(raw)
        if lo <= n <= hi:
            return n
    elif isinstance(DEFAULTS[key], bool):
        if raw in ("on", "true", "1", "off", "false", "0"):
            return raw in ("on", "true", "1")
    elif key in ENUMS:
        if raw in ENUMS[key]:
            return raw
    elif isinstance(value, str):
        if raw in ("", "off"):
            return ""
        codes = [v.strip() for v in raw.split(",")]
        allow_original = key in ("preferred_audio_languages", "preferred_subtitle_languages")
        if len(codes) <= 32 and all(
            re.fullmatch("[a-z]{2,3}", v) or (allow_original and v == "orig") for v in codes
        ):
            return ",".join(dict.fromkeys(codes))
    raise ValueError(f"Invalid value for {key}")


PROFILES = {
    "safe_default": {},
    "railway_balanced": {
        "smart_fps_cap": True,
        "auto_rotation_fix": True,
        "preserve_color_tags": True,
        "stream_faststart_gop": True,
        "subtitle_hygiene": True,
        "queue_dedup_enabled": True,
        "series_grouping_enabled": True,
        "content_classifier_mode": "detect_only",
        "classifier_visual_probe": False,
    },
    "max_quality": {
        "auto_quality_check": True,
        "auto_quality_retry": True,
        "auto_deinterlace": True,
        "preserve_color_tags": True,
        "auto_rotation_fix": True,
        "content_classifier_mode": "auto_tune",
    },
    "fast_throughput": {
        "smart_low_bitrate_bypass": True,
        "quick_wins_first": True,
        "series_grouping_enabled": True,
        "smart_fps_cap": True,
        "stream_faststart_gop": True,
    },
}
CYCLES = {
    "prefetch_max_ram_pct": (0, *range(50, 96, 5)),
    "auto_backup_interval_hours": (6, 12, 24, 48, 72, 168),
    "orphan_cleanup_interval_hours": (0, 3, 6, 12, 24, 72),
    **ENUMS,
    "smart_fps_max": (30, 60, 120),
    "quick_wins_max_mb": (100, 150, 300),
    "day_night_heavy_mb": (512, 1024, 2048),
    "quality_ssim_threshold": (0.90, 0.93, 0.95),
    "min_ssim_threshold": (0.88, 0.91, 0.93, 0.95, 0.97),
    "ytdlp_concurrent_fragments": (1, 2, 4, 6, 8, 12),
    "ytdlp_max_playlist_items": (10, 25, 50, 100, 250, 500, MAX_PLAYLIST_ITEMS_LIMIT),
}
for key, (default, lo, hi) in LIMITS.items():
    step = max(1, abs(default) // 2)
    CYCLES.setdefault(
        key, sorted({max(lo, default - step), default, min(hi, default + step)})
    )


def next_value(key, current):
    if isinstance(DEFAULTS[key], bool):
        return not current
    values = CYCLES[key]
    return (
        values[(values.index(current) + 1) % len(values)]
        if current in values
        else DEFAULTS[key]
    )
