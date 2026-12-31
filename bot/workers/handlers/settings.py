"""Interactive live `/settings` v2 control panel (`cfg_*` callbacks) + centralized mutation & JSON export/import."""

from __future__ import annotations

import asyncio
import json
import math
import os
import threading
from typing import Any

from bot import LOGS
from bot.config import _bot, conf
from bot.utils import intel_settings
from bot.utils.audio_utils import normalize_smart_audio_policy
from bot.utils.bot_utils import atomic_write_text
from bot.utils.callback_protocol import extract_callback_identity, safe_callback_answer
from bot.utils.msg_utils import edit_message, reply_message, try_delete, user_is_owner
from bot.utils.target_size import normalize_adaptive_crf_mode
from bot.utils.ui_utils import get_button_data_str, html_escape, ui_button

SETTINGS_FILE = ".settings.json"
_settings_lock = threading.Lock()

VALID_TABS = ("pipeline", "media", "uploads", "guards", "perf")
_STALL_STEPS = (0, 180, 300, 600, 900)
_DISK_STEPS = (0.0, 1.0, 2.0, 5.0, 10.0)
_NICE_STEPS = (0, 5, 10, 15)
_COOLDOWN_STEPS = (0.0, 10.0, 15.0, 30.0, 60.0)
_GF_CONC_STEPS = (1, 2, 3, 4)
_PF_MAX_STEPS = (1, 2, 3, 4, 5)
_HDR_MODE_STEPS = ("auto", "hable", "mobius", "preserve", "off")
_LARGER_OUTPUT_STEPS = ("warn", "upload_original", "off")
VALID_LARGER_OUTPUT_POLICIES = _LARGER_OUTPUT_STEPS
_SMART_AUDIO_STEPS = ("off", "copy_compact", "copy_and_surround")
_ADAPTIVE_CRF_STEPS = ("off", "nudge", "nudge_or_skip")
_NIGHT_PRESET_STEPS = ("", "hevc720_10bit", "anime10", "hevc720_fast")
_NIGHT_WINDOW_STEPS = ("01:00-08:00", "00:00-06:00", "23:00-07:00", "02:00-09:00")
_UPLOAD_TARGET_STEPS = (
    ["telegram"],
    ["turbo"],
    ["telegram", "turbo"],
)

_BOOL_KEYS: dict[str, tuple[str, str, str]] = {
    # callback short key -> (canonical setting key, display label, default conf attr)
    "reusevar": ("reuse_exact_variant", "Exact Telegram Reuse", "REUSE_EXACT_VARIANT"),
    "quiet": ("quiet_mode", "Quiet Mode", "QUIET_MODE"),
    "remux": ("smart_remux", "Smart Remux", "SMART_REMUX_IF_MATCH"),
    "hwfb": ("hw_sw_fallback", "HW→SW Fallback", "HW_SW_FALLBACK"),
    "sample": ("auto_sample", "Auto-Sample Highlights", "AUTO_SAMPLE"),
    "sheet": ("auto_sheet", "Auto Contact Sheet", "AUTO_SHEET"),
    "spoiler": ("spoiler_mode", "Spoiler Privacy Mode", "UVS"),
    "sthumb": ("smart_thumb", "Smart Best-Frame Thumb", "SMART_THUMB"),
    "cleanmeta": ("clean_metadata", "Clean Metadata Scrubber", "CLEAN_METADATA"),
    "split2g": ("auto_split_2gb", "Auto-Split >1.95 GiB", "AUTO_SPLIT_2GB"),
    "bloat": ("bloat_guard", "Size-Bloat Guard", "BLOAT_GUARD"),
    "cachedl": ("cache_dl", "CACHE_DL Prefetch", "CACHE_DL"),
    "uav": ("upload_as_video", "Upload as Video", "UAV"),
    "aimd": ("getfile_adaptive", "GetFile AIMD Adaptive", "TELEGRAM_GETFILE_ADAPTIVE"),
    "autocrop": ("auto_crop", "Auto-Crop Black Bars", "AUTO_CROP"),
    "cgtune": ("auto_cgroup_tune", "Auto Cgroup Tune", "AUTO_CGROUP_TUNE"),
    "overlap": ("pipeline_overlap", "Pipeline Overlap", "PIPELINE_OVERLAP"),
}

ALLOWLISTED_SETTING_KEYS = frozenset({
    *intel_settings.DEFAULTS,
    "reuse_exact_variant",
    "quiet_mode",
    "quiet_dashboard",
    "smart_remux",
    "hw_sw_fallback",
    "auto_sample",
    "auto_sample_min_duration",
    "auto_sheet",
    "spoiler_mode",
    "smart_thumb",
    "clean_metadata",
    "auto_split_2gb",
    "bloat_guard",
    "max_output_ratio",
    "larger_output_policy",
    "smart_audio_policy",
    "adaptive_crf_mode",
    "night_preset_name",
    "night_window",
    "stall_timeout_sec",
    "disk_min_free_gb",
    "upload_targets",
    "cache_dl",
    "cache_dl_max_items",
    "upload_as_video",
    "ffmpeg_nice",
    "inter_job_cooldown_sec",
    "getfile_concurrency",
    "getfile_adaptive",
    "hdr_mode",
    "auto_crop",
    "auto_cgroup_tune",
    "pipeline_overlap",
    "caption_template",
    "clean_filename_enabled",
    "track_policy",
    "digest_time",
    "use_anilist",
    "use_caption",
    "version2",
})


def normalize_larger_output_policy(value: Any) -> str:
    low = str(value or "warn").strip().lower()
    if low in ("upload_original", "original", "keep_original"):
        return "upload_original"
    if low in ("off", "none", "false", "0", "disable", "disabled"):
        return "off"
    return "warn"


def _sync_marker_file(marker_path: str, enabled: bool) -> None:
    if not marker_path:
        return
    if enabled:
        if os.path.isfile(marker_path):
            try:
                os.remove(marker_path)
            except OSError:
                pass
    else:
        if not os.path.isfile(marker_path):
            try:
                with open(marker_path, "a", encoding="utf-8"):
                    pass
            except OSError:
                pass


def normalize_night_preset_name(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("", "off", "none", "false", "0"):
        return ""
    from bot.utils.preset_utils import normalize_preset_name

    return normalize_preset_name(raw)


def normalize_night_window(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "01:00-08:00"
    from bot.workers.auto.schedule import format_window_hm, parse_window_spec

    start_hm, end_hm = parse_window_spec(raw)
    return f"{format_window_hm(start_hm)}-{format_window_hm(end_hm)}"


def snapshot_runtime_settings() -> dict[str, Any]:
    """Capture current mutable runtime settings into a JSON-serializable dict."""
    import bot as _bot_mod
    from bot.utils.track_utils import get_track_policy
    from bot.utils.video_filters import normalize_hdr_mode

    gf_conc = int(getattr(conf, "TELEGRAM_GETFILE_CONCURRENCY", 2))
    gf_adapt = bool(getattr(conf, "TELEGRAM_GETFILE_ADAPTIVE", True))
    try:
        from bot.utils.tg_gate import tg_media_gate

        gf_conc = int(getattr(tg_media_gate, "_getfile_concurrency", gf_conc))
        gf_adapt = bool(getattr(tg_media_gate, "_getfile_adaptive", gf_adapt))
    except Exception:
        pass

    _raw_min_dur = getattr(_bot, "auto_sample_min_duration", None)
    auto_sample_min_dur = (
        max(0, min(86400, int(_raw_min_dur)))
        if _raw_min_dur is not None and not isinstance(_raw_min_dur, bool)
        else None
    )

    _dt_raw = str(getattr(_bot, "digest_time", "") or "").strip()
    if not _dt_raw and getattr(_bot, "digest_disabled", False):
        _dt_raw = "off"
    elif not _dt_raw:
        _dt_raw = str(getattr(conf, "DAILY_DIGEST_TIME", "") or "").strip()

    parse_marker = getattr(_bot_mod, "parse_file", "NO_PARSE")
    caption_marker = getattr(_bot_mod, "caption_file", "NO_CAPTION")
    v2_list = [str(x).strip() for x in (getattr(_bot, "version2", None) or []) if str(x).strip()][:1]

    return {
        **intel_settings.snapshot(_bot),
        "reuse_exact_variant": bool(getattr(_bot, "reuse_exact_variant", conf.REUSE_EXACT_VARIANT)),
        "quiet_mode": bool(getattr(_bot, "quiet_mode", getattr(conf, "QUIET_MODE", False))),
        "quiet_dashboard": bool(getattr(_bot, "quiet_dashboard", getattr(conf, "QUIET_DASHBOARD", True))),
        "smart_remux": bool(getattr(_bot, "smart_remux", getattr(conf, "SMART_REMUX_IF_MATCH", False))),
        "hw_sw_fallback": bool(getattr(_bot, "hw_sw_fallback", getattr(conf, "HW_SW_FALLBACK", True))),
        "auto_sample": bool(getattr(_bot, "auto_sample", getattr(conf, "AUTO_SAMPLE", False))),
        "auto_sample_min_duration": auto_sample_min_dur,
        "auto_sheet": bool(getattr(_bot, "auto_sheet", getattr(conf, "AUTO_SHEET", False))),
        "spoiler_mode": bool(getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False))),
        "smart_thumb": bool(getattr(_bot, "smart_thumb", getattr(conf, "SMART_THUMB", False))),
        "clean_metadata": bool(getattr(_bot, "clean_metadata", getattr(conf, "CLEAN_METADATA", False))),
        "auto_split_2gb": bool(getattr(_bot, "auto_split_2gb", getattr(conf, "AUTO_SPLIT_2GB", True))),
        "bloat_guard": bool(getattr(_bot, "bloat_guard", getattr(conf, "BLOAT_GUARD", False))),
        "max_output_ratio": float(
            getattr(_bot, "max_output_ratio", getattr(conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98
        ),
        "larger_output_policy": normalize_larger_output_policy(
            getattr(_bot, "larger_output_policy", getattr(conf, "LARGER_OUTPUT_POLICY", "warn"))
        ),
        "smart_audio_policy": normalize_smart_audio_policy(
            getattr(_bot, "smart_audio_policy", getattr(conf, "SMART_AUDIO_POLICY", "off"))
        ),
        "adaptive_crf_mode": normalize_adaptive_crf_mode(
            getattr(_bot, "adaptive_crf_mode", getattr(conf, "ADAPTIVE_CRF_MODE", "off"))
        ),
        "night_preset_name": str(
            getattr(_bot, "night_preset_name", getattr(conf, "NIGHT_PRESET_NAME", "")) or ""
        ).strip().lower(),
        "night_window": str(
            getattr(_bot, "night_window", getattr(conf, "NIGHT_WINDOW", "01:00-08:00")) or "01:00-08:00"
        ).strip(),
        "stall_timeout_sec": int(getattr(_bot, "stall_timeout_sec", getattr(conf, "STALL_TIMEOUT_SEC", 300))),
        "disk_min_free_gb": float(getattr(_bot, "disk_min_free_gb", getattr(conf, "DISK_MIN_FREE_GB", 2.0))),
        "upload_targets": list(getattr(conf, "UPLOAD_TARGETS", ["telegram"]) or ["telegram"]),
        "cache_dl": bool(getattr(conf, "CACHE_DL", False)),
        "cache_dl_max_items": max(1, min(5, int(getattr(_bot, "cache_dl_max_items", getattr(conf, "CACHE_DL_MAX_ITEMS", 2)) or 2))),
        "upload_as_video": bool(getattr(conf, "UAV", False)),
        "ffmpeg_nice": int(getattr(_bot, "ffmpeg_nice", getattr(conf, "FFMPEG_NICE", 15))),
        "inter_job_cooldown_sec": float(
            getattr(_bot, "inter_job_cooldown_sec", getattr(conf, "INTER_JOB_COOLDOWN_SEC", 0.0))
        ),
        "getfile_concurrency": max(1, min(8, gf_conc)),
        "getfile_adaptive": gf_adapt,
        "hdr_mode": normalize_hdr_mode(getattr(_bot, "hdr_mode", getattr(conf, "HDR_MODE", "auto"))),
        "auto_crop": bool(getattr(_bot, "auto_crop", getattr(conf, "AUTO_CROP", False))),
        "auto_cgroup_tune": bool(getattr(_bot, "auto_cgroup_tune", getattr(conf, "AUTO_CGROUP_TUNE", True))),
        "pipeline_overlap": bool(getattr(_bot, "pipeline_overlap", getattr(conf, "PIPELINE_OVERLAP", False))),
        "caption_template": str(getattr(_bot, "caption_template", "") or ""),
        "clean_filename_enabled": bool(getattr(_bot, "clean_filename_enabled", False)),
        "track_policy": get_track_policy(),
        "digest_time": _dt_raw,
        "use_anilist": not os.path.isfile(parse_marker),
        "use_caption": not os.path.isfile(caption_marker),
        "version2": v2_list,
    }


def update_runtime_setting(
    key: str,
    value: Any,
    *,
    persist: bool = True,
    settings_path: str | None = None,
    sync_runtime: bool = True,
) -> Any:
    """Centralized, validated live runtime setting mutator shared by `/settings` and CLI commands."""
    k = str(key or "").strip()
    if k not in ALLOWLISTED_SETTING_KEYS:
        raise ValueError(f"Unsupported setting key: {k}")

    if k not in intel_settings.DEFAULTS and k not in _startup_defaults:
        _startup_defaults.update(snapshot_runtime_settings())
    if isinstance(value, str) and k not in intel_settings.DEFAULTS:
        if isinstance(snapshot_runtime_settings()[k], bool):
            if value.lower() not in ("true", "false", "1", "0", "on", "off"):
                raise ValueError("Expected on or off")
            value = value.lower() in ("true", "1", "on")
        elif k in ("track_policy", "upload_targets") or (
            k == "version2" and value.startswith("[")
        ):
            value = json.loads(value)
            if k == "track_policy" and not isinstance(value, dict):
                raise ValueError("Expected a JSON object")
        elif k == "auto_sample_min_duration" and value == "null":
            value = None
    applied: Any = value
    if k in intel_settings.DEFAULTS:
        applied = intel_settings.validate(k, value)
        setattr(_bot, k, applied)
        if k == "visual_diff_log_channel":
            _bot.visual_diff_delivery = "both" if applied else "dm_only"
        elif k == "visual_diff_delivery":
            _bot.visual_diff_log_channel = applied != "dm_only"
    elif k in (
        "reuse_exact_variant",
        "quiet_mode",
        "quiet_dashboard",
        "smart_remux",
        "hw_sw_fallback",
        "auto_sample",
        "auto_sheet",
        "auto_split_2gb",
        "bloat_guard",
        "auto_crop",
        "clean_filename_enabled",
    ):
        applied = bool(value)
        setattr(_bot, k, applied)
    elif k == "caption_template":
        raw_tmpl = str(value or "").strip()
        if raw_tmpl:
            from bot.utils.caption_template import validate_caption_template

            ok, _, err = validate_caption_template(raw_tmpl)
            if not ok:
                raise ValueError(err or "Invalid caption template.")
        applied = raw_tmpl
        _bot.caption_template = applied
    elif k == "auto_cgroup_tune":
        applied = bool(value)
        _bot.auto_cgroup_tune = applied
        conf.AUTO_CGROUP_TUNE = applied
    elif k == "pipeline_overlap":
        applied = bool(value)
        _bot.pipeline_overlap = applied
        conf.PIPELINE_OVERLAP = applied
    elif k == "spoiler_mode":
        applied = bool(value)
        _bot.spoiler_mode = applied
        conf.UVS = applied
    elif k == "smart_thumb":
        applied = bool(value)
        _bot.smart_thumb = applied
        conf.SMART_THUMB = applied
    elif k == "clean_metadata":
        applied = bool(value)
        _bot.clean_metadata = applied
        conf.CLEAN_METADATA = applied
    elif k == "cache_dl":
        applied = bool(value)
        conf.CACHE_DL = applied
    elif k == "cache_dl_max_items":
        applied = max(1, min(5, int(value)))
        _bot.cache_dl_max_items = applied
        conf.CACHE_DL_MAX_ITEMS = applied
    elif k == "upload_as_video":
        applied = bool(value)
        conf.UAV = applied
    elif k == "stall_timeout_sec":
        applied = max(0, min(86400, int(value)))
        _bot.stall_timeout_sec = applied
        conf.STALL_TIMEOUT_SEC = applied
    elif k == "disk_min_free_gb":
        applied = max(0.0, min(1000.0, float(value)))
        _bot.disk_min_free_gb = applied
        conf.DISK_MIN_FREE_GB = applied
    elif k == "ffmpeg_nice":
        applied = max(0, min(19, int(value)))
        _bot.ffmpeg_nice = applied
        conf.FFMPEG_NICE = applied
    elif k == "inter_job_cooldown_sec":
        applied = max(0.0, min(300.0, float(value)))
        _bot.inter_job_cooldown_sec = applied
        conf.INTER_JOB_COOLDOWN_SEC = applied
    elif k == "getfile_concurrency":
        applied = max(1, min(8, int(value)))
        conf.TELEGRAM_GETFILE_CONCURRENCY = applied
        try:
            from bot.utils.tg_gate import tg_media_gate

            tg_media_gate.configure(getfile_concurrency=applied)
        except Exception:
            pass
    elif k == "getfile_adaptive":
        applied = bool(value)
        conf.TELEGRAM_GETFILE_ADAPTIVE = applied
        try:
            from bot.utils.tg_gate import tg_media_gate

            tg_media_gate.configure(getfile_adaptive=applied)
        except Exception:
            pass
    elif k == "hdr_mode":
        from bot.utils.video_filters import normalize_hdr_mode

        applied = normalize_hdr_mode(value)
        _bot.hdr_mode = applied
        conf.HDR_MODE = applied
    elif k == "larger_output_policy":
        applied = normalize_larger_output_policy(value)
        _bot.larger_output_policy = applied
        conf.LARGER_OUTPUT_POLICY = applied
    elif k == "smart_audio_policy":
        applied = normalize_smart_audio_policy(value)
        _bot.smart_audio_policy = applied
        conf.SMART_AUDIO_POLICY = applied
    elif k == "adaptive_crf_mode":
        applied = normalize_adaptive_crf_mode(value)
        _bot.adaptive_crf_mode = applied
        conf.ADAPTIVE_CRF_MODE = applied
    elif k == "night_preset_name":
        applied = normalize_night_preset_name(value)
        _bot.night_preset_name = applied
        conf.NIGHT_PRESET_NAME = applied
    elif k == "night_window":
        applied = normalize_night_window(value)
        _bot.night_window = applied
        conf.NIGHT_WINDOW = applied
    elif k == "max_output_ratio":
        if isinstance(value, bool):
            raise ValueError("max_output_ratio must be a finite number between 0.5 and 2.0.")
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError("max_output_ratio must be a finite number between 0.5 and 2.0.")
        applied = round(max(0.5, min(2.0, fval)), 4)
        _bot.max_output_ratio = applied
        conf.MAX_OUTPUT_RATIO = applied
    elif k == "upload_targets":
        if not isinstance(value, (list, tuple)):
            raise ValueError("upload_targets must be a list of destinations.")
        valid: list[str] = []
        for t in value:
            tl = str(t).strip().lower()
            if tl in ("telegram", "turbo") and tl not in valid:
                valid.append(tl)
        if not valid:
            raise ValueError("upload_targets must include at least one of 'telegram' or 'turbo'.")
        applied = valid
        conf.UPLOAD_TARGETS = list(valid)
        conf.UPLOAD_MODE = "both" if set(valid) == {"telegram", "turbo"} else valid[0]
    elif k == "track_policy":
        from bot.utils.track_utils import set_track_policy

        applied = set_track_policy(value if isinstance(value, dict) else {})
    elif k == "auto_sample_min_duration":
        if isinstance(value, bool):
            raise ValueError("auto_sample_min_duration must be an integer or null.")
        if value is None or (isinstance(value, str) and not value.strip()):
            applied = None
        else:
            parsed_min = int(value)
            applied = None if parsed_min < 0 else max(0, min(86400, parsed_min))
        _bot.auto_sample_min_duration = applied
    elif k == "use_anilist":
        import bot as _bot_mod

        applied = bool(value)
        _bot.use_anilist = applied
        _sync_marker_file(getattr(_bot_mod, "parse_file", "NO_PARSE"), applied)
    elif k == "use_caption":
        import bot as _bot_mod

        applied = bool(value)
        _bot.use_caption = applied
        _sync_marker_file(getattr(_bot_mod, "caption_file", "NO_CAPTION"), applied)
    elif k == "version2":
        tag = ""
        if value is None:
            tag = ""
        elif isinstance(value, (list, tuple)):
            for item in value:
                s_item = str(item or "").strip()
                if s_item and s_item.lower() not in ("off", "none", "disable"):
                    tag = s_item
                    break
        else:
            s_val = str(value).strip()
            if s_val and s_val.lower() not in ("off", "none", "disable"):
                tag = s_val
        cur_v2 = getattr(_bot, "version2", None)
        if not isinstance(cur_v2, list):
            cur_v2 = []
            _bot.version2 = cur_v2
        cur_v2.clear()
        if tag:
            cur_v2.append(tag)
        applied = list(cur_v2)
    elif k == "digest_time":
        raw_dt = str(value or "").strip()
        if raw_dt and raw_dt.lower() not in ("off", "none"):
            from bot.workers.auto.schedule import parse_digest_time

            h, m = parse_digest_time(raw_dt)
            applied = f"{h:02d}:{m:02d}"
            _bot.digest_time = applied
            _bot.digest_disabled = False
        elif raw_dt.lower() in ("off", "none"):
            applied = "off"
            _bot.digest_time = ""
            _bot.digest_disabled = True
        else:
            applied = ""
            _bot.digest_time = ""
            _bot.digest_disabled = False
        if sync_runtime:
            try:
                from bot.workers.auto.schedule import (
                    configure_daily_digest,
                    disable_daily_digest,
                )

                if applied and applied.lower() not in ("off", "none"):
                    configure_daily_digest(applied, persist=False)
                else:
                    disable_daily_digest(persist=False)
            except Exception as exc:
                LOGS.debug(f"[settings] Live digest_time sync skipped: {exc}")

    if sync_runtime and k in intel_settings.MAINTENANCE:
        from bot.workers.auto.maintenance import configure

        configure()
    if persist:
        save_settings_store(path=settings_path)
    return applied


def apply_settings_dict(
    raw: dict[str, Any],
    *,
    sync_runtime: bool = True,
) -> tuple[list[str], list[str]]:
    """Apply allowlisted settings from `raw` onto live `_bot` / `conf` state.

    Returns `(applied_keys, ignored_keys)`.
    """
    if not isinstance(raw, dict):
        return [], []
    applied: list[str] = []
    ignored: list[str] = []
    for k, v in sorted(raw.items(), key=lambda item: item[0] == "visual_diff_delivery"):
        if k not in ALLOWLISTED_SETTING_KEYS:
            ignored.append(str(k))
            continue
        try:
            update_runtime_setting(k, v, persist=False, sync_runtime=sync_runtime)
            applied.append(k)
        except Exception:
            ignored.append(str(k))
    return applied, ignored


def save_settings_store(path: str | None = None, *, mirror=True) -> dict[str, Any]:
    store = SETTINGS_FILE if path is None else path
    snap = snapshot_runtime_settings()
    serialized = json.dumps(snap, indent=2, sort_keys=True) + "\n"
    with _settings_lock:
        if atomic_write_text(store, serialized) is False:
            raise RuntimeError('Failed to save settings')
    if mirror and (path is None or store == SETTINGS_FILE):
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(serialized.rstrip("\n"), "settings")
        except Exception:
            pass
    return snap


_startup_defaults = {}


def init_settings_on_startup(path: str | None = None) -> dict[str, Any]:
    store = SETTINGS_FILE if path is None else path
    if not _startup_defaults:
        _startup_defaults.update(snapshot_runtime_settings())
    if not store or not os.path.isfile(store):
        return snapshot_runtime_settings()
    with _settings_lock:
        try:
            with open(store, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                apply_settings_dict(raw, sync_runtime=False)
                LOGS.info(f"[settings] Loaded live runtime settings from {store}")
        except Exception as exc:
            LOGS.warning(f"[settings] Failed to load {store}: {exc}")
    return snapshot_runtime_settings()


def _badge(val: bool) -> str:
    return "🟢 ON" if val else "🔴 OFF"


def change_workflow_profiles(action, *, name=None, profiles=None):
    from bot.utils.preset_utils import find_matching_preset_name
    from bot.utils.workflow_profiles import WORKFLOW_KEYS, profile_name, validate_library

    before = getattr(_bot, "workflow_profiles", {})
    if action == "save":
        from bot.utils.bot_utils import encode_job
        from bot import ffmpeg_file

        values = snapshot_runtime_settings()
        bundle = {key: values[key] for key in WORKFLOW_KEYS}
        if not bundle["workflow_preset"]:
            bundle["workflow_preset"] = find_matching_preset_name(encode_job.get_template(ffmpeg_file)) or ""
        updated = {**before, profile_name(name): bundle}
    elif action == "delete":
        updated = dict(before)
        updated.pop(profile_name(name), None)
    elif action == "import":
        updated = {**before, **validate_library(profiles)}
    else:
        raise ValueError("Unknown profile action.")
    try:
        update_runtime_setting("workflow_profiles", updated, persist=False)
        if save_settings_store() is False:
            raise RuntimeError("Failed to persist workflow profiles")
    except BaseException:
        _bot.workflow_profiles = before
        raise


def apply_profile(name, path=None):
    from bot.utils.operations_audit import record

    custom = getattr(_bot, "workflow_profiles", {}).get(name)
    if custom is not None:
        from bot.utils.preset_utils import get_preset

        if custom.get("workflow_preset") and not get_preset(custom["workflow_preset"]):
            raise ValueError("This workflow's encoding preset is unavailable.")
        settings_before = snapshot_runtime_settings()
        try:
            for key, value in custom.items():
                update_runtime_setting(key, value, persist=False)
            if save_settings_store(path=path) is False:
                raise RuntimeError("Failed to persist workflow profile")
        except BaseException:
            for key in custom:
                update_runtime_setting(key, settings_before[key], persist=False)
            raise
        record("profile_applied")
        return
    if name not in intel_settings.PROFILES:
        raise ValueError("Available profiles: " + ", ".join(intel_settings.PROFILES))
    before = intel_settings.snapshot(_bot)
    values = dict(intel_settings.DEFAULTS, **intel_settings.PROFILES[name])
    values.pop("classifier_overrides")
    for key in (*intel_settings.MAINTENANCE, *intel_settings.PROFILE_PRESERVED):
        if key not in intel_settings.PROFILES[name]:
            values.pop(key, None)
    try:
        for key, value in values.items():
            update_runtime_setting(key, value, persist=False)
        if save_settings_store(path=path) is False:
            raise RuntimeError("Failed to persist profile")
    except (Exception, asyncio.CancelledError):
        for key, value in before.items():
            setattr(_bot, key, value)
        raise
    record("profile_applied")


def intel_nav():
    return [
        [
            ui_button("Telegram Video", data="cfg_i_telegram_0"),
            ui_button("Templates", data="cfg_templates"),
            ui_button("Maintenance", data="cfg_i_maintenance_0"),
        ],
        [
            ui_button("Intel · Video", data="cfg_i_video_0"),
            ui_button("Quality", data="cfg_i_quality_0"),
        ],
        [
            ui_button("Intel · Queue", data="cfg_i_queue_0"),
            ui_button("Quick Profiles", data="cfg_i_profiles_0"),
        ],
    ]


def intel_group(key):
    if key.startswith("video_cover_") or key in {
        "video_cover_mode", "telegram_video_chapters", "telegram_expandable_details",
        "telegram_caption_above_media", "telegram_start_at_chapter",
    }:
        return "telegram"
    if key in (
        "quality_guard_enabled",
        "min_ssim_threshold",
        "visual_restore",
        "smart_audio_mode",
        "chapter_skip_frames",
        "anilist_video_cover",
    ):
        return "video"
    if key in intel_settings.MAINTENANCE:
        return "maintenance"
    if key.startswith(("queue_", "quick_", "day_night_", "series_", "quarantine_", "ytdlp_")):
        return "queue"
    if key.startswith(
        (
            "visual_",
            "auto_visual_",
            "quality_",
            "auto_quality_",
            "post_",
            "sanity_",
            "sampl",
        )
    ):
        return "quality"
    return "video"


def intel_panel(group="video", page=0):
    buttons = intel_nav()
    text = f"<b>Intel · {group.title()}</b>\n"
    if group == "maintenance":
        from bot.workers.auto import maintenance

        last = maintenance.last_delivery()
        text += "Backups go to the primary owner DM. Set cleanup to 0 to disable it.\n"
        text+=f"Last DM backup this session · {last:%Y-%m-%d %H:%M UTC}\n" if last else "No DM backup sent this session.\n"
    if group == "telegram":
        text += (
            "HD covers for video uploads. Smart frame uses the encoded video. "
            "Source uses original artwork. Grid 4x4 samples the original video. "
            "Custom uses your saved thumbnail.\n"
        )
    if group == "profiles":
        text += (
            "Tap a profile to apply it. Save the current workflow with <code>/profile save NAME</code>. "
            "Use <code>/profile export</code> or <code>/profile import JSON</code> to transfer workflows."
        )
        buttons.extend(
            [
                [ui_button(name.replace("_", " ").title(), data="cfg_profile_" + name)]
                for name in (*intel_settings.PROFILES, *getattr(_bot, "workflow_profiles", {}))
            ]
        )
    else:
        keys = [
            k
            for k in intel_settings.DEFAULTS
            if intel_group(k) == group and k not in {"classifier_overrides", "workflow_profiles"}
        ]
        if group == "telegram":
            keys.remove("video_cover_mode")
            keys.insert(0, "video_cover_mode")
        pages = (len(keys) + 7) // 8
        if not 0 <= page < pages:
            raise ValueError("Invalid settings page")
        text += f"Page {page + 1}/{pages} · Tap to change or use <code>/settings set KEY VALUE</code>\n"
        for key in keys[page * 8 : page * 8 + 8]:
            value = getattr(_bot, key, intel_settings.DEFAULTS[key])
            label = (
                _badge(value)
                if isinstance(value, bool)
                else str(value if value != "" else "off")
            )
            text += f"\n<code>{key}</code> · {html_escape(label)}"
            if key in intel_settings.CYCLES or isinstance(value, bool):
                buttons.append(
                    [
                        ui_button(
                            f"{key.replace('_', ' ').title()} · {label}",
                            data=f"cfg_cycle_{page}_{key}",
                        )
                    ]
                )
        if pages > 1:
            buttons.append(
                [
                    ui_button(label, data=f"cfg_i_{group}_{n}")
                    for n, label in ((page - 1, "‹ Prev"), (page + 1, "Next ›"))
                    if 0 <= n < pages
                ]
            )
    buttons.append(
        [
            ui_button("Settings", data="cfg_tab_pipeline"),
            ui_button("Close", data="cfg_close"),
        ]
    )
    return text, buttons


def render_settings_panel(tab: str = "pipeline") -> tuple[str, list[list[Any]]]:
    """Render the live dashboard and its mobile keyboard."""
    if tab in ("video", "telegram", "queue", "quality", "profiles", "intel", "maintenance"):
        return intel_panel("video" if tab == "intel" else tab)
    active_tab = tab if tab in VALID_TABS else "pipeline"
    snap = snapshot_runtime_settings()

    tab_labels = [
        ("pipeline", "⚙️ Pipeline"),
        ("media", "🎬 Media"),
        ("uploads", "📤 Uploads"),
        ("guards", "🛡 Guards"),
        ("perf", "⚡ Perf"),
    ]
    tab_btns = [
        ui_button(
            f"• {lbl} •" if t == active_tab else lbl,
            data=f"cfg_tab_{t}",
            style="primary" if t == active_tab else "default",
        )
        for t, lbl in tab_labels
    ]
    # Clean 3 + 2 tab layout for mobile screens
    buttons: list[list[Any]] = [tab_btns[:3], tab_btns[3:]]

    if active_tab == "pipeline":
        from bot.utils.watermark_utils import load_watermark_config

        wm_cfg = load_watermark_config()
        wm_on = bool(wm_cfg.get("enabled", False))
        night_pre = snap.get("night_preset_name") or ""
        night_win = snap.get("night_window") or "01:00-08:00"
        night_lbl = night_pre if night_pre else "OFF"
        html = (
            "<b>⚙️ Live Control Panel — Pipeline</b>\n\n"
            f"• <b>Quiet Mode:</b> <code>{_badge(snap['quiet_mode'])}</code>\n"
            f"• <b>Smart Remux:</b> <code>{_badge(snap['smart_remux'])}</code>\n"
            f"• <b>HW→SW Fallback:</b> <code>{_badge(snap['hw_sw_fallback'])}</code>\n"
            f"• <b>Watermark (/wm):</b> <code>{_badge(wm_on)}</code>\n"
            f"• <b>Night Preset:</b> <code>{html_escape(night_lbl)}</code> "
            f"(<code>{html_escape(night_win)}</code>)\n\n"
            "<i>Tap any control below to apply live — saved across restarts.</i>"
        )
        buttons.append([
            ui_button(f"Quiet: {'ON' if snap['quiet_mode'] else 'OFF'}", data="cfg_tog_quiet_pipeline", style="success" if snap["quiet_mode"] else "default"),
            ui_button(f"Remux: {'ON' if snap['smart_remux'] else 'OFF'}", data="cfg_tog_remux_pipeline", style="success" if snap["smart_remux"] else "default"),
        ])
        buttons.append([
            ui_button(f"HW Fallback: {'ON' if snap['hw_sw_fallback'] else 'OFF'}", data="cfg_tog_hwfb_pipeline", style="success" if snap["hw_sw_fallback"] else "default"),
            ui_button(f"Watermark: {'ON' if wm_on else 'OFF'}", data="cfg_tog_wm_pipeline", style="success" if wm_on else "default"),
        ])
        buttons.append([
            ui_button(f"Night Preset: {night_lbl} ↻", data="cfg_stp_nightpre_pipeline", style="primary" if night_pre else "default"),
            ui_button(f"Night Win: {night_win} ↻", data="cfg_stp_nightwin_pipeline", style="primary" if night_pre else "default"),
        ])
    elif active_tab == "media":
        sa = snap["smart_audio_policy"]
        sa_lbl = {"off": "OFF", "copy_compact": "Copy Compact", "copy_and_surround": "Copy+Surround"}.get(sa, "OFF")
        screens_source = "Encoded" if snap["screenshot_source"] == "encoded" else "Original"
        sheet_source = "Encoded" if snap["contact_sheet_source"] == "encoded" else "Original"
        html = (
            "<b>🎬 Live Control Panel — Media &amp; Previews</b>\n\n"
            f"• <b>Auto-Sample Highlights:</b> <code>{_badge(snap['auto_sample'])}</code>\n"
            f"• <b>Auto Contact Sheet (4x4):</b> <code>{_badge(snap['auto_sheet'])}</code>\n"
            f"• <b>Screenshots Source:</b> <code>{screens_source}</code>\n"
            f"• <b>Contact Sheet Source:</b> <code>{sheet_source}</code>\n"
            f"• <b>Spoiler Privacy Mode:</b> <code>{_badge(snap['spoiler_mode'])}</code>\n"
            f"• <b>Smart Best-Frame Thumb:</b> <code>{_badge(snap['smart_thumb'])}</code>\n"
            f"• <b>Clean Metadata Scrubber:</b> <code>{_badge(snap['clean_metadata'])}</code>\n"
            f"• <b>Smart Audio Policy:</b> <code>{html_escape(sa_lbl)}</code>\n\n"
            "<i>Smart Thumb picks the sharpest frame (&lt;5 MB RAM); Clean Meta keeps chapters &amp; langs.</i>"
        )
        buttons.append([
            ui_button(f"Auto-Sample: {'ON' if snap['auto_sample'] else 'OFF'}", data="cfg_tog_sample_media", style="success" if snap["auto_sample"] else "default"),
            ui_button(f"Auto-Sheet: {'ON' if snap['auto_sheet'] else 'OFF'}", data="cfg_tog_sheet_media", style="success" if snap["auto_sheet"] else "default"),
        ])
        buttons.append([
            ui_button(f"Screenshots: {screens_source} ↻", data="cfg_stp_screensrc_media"),
            ui_button(f"Sheet: {sheet_source} ↻", data="cfg_stp_sheetsrc_media"),
        ])
        buttons.append([
            ui_button(f"Spoiler Mode: {'ON' if snap['spoiler_mode'] else 'OFF'}", data="cfg_tog_spoiler_media", style="success" if snap["spoiler_mode"] else "default"),
            ui_button(f"Smart Thumb: {'ON' if snap['smart_thumb'] else 'OFF'}", data="cfg_tog_sthumb_media", style="success" if snap["smart_thumb"] else "default"),
        ])
        buttons.append([
            ui_button(f"Exact Reuse: {'ON' if snap['reuse_exact_variant'] else 'OFF'}", data="cfg_tog_reusevar_media"),
            ui_button(f"Clean Meta: {'ON' if snap['clean_metadata'] else 'OFF'}", data="cfg_tog_cleanmeta_media", style="success" if snap["clean_metadata"] else "default"),
            ui_button(f"Smart Audio: {sa_lbl} ↻", data="cfg_stp_smartaudio_media", style="primary" if sa != "off" else "default"),
        ])
    elif active_tab == "uploads":
        tgt_str = " + ".join(t.title() for t in snap["upload_targets"])
        html = (
            "<b>📤 Live Control Panel — Uploads</b>\n\n"
            f"• <b>Auto-Split &gt; 1.95 GiB:</b> <code>{_badge(snap['auto_split_2gb'])}</code>\n"
            f"• <b>Upload Targets:</b> <code>{html_escape(tgt_str)}</code>\n\n"
            "<i>Auto-Split losslessly segments &gt;1.95 GiB Telegram outputs while Turbo keeps the full file.</i>"
        )
        buttons.append([
            ui_button(f"Auto-Split 2GB: {'ON' if snap['auto_split_2gb'] else 'OFF'}", data="cfg_tog_split2g_uploads", style="success" if snap["auto_split_2gb"] else "default"),
            ui_button(f"Targets: {tgt_str}", data="cfg_stp_targets_uploads", style="primary"),
        ])
    elif active_tab == "guards":
        stall_s = snap["stall_timeout_sec"]
        stall_lbl = "OFF" if stall_s <= 0 else f"{stall_s // 60}m"
        disk_gb = snap["disk_min_free_gb"]
        disk_lbl = "OFF" if disk_gb <= 0 else f"{disk_gb:g} GB"
        lop = snap["larger_output_policy"]
        lop_lbl = {"warn": "Warn", "upload_original": "Upload Original", "off": "OFF"}.get(lop, "Warn")
        acrf = snap["adaptive_crf_mode"]
        acrf_lbl = {"off": "OFF", "nudge": "Nudge", "nudge_or_skip": "Nudge/Skip"}.get(acrf, "OFF")
        html = (
            "<b>🛡 Live Control Panel — Safety Guards</b>\n\n"
            f"• <b>Size-Bloat Guard:</b> <code>{_badge(snap['bloat_guard'])}</code>\n"
            f"• <b>Larger Output Policy:</b> <code>{html_escape(lop_lbl)}</code>\n"
            f"• <b>Adaptive CRF Pre-Check:</b> <code>{html_escape(acrf_lbl)}</code>\n"
            f"• <b>Stall Watchdog Timeout:</b> <code>{stall_lbl}</code>\n"
            f"• <b>Disk Min Free Guard:</b> <code>{disk_lbl}</code>\n\n"
            "<i>Tap stepper pills to cycle thresholds immediately.</i>"
        )
        buttons.append([
            ui_button(f"Bloat Guard: {'ON' if snap['bloat_guard'] else 'OFF'}", data="cfg_tog_bloat_guards", style="success" if snap["bloat_guard"] else "default"),
            ui_button(f"Larger Out: {lop_lbl} ↻", data="cfg_stp_largerout_guards", style="primary" if lop != "off" else "default"),
        ])
        buttons.append([
            ui_button(f"Adaptive CRF: {acrf_lbl} ↻", data="cfg_stp_acrf_guards", style="primary" if acrf != "off" else "default"),
            ui_button(f"Stall: {stall_lbl} ↻", data="cfg_stp_stall_guards", style="primary"),
        ])
        buttons.append([
            ui_button(f"Disk: {disk_lbl} ↻", data="cfg_stp_disk_guards", style="primary"),
        ])
    else:
        nice_v = snap["ffmpeg_nice"]
        cd_v = snap["inter_job_cooldown_sec"]
        cd_lbl = "0s" if cd_v <= 0 else f"{int(round(cd_v))}s"
        gf_c = snap["getfile_concurrency"]
        pf_m = snap["cache_dl_max_items"]
        hdr_m = snap["hdr_mode"]
        html = (
            "<b>⚡ Live Control Panel — Performance &amp; Video Intelligence</b>\n\n"
            f"• <b>CACHE_DL Prefetch:</b> <code>{_badge(snap['cache_dl'])}</code> (Max: <code>{pf_m}</code>) | "
            f"<b>Upload as Video:</b> <code>{_badge(snap['upload_as_video'])}</code>\n"
            f"• <b>FFmpeg Nice:</b> <code>{nice_v}</code> | "
            f"<b>Inter-Job Cooldown:</b> <code>{cd_lbl}</code> | "
            f"<b>Cgroup Tune:</b> <code>{_badge(snap['auto_cgroup_tune'])}</code>\n"
            f"• <b>GetFile Conc:</b> <code>{gf_c}</code> | "
            f"<b>AIMD Adaptive:</b> <code>{_badge(snap['getfile_adaptive'])}</code>\n"
            f"• <b>HDR→SDR Mode:</b> <code>{html_escape(hdr_m)}</code> | "
            f"<b>Auto-Crop:</b> <code>{_badge(snap['auto_crop'])}</code>\n"
            f"• <b>Pipeline Overlap (3-Stage):</b> <code>{_badge(snap['pipeline_overlap'])}</code>\n\n"
            "<i>Use <code>/settings intel</code> for encoding and queue controls. <code>/settings export</code> or <code>/settings import &lt;json&gt;</code> for backup/restore.</i>"
        )
        buttons.append([
            ui_button(f"CACHE_DL: {'ON' if snap['cache_dl'] else 'OFF'}", data="cfg_tog_cachedl_perf", style="success" if snap["cache_dl"] else "default"),
            ui_button(f"As Video: {'ON' if snap['upload_as_video'] else 'OFF'}", data="cfg_tog_uav_perf", style="success" if snap["upload_as_video"] else "default"),
        ])
        buttons.append([
            ui_button(f"Nice: {nice_v} ↻", data="cfg_stp_nice_perf", style="primary"),
            ui_button(f"Cooldown: {cd_lbl} ↻", data="cfg_stp_cooldown_perf", style="primary"),
        ])
        buttons.append([
            ui_button(f"GetFile: {gf_c} ↻", data="cfg_stp_gfconc_perf", style="primary"),
            ui_button(f"AIMD: {'ON' if snap['getfile_adaptive'] else 'OFF'}", data="cfg_tog_aimd_perf", style="success" if snap["getfile_adaptive"] else "default"),
        ])
        buttons.append([
            ui_button(f"Cgroup Tune: {'ON' if snap['auto_cgroup_tune'] else 'OFF'}", data="cfg_tog_cgtune_perf", style="success" if snap["auto_cgroup_tune"] else "default"),
            ui_button(f"Prefetch Max: {pf_m} ↻", data="cfg_stp_pfmax_perf", style="primary"),
        ])
        buttons.append([
            ui_button(f"HDR: {hdr_m} ↻", data="cfg_stp_hdr_perf", style="primary"),
            ui_button(f"Auto-Crop: {'ON' if snap['auto_crop'] else 'OFF'}", data="cfg_tog_autocrop_perf", style="success" if snap["auto_crop"] else "default"),
        ])
        buttons.append(
            [
                ui_button(
                    f"Pipeline Overlap: {'ON' if snap['pipeline_overlap'] else 'OFF'}",
                    data="cfg_tog_overlap_perf",
                    style="success" if snap["pipeline_overlap"] else "default",
                ),
            ]
        )

    buttons.extend(intel_nav())
    buttons.append([ui_button("✖️ Close", data="cfg_close", style="danger")])
    return html, buttons


async def persist_setting(key, value):
    """Save one Telegram setting. False is a valid setting value."""
    from bot.utils.backup_utils import change_config

    def apply():
        result = update_runtime_setting(key, value, persist=False)
        if save_settings_store() is False:
            raise RuntimeError("Failed to save settings")
        return (result,)

    result, = await change_config("settings", apply)
    return result


async def settings_cmd(event, args, client=None):
    """Open interactive `/settings` v2 live control panel, or `export` / `import <json>` (owner-only)."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)

    raw = str(args or "").strip()
    parts = raw.split(maxsplit=1)
    sub = parts[0].lower() if parts else ""

    if sub == "templates":
        if len(parts) == 1:
            html, buttons = template_panel()
            return await reply_message(event, html, buttons=buttons, parse_mode="html")
        from bot.utils.caption_template import preview_media_template

        key, _, value = parts[1].partition(" ")
        try:
            rendered = preview_media_template(key, value)
        except ValueError as exc:
            return await event.reply(str(exc))
        return await event.reply("<pre>" + html_escape(rendered) + "</pre>", parse_mode="html")
    if sub == "workflow":
        return await profile_cmd(event, parts[1] if len(parts) > 1 else "", client)
    if sub == "web":
        from bot.web import owner_status

        if not getattr(event, "is_private", False) or event.chat_id != event.sender_id:
            return await event.reply("Use /settings web in a private chat with the bot.")
        return await event.reply(owner_status(), parse_mode="html")
    if sub in ("intel", "telegram", "profiles", "maintenance"):
        group = parts[1] if len(parts) > 1 else (sub if sub != "intel" else "video")
        html, buttons = intel_panel(
            group
            if group in ("profiles", "video", "queue", "quality", "maintenance", "telegram")
            else "video"
        )
        return await reply_message(event, html, buttons=buttons, parse_mode="html")
    if sub in ("profile", "reset", "set"):
        pair = parts[1].split(maxsplit=1) if len(parts) > 1 else []
        key = pair[0] if pair else ""
        try:
            if sub == "profile" or (sub == "reset" and key == "intel"):
                name = key if sub == "profile" else "safe_default"
                from bot.utils.backup_utils import change_config
                from bot.utils.operations_audit import actor_scope

                with actor_scope(event.sender_id, "owner"):
                    await change_config("settings", apply_profile, name)
                return await event.reply(f"Applied {name}.")
            if key not in ALLOWLISTED_SETTING_KEYS or (sub == "set" and len(pair) != 2):
                raise ValueError("Use /settings set KEY VALUE or /settings reset KEY")
            value = (
                pair[1]
                if sub == "set"
                else (
                    intel_settings.DEFAULTS[key]
                    if key in intel_settings.DEFAULTS
                    else (_startup_defaults or snapshot_runtime_settings())[key]
                )
            )
            applied = await persist_setting(key, value)
        except (ValueError, TypeError, KeyError) as exc:
            return await event.reply(str(exc))
        return await event.reply(f"{key} = {applied}"[:3500])
    if sub == "export":
        snap = snapshot_runtime_settings()
        payload = json.dumps(snap, indent=2, sort_keys=True)
        if len(html_escape(payload)) > 3800:
            # Keep reply-based restore usable as the settings schema grows.
            # Explicitly version the defaults so imports also restore omitted keys.
            compact = {k: v for k, v in snap.items()
                       if k not in intel_settings.DEFAULTS or v != intel_settings.DEFAULTS[k]}
            compact["_intel_defaults"] = 1
            payload = json.dumps(compact, sort_keys=True, separators=(",", ": "))
        if len(html_escape(payload)) > 3800:
            import io

            with io.BytesIO(json.dumps(snap, sort_keys=True).encode()) as doc:
                doc.name = "settings.json"
                return await event.reply(
                    "Reply with /settings import to restore.", file=doc
                )
        return await reply_message(
            event,
            f"<b>📦 Runtime Settings Export</b>\n<pre><code>{html_escape(payload)}</code></pre>\n"
            f"<i>Restore with <code>/settings import &lt;json&gt;</code>.</i>",
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )

    if sub == "import":
        json_text = parts[1].strip() if len(parts) > 1 else ""
        if not json_text and getattr(event, "is_reply", False):
            try:
                rep = await event.get_reply_message()
                document = getattr(rep, "document", None)
                size = getattr(document, "file_size", None) or getattr(document, "size", None)
                if document and isinstance(size, int) and size <= 2**21:
                    json_text = (await rep.download_media(file=bytes)).decode()
                else:
                    json_text = str(
                        getattr(rep, "raw_text", None)
                        or getattr(rep, "text", None)
                        or ""
                    ).strip()
            except Exception:
                json_text = ""
        # Strip optional markdown code fences
        if json_text.startswith("```") and json_text.endswith("```"):
            inner = json_text[3:-3].strip()
            if inner.lower().startswith("json"):
                inner = inner[4:].strip()
            json_text = inner
        if not json_text:
            return await reply_message(
                event,
                "<b>Usage:</b> <code>/settings import &lt;json&gt;</code> (or reply to a JSON export).",
                quote=True,
                parse_mode="html",
            )
        try:
            parsed = json.loads(json_text)
        except json.JSONDecodeError as exc:
            lbrace = json_text.find("{")
            rbrace = json_text.rfind("}")
            if lbrace != -1 and rbrace > lbrace:
                try:
                    parsed = json.loads(json_text[lbrace : rbrace + 1])
                except json.JSONDecodeError as exc2:
                    return await reply_message(
                        event,
                        f"<b>⚠️ Invalid JSON:</b> <code>{html_escape(str(exc2))}</code>",
                        quote=True,
                        parse_mode="html",
                    )
            else:
                return await reply_message(
                    event,
                    f"<b>⚠️ Invalid JSON:</b> <code>{html_escape(str(exc))}</code>",
                    quote=True,
                    parse_mode="html",
                )
        if not isinstance(parsed, dict):
            return await reply_message(
                event,
                "<b>⚠️ Settings import expects a JSON object (<code>{...}</code>).</b>",
                quote=True,
                parse_mode="html",
            )
        from bot.utils.backup_utils import change_config

        if parsed.pop("_intel_defaults", None) == 1:
            parsed = {**intel_settings.DEFAULTS, **parsed}

        def import_settings():
            applied, ignored = apply_settings_dict(parsed)
            if applied and save_settings_store() is False:
                raise RuntimeError("Failed to save settings")
            return applied, ignored

        applied, ignored = await change_config("settings", import_settings)
        ign_txt = f"\n• <b>Ignored:</b> <code>{html_escape(', '.join(ignored[:10]))}</code>" if ignored else ""
        return await reply_message(
            event,
            f"<b>✅ Imported <code>{len(applied)}</code> setting(s)</b>\n"
            f"• <b>Applied:</b> <code>{html_escape(', '.join(applied) or 'none')}</code>{ign_txt}",
            quote=True,
            parse_mode="html",
        )

    tab = sub if sub in VALID_TABS else "pipeline"
    html, buttons = render_settings_panel(tab)
    return await reply_message(
        event,
        html,
        quote=True,
        buttons=buttons,
        parse_mode="html",
        disable_preview=True,
    )


def handle_settings_callback_action(
    data: str, *, settings_path: str | None = None
) -> tuple[str, str | None, list[list[Any]] | None]:
    """Pure synchronous state transition for `cfg_*` callbacks.

    Returns `(toast_text, updated_html_or_None, updated_buttons_or_None)`.
    """
    raw = str(data or "").strip()
    if raw == "cfg_templates":
        return "Templates", *template_panel()
    if raw.startswith("cfg_template_"):
        from bot.utils.caption_template import TEMPLATE_PRESETS

        try:
            _, _, kind, index = raw.split("_")
            key = kind + "_template"
            value = list(TEMPLATE_PRESETS[key].values())[int(index)]
            update_runtime_setting(key, value, settings_path=settings_path)
        except (ValueError, KeyError, IndexError):
            return "Template preset unavailable", None, None
        return "Template applied", *template_panel()
    if raw.startswith(("cfg_i_", "cfg_cycle_", "cfg_profile_")):
        try:
            toast = "Settings"
            if raw.startswith("cfg_profile_"):
                name = raw.removeprefix("cfg_profile_")
                apply_profile(name, settings_path)
                group, page = "profiles", 0
                toast = f"Applied {name}"
            elif raw.startswith("cfg_cycle_"):
                number, key = raw.removeprefix("cfg_cycle_").split("_", 1)
                group, page = intel_group(key), int(number)
                _, buttons = intel_panel(group, page)
                if not any(
                    raw == get_button_data_str(b) for row in buttons for b in row
                ):
                    raise ValueError("Stale button")
                value = intel_settings.next_value(key, getattr(_bot, key, intel_settings.DEFAULTS[key]))
                update_runtime_setting(key, value, settings_path=settings_path)
                toast = f"{key} = {value}"
            else:
                group, number = raw.removeprefix("cfg_i_").split("_", 1)
                page = int(number)
            return toast, *intel_panel(group, page)
        except (KeyError, ValueError, AttributeError):
            return "Refresh /settings", None, None
    if raw == "cfg_close":
        return "Closed settings panel.", "<b>⚙️ Settings Panel Closed.</b>", []

    if raw.startswith("cfg_tab_"):
        tab = raw[len("cfg_tab_"):]
        if tab not in VALID_TABS:
            tab = "pipeline"
        html, btns = render_settings_panel(tab)
        return f"Switched to {tab.title()}", html, btns

    if raw.startswith("cfg_tog_"):
        rest = raw[len("cfg_tog_"):]
        parts = rest.rsplit("_", 1)
        key = parts[0]
        tab = parts[1] if len(parts) == 2 and parts[1] in VALID_TABS else "pipeline"

        if key == "wm":
            from bot.utils.watermark_utils import (
                is_watermark_configured,
                load_watermark_config,
                save_watermark_config,
            )

            wm_cfg = load_watermark_config()
            want_on = not bool(wm_cfg.get("enabled", False))
            if want_on and not is_watermark_configured(wm_cfg):
                html, btns = render_settings_panel(tab)
                return "Configure /wm text or /wm set first!", html, btns
            wm_cfg["enabled"] = want_on
            save_watermark_config(wm_cfg)
            html, btns = render_settings_panel(tab)
            return f"Watermark {'ON' if wm_cfg['enabled'] else 'OFF'}", html, btns

        spec = _BOOL_KEYS.get(key)
        if not spec:
            return "Unknown setting.", None, None
        canon_key, label, _ = spec
        cur_val = bool(snapshot_runtime_settings().get(canon_key, False))
        new_val = update_runtime_setting(canon_key, not cur_val, persist=True, settings_path=settings_path)
        html, btns = render_settings_panel(tab)
        return f"{label}: {'ON' if new_val else 'OFF'}", html, btns

    if raw.startswith("cfg_stp_"):
        rest = raw[len("cfg_stp_"):]
        parts = rest.rsplit("_", 1)
        key = parts[0]
        tab = parts[1] if len(parts) == 2 and parts[1] in VALID_TABS else "guards"
        snap = snapshot_runtime_settings()

        if key == "stall":
            cur = int(snap["stall_timeout_sec"])
            try:
                nxt = _STALL_STEPS[(_STALL_STEPS.index(cur) + 1) % len(_STALL_STEPS)]
            except ValueError:
                nxt = 300
            update_runtime_setting("stall_timeout_sec", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = "OFF" if nxt <= 0 else f"{nxt // 60}m"
            return f"Stall timeout: {lbl}", html, btns

        if key == "disk":
            cur = float(snap["disk_min_free_gb"])
            idx = 2
            for i, step in enumerate(_DISK_STEPS):
                if abs(step - cur) < 0.05:
                    idx = (i + 1) % len(_DISK_STEPS)
                    break
            nxt = _DISK_STEPS[idx]
            update_runtime_setting("disk_min_free_gb", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = "OFF" if nxt <= 0 else f"{nxt:g} GB"
            return f"Disk guard: {lbl}", html, btns

        if key == "targets":
            cur_t = list(snap["upload_targets"])
            try:
                nxt_t = _UPLOAD_TARGET_STEPS[(_UPLOAD_TARGET_STEPS.index(cur_t) + 1) % len(_UPLOAD_TARGET_STEPS)]
            except ValueError:
                nxt_t = ["telegram"]
            update_runtime_setting("upload_targets", list(nxt_t), persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"Targets: {', '.join(nxt_t)}", html, btns

        if key == "nice":
            cur = int(snap["ffmpeg_nice"])
            try:
                nxt = _NICE_STEPS[(_NICE_STEPS.index(cur) + 1) % len(_NICE_STEPS)]
            except ValueError:
                nxt = 15
            update_runtime_setting("ffmpeg_nice", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"FFmpeg Nice: {nxt}", html, btns

        if key == "cooldown":
            cur = float(snap["inter_job_cooldown_sec"])
            idx = 0
            for i, step in enumerate(_COOLDOWN_STEPS):
                if abs(step - cur) < 0.5:
                    idx = (i + 1) % len(_COOLDOWN_STEPS)
                    break
            nxt = _COOLDOWN_STEPS[idx]
            update_runtime_setting("inter_job_cooldown_sec", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"Inter-job cooldown: {int(nxt)}s", html, btns

        if key == "gfconc":
            cur = int(snap["getfile_concurrency"])
            try:
                nxt = _GF_CONC_STEPS[(_GF_CONC_STEPS.index(cur) + 1) % len(_GF_CONC_STEPS)]
            except ValueError:
                nxt = 2
            update_runtime_setting("getfile_concurrency", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"GetFile Concurrency: {nxt}", html, btns

        if key == "hdr":
            cur = str(snap["hdr_mode"])
            try:
                nxt = _HDR_MODE_STEPS[(_HDR_MODE_STEPS.index(cur) + 1) % len(_HDR_MODE_STEPS)]
            except ValueError:
                nxt = "auto"
            update_runtime_setting("hdr_mode", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"HDR Mode: {nxt}", html, btns

        if key == "largerout":
            cur = normalize_larger_output_policy(snap.get("larger_output_policy"))
            try:
                nxt = _LARGER_OUTPUT_STEPS[(_LARGER_OUTPUT_STEPS.index(cur) + 1) % len(_LARGER_OUTPUT_STEPS)]
            except ValueError:
                nxt = "warn"
            update_runtime_setting("larger_output_policy", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = {"warn": "Warn", "upload_original": "Upload Original", "off": "OFF"}.get(nxt, nxt)
            return f"Larger output policy: {lbl}", html, btns

        if key in ("screensrc", "sheetsrc"):
            setting = "screenshot_source" if key == "screensrc" else "contact_sheet_source"
            value = intel_settings.next_value(setting, snap[setting])
            update_runtime_setting(setting, value, settings_path=settings_path)
            return f"Preview source: {value.title()}", *render_settings_panel(tab)

        if key == "smartaudio":
            cur = normalize_smart_audio_policy(snap.get("smart_audio_policy"))
            try:
                nxt = _SMART_AUDIO_STEPS[(_SMART_AUDIO_STEPS.index(cur) + 1) % len(_SMART_AUDIO_STEPS)]
            except ValueError:
                nxt = "off"
            update_runtime_setting("smart_audio_policy", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = {"off": "OFF", "copy_compact": "Copy Compact", "copy_and_surround": "Copy+Surround"}.get(nxt, nxt)
            return f"Smart audio policy: {lbl}", html, btns

        if key == "acrf":
            cur = normalize_adaptive_crf_mode(snap.get("adaptive_crf_mode"))
            try:
                nxt = _ADAPTIVE_CRF_STEPS[(_ADAPTIVE_CRF_STEPS.index(cur) + 1) % len(_ADAPTIVE_CRF_STEPS)]
            except ValueError:
                nxt = "off"
            update_runtime_setting("adaptive_crf_mode", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = {"off": "OFF", "nudge": "Nudge", "nudge_or_skip": "Nudge/Skip"}.get(nxt, nxt)
            return f"Adaptive CRF mode: {lbl}", html, btns

        if key == "nightpre":
            cur = str(snap.get("night_preset_name") or "").strip().lower()
            try:
                nxt = _NIGHT_PRESET_STEPS[(_NIGHT_PRESET_STEPS.index(cur) + 1) % len(_NIGHT_PRESET_STEPS)]
            except ValueError:
                nxt = ""
            update_runtime_setting("night_preset_name", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"Night preset: {nxt or 'OFF'}", html, btns

        if key == "nightwin":
            cur = str(snap.get("night_window") or "01:00-08:00").strip()
            try:
                nxt = _NIGHT_WINDOW_STEPS[(_NIGHT_WINDOW_STEPS.index(cur) + 1) % len(_NIGHT_WINDOW_STEPS)]
            except ValueError:
                nxt = _NIGHT_WINDOW_STEPS[0]
            update_runtime_setting("night_window", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"Night window: {nxt}", html, btns

        if key == "pfmax":
            cur = int(snap["cache_dl_max_items"])
            try:
                nxt = _PF_MAX_STEPS[(_PF_MAX_STEPS.index(cur) + 1) % len(_PF_MAX_STEPS)]
            except ValueError:
                nxt = 2
            update_runtime_setting("cache_dl_max_items", nxt, persist=True, settings_path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"Prefetch Max Items: {nxt}", html, btns

    return "Unknown setting action.", None, None


async def handle_settings_callback(client, query):
    """Callback entrypoint for `cfg_*` inline buttons (owner-only)."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_owner(user_id):
        return await safe_callback_answer(query, "Owner only!", show_alert=True)

    if data.startswith("cfg_qe_"):
        from bot.workers.handlers.queue_edit import queue_edit_callback

        return await queue_edit_callback(query, data)
    from bot.utils.backup_utils import change_config
    from bot.utils.operations_audit import actor_scope

    with actor_scope(user_id, "owner"):
        toast, html, btns = await change_config("settings", handle_settings_callback_action, data)
    await safe_callback_answer(query, toast)
    if html is not None:
        await edit_message(
            query,
            html,
            buttons=btns if btns is not None else [],
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )


def template_panel():
    from bot.utils.caption_template import TEMPLATE_PRESETS, preview_media_template

    text = ["<b>Media templates</b>"]
    buttons = []
    for key, presets in TEMPLATE_PRESETS.items():
        title = key.removesuffix("_template")
        try:
            preview = preview_media_template(key, getattr(_bot, key, ""))
        except ValueError as exc:
            preview = str(exc)
        text.append(f"<b>{title.title()}</b>\n<pre>{html_escape(preview)[:1300]}</pre>")
        buttons.append([
            ui_button(f"{title.title()} · {label}", data=f"cfg_template_{title}_{index}")
            for index, label in enumerate(presets)
        ])
    text.append(
        "Preview with <code>/settings templates KEY TEMPLATE</code>. "
        "Apply with <code>/settings set KEY TEMPLATE</code>."
    )
    buttons.append([ui_button("Settings", data="cfg_tab_pipeline")])
    return "\n\n".join(text), buttons


async def profile_cmd(event, args, client=None):
    """Use /profile list|save|apply|delete|export|import to manage named workflows."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    from bot.utils.backup_utils import change_config

    action, _, value = str(args or "").strip().partition(" ")
    if not action or action == "list":
        text, buttons = intel_panel("profiles")
        return await reply_message(event, text, buttons=buttons, parse_mode="html")
    if action == "export":
        import io

        payload = json.dumps(getattr(_bot, "workflow_profiles", {}), ensure_ascii=False, indent=2)
        with io.BytesIO(payload.encode()) as doc:
            doc.name = "workflow-profiles.json"
            return await event.reply("Reply with /profile import to restore these workflows.", file=doc)
    try:
        if action in ("save", "delete"):
            await change_config("settings", change_workflow_profiles, action, name=value)
        elif action == "import":
            if not value and getattr(event, "is_reply", False):
                reply = await event.get_reply_message()
                document = getattr(reply, "document", None)
                if 0 < (getattr(document, "size", 0) or 0) <= 256 * 1024:
                    value = (await reply.download_media(bytes)).decode("utf-8")
            await change_config("settings", change_workflow_profiles, action, profiles=json.loads(value))
        else:
            from bot.utils.operations_audit import actor_scope

            with actor_scope(event.sender_id, "owner"):
                await change_config("settings", apply_profile, value if action == "apply" else action)
    except (ValueError, TypeError, KeyError) as exc:
        return await event.reply(str(exc))
    return await event.reply("Workflow profiles updated.")
