"""Named snapshots of the settings used together for a delivery workflow."""

import re

from bot.utils import intel_settings

WORKFLOW_KEYS = (
    "workflow_preset", "workflow_delivery_chat", "filename_template", "caption_template",
    "video_cover_mode", "video_cover_grid_layout", "video_cover_grid_timestamps",
    "video_cover_grid_header", "video_cover_companion_hd_photo",
    "preferred_audio_languages", "preferred_subtitle_languages", "preferred_keep_only",
    "preferred_default_subtitle", "telegram_video_chapters", "telegram_expandable_details",
    "telegram_caption_above_media", "telegram_start_at_chapter", "spoiler_mode",
    "size_guard_policy", "size_guard_min_savings_pct",
    *intel_settings.STUDIO_OUTPUT_KEYS, "auto_compare_sheet",
)


def profile_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]{1,24}", name):
        raise ValueError("Profile names use 1–24 lowercase letters, digits, dashes or underscores.")
    if name in intel_settings.PROFILES:
        raise ValueError("This profile name is reserved.")
    return name


def validate_library(value):
    if not isinstance(value, dict) or len(value) > 24:
        raise ValueError("Expected a JSON object with up to 24 named profiles.")
    result = {}
    for name, fields in value.items():
        profile_name(name)
        if not isinstance(fields, dict) or not fields or fields.keys() - set(WORKFLOW_KEYS):
            raise ValueError("Unexpected workflow profile settings.")
        validated = {}
        for key, field in fields.items():
            if key == "spoiler_mode":
                if type(field) is not bool:
                    raise ValueError("Expected a true/false spoiler setting.")
                validated[key] = field
            else:
                validated[key] = intel_settings.validate(key, field)
        result[name] = validated
    return result
