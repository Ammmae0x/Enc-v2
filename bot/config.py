#    This file is part of the Encoder distribution.
#    Copyright (c) 2021 Danish_00, Nubuki-all
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation, version 3.
#
#    This program is distributed in the hope that it will be useful, but
#    WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
#    General Public License for more details.
#
# License can be found in <
# https://github.com/Nubuki-all/Enc/blob/main/License> .
import os
import sys
import traceback

from decouple import config


def is_railway_environment() -> bool:
    """Return True when running inside a Railway deployment container."""
    return bool(
        (os.environ.get("RAILWAY_ENVIRONMENT") or "").strip()
        or (os.environ.get("RAILWAY_PROJECT_ID") or "").strip()
        or (os.environ.get("RAILWAY_SERVICE_ID") or "").strip()
    )


class Config:
    def __init__(self):
        try:
            self.WEB_DASHBOARD_TOKEN = config("WEB_DASHBOARD_TOKEN", default="").strip()
            enabled = config("WEB_DASHBOARD_ENABLED", default="").strip().lower()
            self.WEB_DASHBOARD_ENABLED = "pytest" not in sys.modules and (
                enabled == "true" if enabled else True
            )
            web_port = config("WEB_DASHBOARD_PORT", default=os.environ.get("PORT", "8080"))
            try:
                self.WEB_DASHBOARD_PORT = int(web_port)
                if not 1 <= self.WEB_DASHBOARD_PORT <= 65535:
                    self.WEB_DASHBOARD_PORT = 8080
            except ValueError:
                self.WEB_DASHBOARD_PORT = 8080
            self.ADL_TIMEOUT = config("ARIA2_DL_TIMEOUT", default=0, cast=int)
            self.ALWAYS_DEPLOY_LATEST = config(
                "ALWAYS_DEPLOY_LATEST", default=False, cast=bool
            )
            self.ALLOW_ACTION = config("ALLOW_ACTION", default=True, cast=bool)
            self.AUTO_SAMPLE = config("AUTO_SAMPLE", default=False, cast=bool)
            self.AUTO_SAMPLE_ARGS = config(
                "AUTO_SAMPLE_ARGS", default="-res 480 -q 32 -preset superfast -fps 24", cast=str
            )
            self.AUTO_SAMPLE_MIN_DURATION = config(
                "AUTO_SAMPLE_MIN_DURATION", default=90, cast=int
            )
            self.AUTO_SHEET = config("AUTO_SHEET", default=False, cast=bool)
            self.APP_ID = config("APP_ID", cast=int)
            self.API_HASH = config("API_HASH")
            self.ARIA2_PORT = config("ARIA2_PORT", default=6800, cast=int)
            self.BOT_TOKEN = config("BOT_TOKEN")
            self.CACHE_DL = config("CACHE_DL", default=False, cast=bool)
            self.CACHE_DL_MAX_ITEMS = max(
                1, min(5, config("CACHE_DL_MAX_ITEMS", default=2, cast=int))
            )
            self.CAP_DECO = config("CAP_DECO", default="✧")
            self.C_LINK = config("C_LINK", default="@ANi_MiNE")
            self.CMD_SUFFIX = config("CMD_SUFFIX", default="")
            self.COMP_MODE = config("COMPATIBILITY_MODE", default=True, cast=bool)
            self.CUSTOM_RENAME = config("CUSTOM_RENAME", default=None)
            self.DATABASE_URL = config("DATABASE_URL", default=None)
            self.DBNAME = config("DBNAME", default="ENC")
            self.DEV = config("DEV", default=0, cast=int)
            self.DISPLAY_TIMEZONE = config(
                "DISPLAY_TIMEZONE", default="Africa/Cairo", cast=str
            )
            self.DL_STUFF = config("DL_STUFF", default=None)
            self.DUMP_CHANNEL = config("DUMP_CHANNEL", default=0, cast=int)
            self.DUMP_LEECH = config("DUMP_LEECH", default=True, cast=bool)
            self.DYNO = config("DYNO", default=None)
            self.ENCODER = config("ENCODER", default=None)
            self.EXT_CAP = config("EXTENDED_CAPTIONS", default=True, cast=bool)
            self.FBANNER = config("FBANNER", default=False, cast=bool)
            self.FCHANNEL = config("FCHANNEL", default=0, cast=int)
            self.FCHANNEL_STAT = config("FCHANNEL_STAT", default=0, cast=int)
            self.FCODEC = config("FCODEC", default=None)
            self.FFMPEG = config(
                "FFMPEG",
                default='ffmpeg -i "{}" -preset ultrafast -c:v libx265 -crf 27 -map 0:v -c:a aac -map 0:a -c:s copy -map 0:s? "{}"',
            )
            self.FFMPEG2 = config("FFMPEG2", default=None)
            self.FFMPEG3 = config("FFMPEG3", default=None)
            self.FFMPEG4 = config("FFMPEG4", default=None)
            self.FINISHED_PROGRESS_STR = config("FINISHED_PROGRESS_STR", default="█")
            self.FL_CAP = config("FILENAME_AS_CAPTION", default=False, cast=bool)
            self.FS_THRESHOLD = config("FLOOD_SLEEP_THRESHOLD", default=600, cast=int)
            self.FSTICKER = config("FSTICKER", default=None)
            self.HW_SW_FALLBACK = config("HW_SW_FALLBACK", default=True, cast=bool)
            self.LOCK_ON_STARTUP = config("LOCK_ON_STARTUP", default=False, cast=bool)
            self.LOG_CHANNEL = config("LOG_CHANNEL", default=0, cast=int)
            self.LOG_LEVEL = config("LOG_LEVEL", default="INFO", cast=str)
            self.LOG_VERBOSE = config("LOG_VERBOSE", default=False, cast=bool)
            self.LOGS_IN_CHANNEL = config("LOGS_IN_CHANNEL", default=False, cast=bool)
            self.SHOW_FINISH_CLOCK = config(
                "SHOW_FINISH_CLOCK", default=True, cast=bool
            )
            self.MI_CAP = config("MI_IN_CAPTION", default=True, cast=bool)
            self.MUX_ARGS = config("MUX_ARGS", default=None)
            self.NO_BANNER = config("NO_BANNER", default=False, cast=bool)
            self.NO_TEMP_PM = config("NO_TEMP_PM", default=False, cast=bool)
            self.OVR = config("OVR", default=None)
            self.OWNER = config("OWNER")
            self.PAUSE_ON_DL_INFO = config("PODI", default=True, cast=bool)
            self.QDL_TIMEOUT = config("QBIT_DL_TIMEOUT", default=0, cast=int)
            self.QBIT_PORT = config("QBIT_PORT", default=8090, cast=int)
            self.QBIT_PORT2 = config("QBIT_PORT2", default=9090, cast=int)
            self.QBIT_TIMEOUT = config("QBIT_TIMEOUT", default=20, cast=int)
            self.RELEASER = config("RELEASER", default="A-M|ANi-MiNE")
            self.REPORT_FAILED = config("REPORT_FAILED", default=True, cast=bool)
            self.REPORT_FAILED_DL = config("REPORT_FAILED_DL", default=False, cast=bool)
            self.REPORT_FAILED_ENC = config(
                "REPORT_FAILED_ENC", default=False, cast=bool
            )
            self.RSS_CHAT = config("RSS_CHAT", default=0, cast=str)
            self.RSS_DELAY = config("RSS_DELAY", default=60, cast=int)
            self.RSS_DIRECT = config("RSS_DIRECT", default=True, cast=bool)
            self.REUSE_EXACT_VARIANT = config("REUSE_EXACT_VARIANT", default=False, cast=bool)
            self.SMART_REMUX_IF_MATCH = config(
                "SMART_REMUX_IF_MATCH", default=False, cast=bool
            )
            self.SMART_REMUX_MAX_KBPS = max(
                0, config("SMART_REMUX_MAX_KBPS", default=2500, cast=int)
            )
            self.SMART_REMUX_MAX_HEIGHT = max(
                0, config("SMART_REMUX_MAX_HEIGHT", default=1080, cast=int)
            )
            self.TELEGRAPH_API = config(
                "TELEGRAPH_API", default="https://api.telegra.ph"
            )
            self.TELEGRAPH_AUTHOR = config("TELEGRAPH_AUTHOR", default=None)
            self.TEMP_USER = config("TEMP_USERS", default="")
            self.TG_DL_CLIENT = config("TG_DL_CLIENT", default="wzgram")
            self.TG_UL_CLIENT = config("TG_UL_CLIENT", default="wzgram")
            self.THUMB = config("THUMBNAIL", default=None)
            self.UN_FINISHED_PROGRESS_STR = config(
                "UN_FINISHED_PROGRESS_STR", default="░"
            )
            self.UAV = config("UPLOAD_AS_VIDEO", default=False, cast=bool)
            self.USE_ANILIST = config("USE_ANILIST", default=True, cast=bool)
            self.USE_CAPTION = config("USE_CAPTION", default=True, cast=bool)
            self.UVS = config("UPLOAD_VIDEO_AS_SPOILER", default=False, cast=bool)
            self.WORKERS = max(2, config("WORKERS", default=8, cast=int))
            # --- Telegram Media Plane Concurrency Configuration ---
            self.MAX_CONCURRENT_TRANSMISSIONS = max(
                1,
                min(
                    16,
                    config(
                        "MAX_CONCURRENT_TRANSMISSIONS", default=2, cast=int
                    ),
                ),
            )
            self.TELEGRAM_DOWNLOAD_CONCURRENCY = max(
                1,
                min(
                    10,
                    config(
                        "TELEGRAM_DOWNLOAD_CONCURRENCY", default=1, cast=int
                    ),
                ),
            )
            self.TELEGRAM_UPLOAD_CONCURRENCY = max(
                1,
                min(
                    10,
                    config(
                        "TELEGRAM_UPLOAD_CONCURRENCY", default=2, cast=int
                    ),
                ),
            )
            self.TELEGRAM_GETFILE_CONCURRENCY = max(
                1,
                min(
                    8,
                    config(
                        "TELEGRAM_GETFILE_CONCURRENCY", default=2, cast=int
                    ),
                ),
            )
            self.TELEGRAM_GETFILE_MIN_INTERVAL = max(
                0.0,
                min(
                    2.0,
                    config(
                        "TELEGRAM_GETFILE_MIN_INTERVAL", default=0.08, cast=float
                    ),
                ),
            )
            self.TELEGRAM_GETFILE_ADAPTIVE = config(
                "TELEGRAM_GETFILE_ADAPTIVE", default=True, cast=bool
            )
            self.TELEGRAM_GETFILE_MAX_INTERVAL = max(
                self.TELEGRAM_GETFILE_MIN_INTERVAL,
                min(
                    10.0,
                    config(
                        "TELEGRAM_GETFILE_MAX_INTERVAL", default=1.5, cast=float
                    ),
                ),
            )
            self.TELEGRAM_GETFILE_RECOVERY_STREAK = max(
                1,
                min(
                    500,
                    config(
                        "TELEGRAM_GETFILE_RECOVERY_STREAK", default=20, cast=int
                    ),
                ),
            )

            # --- Telegram Rate Limiting & Pacing Configuration ---
            self.TELEGRAM_MIN_REQUEST_INTERVAL = max(
                0.0,
                min(
                    10.0,
                    config(
                        "TELEGRAM_MIN_REQUEST_INTERVAL",
                        default=config("TELEGRAM_CONTROL_MIN_INTERVAL", default=2.0, cast=float),
                        cast=float,
                    ),
                ),
            )
            self.TELEGRAM_CONTROL_MIN_INTERVAL = self.TELEGRAM_MIN_REQUEST_INTERVAL
            self.TELEGRAM_REQUEST_JITTER = max(
                0.0,
                min(
                    2.0,
                    config(
                        "TELEGRAM_REQUEST_JITTER",
                        default=config("TELEGRAM_CONTROL_JITTER", default=0.25, cast=float),
                        cast=float,
                    ),
                ),
            )
            self.TELEGRAM_CONTROL_JITTER = self.TELEGRAM_REQUEST_JITTER
            self.TELEGRAM_CONTROL_BURST_LIMIT = max(
                1,
                min(
                    10,
                    config(
                        "TELEGRAM_CONTROL_BURST_LIMIT", default=1, cast=int
                    ),
                ),
            )
            self.TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL = max(
                0.0,
                min(
                    120.0,
                    config(
                        "TELEGRAM_MESSAGE_EDIT_MIN_INTERVAL", default=30.0, cast=float
                    ),
                ),
            )
            self.TELEGRAM_PROGRESS_MIN_INTERVAL = max(
                0.0,
                min(
                    120.0,
                    config(
                        "TELEGRAM_PROGRESS_MIN_INTERVAL", default=30.0, cast=float
                    ),
                ),
            )
            self.PROGRESS_UPDATE_INTERVAL = max(
                0.0,
                min(
                    120.0,
                    config(
                        "PROGRESS_UPDATE_INTERVAL", default=30.0, cast=float
                    ),
                ),
            )
            self.PROGRESS_INITIAL_DELAY = max(
                0.0,
                min(
                    30.0,
                    config(
                        "PROGRESS_INITIAL_DELAY", default=2.0, cast=float
                    ),
                ),
            )
            self.PROGRESS_DEDUPLICATE = config(
                "PROGRESS_DEDUPLICATE", default=True, cast=bool
            )
            self.PROGRESS_DROP_STALE_UPDATES = config(
                "PROGRESS_DROP_STALE_UPDATES", default=True, cast=bool
            )
            self.PROGRESS_FORCE_FINAL_UPDATE = config(
                "PROGRESS_FORCE_FINAL_UPDATE", default=True, cast=bool
            )
            self.PROGRESS_MIN_PERCENT_DIFF = max(
                0.0,
                min(
                    50.0,
                    config(
                        "PROGRESS_MIN_PERCENT_DIFF", default=1.0, cast=float
                    ),
                ),
            )

            # --- Direct Multi-Destination Upload Configuration ---
            raw_upload_targets = config("UPLOAD_TARGETS", default=None)
            legacy_upload_mode = config("UPLOAD_MODE", default="telegram", cast=str).strip().lower()

            if raw_upload_targets:
                # Comma-separated list: "telegram,turbo"
                parsed_targets = [
                    t.strip().lower() for t in raw_upload_targets.split(",") if t.strip()
                ]
                # Remove duplicates while preserving order
                seen = set()
                targets = []
                for t in parsed_targets:
                    if t in ("telegram", "turbo") and t not in seen:
                        seen.add(t)
                        targets.append(t)
                self.UPLOAD_TARGETS = targets if targets else ["telegram"]
            else:
                # Fallback to legacy UPLOAD_MODE
                if legacy_upload_mode == "both":
                    self.UPLOAD_TARGETS = ["telegram", "turbo"]
                elif legacy_upload_mode == "turbo":
                    self.UPLOAD_TARGETS = ["turbo"]
                else:
                    self.UPLOAD_TARGETS = ["telegram"]

            # Keep legacy UPLOAD_MODE property consistent
            if set(self.UPLOAD_TARGETS) == {"telegram", "turbo"}:
                self.UPLOAD_MODE = "both"
            elif self.UPLOAD_TARGETS == ["turbo"]:
                self.UPLOAD_MODE = "turbo"
            else:
                self.UPLOAD_MODE = "telegram"

            # TurboViPlay Direct Web Upload Config
            self.TURBO_API_KEY = config("TURBO_API_KEY", default=None)
            self.TURBO_FOLDER_ID = config(
                "TURBO_FOLDER_ID",
                default=config("TURBO_FOLDER_NAME", default=None),
            )
            self.TURBO_FOLDER_NAME = self.TURBO_FOLDER_ID  # Backward compatibility alias

            # Power-User Disk Guard & Quiet Mode Configuration
            try:
                self.DISK_MIN_FREE_GB = max(0.0, float(config("DISK_MIN_FREE_GB", default=2.0)))
            except (ValueError, TypeError):
                self.DISK_MIN_FREE_GB = 2.0
            self.QUIET_MODE = config("QUIET_MODE", default=False, cast=bool)
            self.QUIET_DASHBOARD = config("QUIET_DASHBOARD", default=True, cast=bool)
            self.AUTO_SPLIT_2GB = config("AUTO_SPLIT_2GB", default=True, cast=bool)
            self.ENCODE_SHM_ENABLED = config("ENCODE_SHM_ENABLED", default=True, cast=bool)
            self.ENCODE_SHM_MAX_MB = config("ENCODE_SHM_MAX_MB", default=96, cast=int)
            self.AUTO_CGROUP_TUNE = config("AUTO_CGROUP_TUNE", default=True, cast=bool)
            self.PIPELINE_OVERLAP = config("PIPELINE_OVERLAP", default=False, cast=bool)
            self.HDR_MODE = str(config("HDR_MODE", default="auto", cast=str) or "auto").strip().lower()
            self.AUTO_CROP = config("AUTO_CROP", default=False, cast=bool)
            self.DAILY_DIGEST_TIME = str(config("DAILY_DIGEST_TIME", default="", cast=str) or "").strip()
            self.BLOAT_GUARD = config("BLOAT_GUARD", default=False, cast=bool)
            self.SMART_THUMB = config("SMART_THUMB", default=False, cast=bool)
            self.CLEAN_METADATA = config("CLEAN_METADATA", default=False, cast=bool)
            _raw_lop = str(config("LARGER_OUTPUT_POLICY", default="warn", cast=str) or "warn").strip().lower()
            self.LARGER_OUTPUT_POLICY = _raw_lop if _raw_lop in ("warn", "upload_original", "off") else "warn"
            try:
                self.MAX_OUTPUT_RATIO = max(
                    0.5, min(2.0, float(config("MAX_OUTPUT_RATIO", default=0.98)))
                )
            except (ValueError, TypeError):
                self.MAX_OUTPUT_RATIO = 0.98
            _raw_sa = str(config("SMART_AUDIO_POLICY", default="off", cast=str) or "off").strip().lower()
            self.SMART_AUDIO_POLICY = (
                _raw_sa if _raw_sa in ("off", "copy_compact", "copy_and_surround") else "off"
            )
            _raw_acrf = str(config("ADAPTIVE_CRF_MODE", default="off", cast=str) or "off").strip().lower()
            self.ADAPTIVE_CRF_MODE = (
                _raw_acrf if _raw_acrf in ("off", "nudge", "nudge_or_skip") else "off"
            )
            self.NIGHT_PRESET_NAME = str(config("NIGHT_PRESET_NAME", default="", cast=str) or "").strip().lower()
            if self.NIGHT_PRESET_NAME in ("off", "none", "false", "0"):
                self.NIGHT_PRESET_NAME = ""
            self.NIGHT_WINDOW = str(config("NIGHT_WINDOW", default="01:00-08:00", cast=str) or "01:00-08:00").strip() or "01:00-08:00"
            self.ENCODE_WINDOW = str(config("ENCODE_WINDOW", default="") or "").strip()
            try:
                self.STALL_TIMEOUT_SEC = max(0, int(config("STALL_TIMEOUT_SEC", default=300)))
            except (ValueError, TypeError):
                self.STALL_TIMEOUT_SEC = 300
            self.IS_RAILWAY = is_railway_environment()
            _default_cooldown = 15.0 if self.IS_RAILWAY else 0.0
            try:
                self.FFMPEG_NICE = max(0, min(19, int(config("FFMPEG_NICE", default=15))))
            except (ValueError, TypeError):
                self.FFMPEG_NICE = 15
            try:
                self.INTER_JOB_COOLDOWN_SEC = max(
                    0.0, min(300.0, float(config("INTER_JOB_COOLDOWN_SEC", default=_default_cooldown)))
                )
            except (ValueError, TypeError):
                self.INTER_JOB_COOLDOWN_SEC = _default_cooldown
            try:
                _raw_max_hist = str(config("MAX_HISTORY_RECORDS", default=2000)).strip()
                self.MAX_HISTORY_RECORDS = (
                    max(200, min(10000, int(_raw_max_hist))) if _raw_max_hist else 2000
                )
            except (ValueError, TypeError):
                self.MAX_HISTORY_RECORDS = 2000

            # Validation & Diagnostics
            if "turbo" in self.UPLOAD_TARGETS and not self.TURBO_API_KEY:
                print("WARNING: 'turbo' is in UPLOAD_TARGETS but TURBO_API_KEY is not set.")

        except Exception:
            print("Environment vars Missing; or")
            print("Something went wrong:")
            print(traceback.format_exc())
            exit()


class Runtime_Config:
    def __init__(self):
        from bot.utils.intel_settings import CONTENT_FLAGS, CONTENT_LIMITS, DEFAULTS, validate

        self.__dict__.update(DEFAULTS)
        for key in (*CONTENT_FLAGS, *CONTENT_LIMITS, "queue_scheduler"):
            value = validate(key, config(key.upper(), default=DEFAULTS[key]))
            setattr(self, key, value)
            setattr(conf, key.upper(), value)
        self.draining = False
        self.drain_owner = None
        self.pause_after_current = False
        self.quick_streak = 0
        self.quarantine = {}
        self.aria2 = None
        self.auto_sample = False
        self.auto_sample_min_duration = None
        self.auto_sheet = False
        self.auto_split_2gb = True
        self.bloat_guard = False
        self.smart_thumb = False
        self.clean_metadata = False
        self.larger_output_policy = "warn"
        self.smart_audio_policy = "off"
        self.adaptive_crf_mode = "off"
        self.night_preset_name = ""
        self.night_window = "01:00-08:00"
        self.run_session = None
        self.batch_ing = []
        self.batch_queue = {}
        self.cached = False
        self.cached_dl = False
        self.custom_rename = None
        self.display_additional_dl_info = False
        self.docker_deployed = False
        self.e_cancel = {}
        self.encode_window = None
        self.encode_history = {
            "total_jobs": 0,
            "total_input_bytes": 0,
            "total_output_bytes": 0,
            "total_elapsed_s": 0.0,
            "records": [],
        }
        self.failed_jobs = []
        self.group_enc = False
        self.groupenc = []
        self.hw_sw_fallback = True
        self.max_output_ratio = 0.98
        self.job_map_overrides = {}
        self.max_message_length = 4096
        self.only_owner_pm = False
        self.pause_status = 0
        self.paused = []
        self.pending_next_map = None
        self.preview_batch = {}
        self.preview_list = []
        self.queue = {}
        self.queue_meta = {}
        self.queue_version = 0
        self.queue_status = []
        self.queue_manage_msgs = set()
        self.shutting_down = False
        self.quiet_mode = False
        self.quiet_dashboard = True
        self.quiet_stats = {
            "ok": 0,
            "failed": 0,
            "saved_bytes": 0,
            "started_at": None,
            "dashboard_msg": None,
            "last_dash_edit": 0.0,
            "last_milestone_total": 0,
        }
        self.hdr_mode = "auto"
        self.auto_crop = False
        self.digest_time = ""
        self.caption_template = ""
        self.clean_filename_enabled = False
        self.last_caption_context = None
        self.track_policy = {}
        self.last_encode_diff = None
        self.recent_encode_diffs = []
        self.r_queue = []
        self.repo_branch = None
        self.report_failed_dl = False
        self.report_failed_enc = False
        self.rss_dict = {}
        self.rss_ran_once = False
        self.sas = False
        self.smart_remux = False
        self.sqs = False
        self.stall_timeout_sec = 300
        self.ffmpeg_nice = 15
        self.inter_job_cooldown_sec = 0.0
        self.started = False
        self.temp_only_in_group = False
        self.temp_users = []
        self.u_cancel = []
        self.version2 = []


conf = Config()
IS_RAILWAY = conf.IS_RAILWAY
_bot = Runtime_Config()
_bot.auto_sample = getattr(conf, "AUTO_SAMPLE", False)
_bot.auto_sheet = getattr(conf, "AUTO_SHEET", False)
_bot.auto_split_2gb = getattr(conf, "AUTO_SPLIT_2GB", True)
_bot.disk_min_free_gb = getattr(conf, "DISK_MIN_FREE_GB", 2.0)
_bot.spoiler_mode = getattr(conf, "UVS", False)
_bot.hw_sw_fallback = getattr(conf, "HW_SW_FALLBACK", True)
_bot.smart_remux = getattr(conf, "SMART_REMUX_IF_MATCH", False)
_bot.quiet_mode = getattr(conf, "QUIET_MODE", False)
_bot.quiet_dashboard = getattr(conf, "QUIET_DASHBOARD", True)
_bot.bloat_guard = getattr(conf, "BLOAT_GUARD", False)
_bot.larger_output_policy = getattr(conf, "LARGER_OUTPUT_POLICY", "warn")
_bot.max_output_ratio = getattr(conf, "MAX_OUTPUT_RATIO", 0.98)
_bot.stall_timeout_sec = getattr(conf, "STALL_TIMEOUT_SEC", 300)
_bot.ffmpeg_nice = getattr(conf, "FFMPEG_NICE", 15)
_bot.inter_job_cooldown_sec = getattr(conf, "INTER_JOB_COOLDOWN_SEC", 0.0)
_bot.hdr_mode = getattr(conf, "HDR_MODE", "auto")
_bot.auto_crop = getattr(conf, "AUTO_CROP", False)
_bot.digest_time = getattr(conf, "DAILY_DIGEST_TIME", "")
_bot.smart_thumb = getattr(conf, "SMART_THUMB", False)
_bot.clean_metadata = getattr(conf, "CLEAN_METADATA", False)
_bot.smart_audio_policy = getattr(conf, "SMART_AUDIO_POLICY", "off")
_bot.adaptive_crf_mode = getattr(conf, "ADAPTIVE_CRF_MODE", "off")
_bot.night_preset_name = getattr(conf, "NIGHT_PRESET_NAME", "")
_bot.night_window = getattr(conf, "NIGHT_WINDOW", "01:00-08:00")
