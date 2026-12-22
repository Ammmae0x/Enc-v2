"""
Pytest configuration and fixtures.
"""

import asyncio
import logging
import os
import sys

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from yarl import URL

# Ensure required environment variables for bot config exist during tests
os.environ.setdefault("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
os.environ.setdefault("APP_ID", "123456")
os.environ.setdefault("API_HASH", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("OWNER", "123456789")
os.environ.setdefault("TELEGRAM_MIN_REQUEST_INTERVAL", "0.0")
os.environ.setdefault("TELEGRAM_REQUEST_JITTER", "0.0")
os.environ.setdefault("TELEGRAM_CONTROL_BURST_LIMIT", "1")
os.environ.setdefault("MAX_CONCURRENT_TRANSMISSIONS", "4")
os.environ.setdefault("TELEGRAM_DOWNLOAD_CONCURRENCY", "2")
os.environ.setdefault("TELEGRAM_UPLOAD_CONCURRENCY", "2")
os.environ.setdefault("TELEGRAM_GETFILE_CONCURRENCY", "4")
os.environ.setdefault("TELEGRAM_GETFILE_MIN_INTERVAL", "0.0")

# Prevent bot/__init__.py's logging.basicConfig(handlers=[RotatingFileHandler(...)])
# from leaking an unattached/unclosed Logs.txt FileHandler when pytest has already
# attached its own root logging handlers before importing `bot`.
if "bot" not in sys.modules:
    _root_logger = logging.getLogger()
    _saved_root_handlers = list(_root_logger.handlers)
    _root_logger.handlers.clear()
    try:
        import bot as _bot_pkg  # noqa: F401
    finally:
        for _h in list(_root_logger.handlers):
            if isinstance(_h, logging.FileHandler):
                _root_logger.removeHandler(_h)
                try:
                    _h.close()
                except Exception:
                    pass
        for _h in _saved_root_handlers:
            if _h not in _root_logger.handlers:
                _root_logger.addHandler(_h)


_ORIG_AIOHTTP_REQUEST = aiohttp.ClientSession._request
_LOCAL_TEST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def pytest_sessionfinish(session, exitstatus):
    """Close any FileHandlers (e.g. Logs.txt RotatingFileHandler) left on root logger."""
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if isinstance(handler, logging.FileHandler):
            root_logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass


@pytest.fixture(autouse=True)
def _isolate_global_bot_state(tmp_path, monkeypatch):
    """Isolate mutable bot singletons and local persistence paths per test to prevent leaks/spins."""
    from bot.config import _bot, conf
    from bot.utils import (
        ani_utils,
        autorule_utils,
        backup_utils,
        compare_utils,
        http_pool,
        intel_settings,
        journal_utils,
        local_db_utils,
        media_profile,
        preset_utils,
        quarantine_utils,
        queue_query,
        sub_utils,
        track_utils,
        watermark_utils,
    )
    from bot.utils.tg_gate import tg_media_gate
    from bot.workers.auto import pipeline, schedule, transcode
    from bot.workers.downloaders import dl_helpers
    from bot.workers.handlers import settings

    async def _guarded_aiohttp_request(self, method, str_or_url, *args, **kwargs):
        try:
            host = (URL(str(str_or_url)).host or "").lower()
        except Exception:
            host = ""
        if host and host not in _LOCAL_TEST_HOSTS:
            raise aiohttp.ClientConnectionError(
                f"Blocked outbound HTTP request to {host!r} during offline unit test"
            )
        return await _ORIG_AIOHTTP_REQUEST(self, method, str_or_url, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", _guarded_aiohttp_request)

    orig_cache_max = conf.CACHE_DL_MAX_ITEMS
    orig_cgtune = conf.AUTO_CGROUP_TUNE
    orig_pipeline_overlap = conf.PIPELINE_OVERLAP
    orig_larger_output_policy = getattr(conf, "LARGER_OUTPUT_POLICY", "warn")
    orig_smart_audio_policy = getattr(conf, "SMART_AUDIO_POLICY", "off")
    orig_adaptive_crf_mode = getattr(conf, "ADAPTIVE_CRF_MODE", "off")
    orig_night_preset_name = getattr(conf, "NIGHT_PRESET_NAME", "")
    orig_night_window = getattr(conf, "NIGHT_WINDOW", "01:00-08:00")
    orig_smart_thumb = getattr(conf, "SMART_THUMB", False)
    orig_clean_metadata = getattr(conf, "CLEAN_METADATA", False)

    monkeypatch.setattr(local_db_utils, "_sqlite_closed", False)
    for attr in ("local_qdb", "local_qdb2", "local_qmdb", "local_rdb", "local_udb", "local_hdb", "local_cdb", "local_tdb"):
        orig = getattr(local_db_utils, attr, None)
        if isinstance(orig, str) and orig:
            monkeypatch.setattr(local_db_utils, attr, str(tmp_path / os.path.basename(orig)))

    for mod, attr in (
        (transcode, "FAILED_JOBS_FILE"),
        (journal_utils, "JOURNAL_FILE"),
        (settings, "SETTINGS_FILE"),
        (preset_utils, "PRESETS_FILE"),
        (schedule, "WINDOW_FILE"),
        (watermark_utils, "WATERMARK_FILE"),
        (autorule_utils, "AUTORULES_FILE"),
        (backup_utils, "AUTORULES_FILE"),
    ):
        orig = getattr(mod, attr, None)
        if isinstance(orig, str) and orig:
            monkeypatch.setattr(mod, attr, str(tmp_path / os.path.basename(orig)))
    monkeypatch.setattr(backup_utils, "PRE_CLEAR_BACKUP_DIR", str(tmp_path / "pre_clear_backups"))

    monkeypatch.setattr(quarantine_utils, "STORE", tmp_path / ".quarantine.json")
    monkeypatch.setattr(_bot, "quarantine", {})
    for key, default in intel_settings.DEFAULTS.items():
        monkeypatch.setattr(_bot, key, default)
    for key, default in (("quick_streak", 0), ("draining", False), ("drain_owner", None)):
        monkeypatch.setattr(_bot, key, default)

    def _reset_state():
        _bot.paused.clear()
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.batch_queue.clear()
        _bot.job_map_overrides.clear()
        _bot.failed_jobs.clear()
        _bot.track_policy.clear()
        _bot.shutting_down = False
        _bot.cached = False
        _bot.encode_window = None
        _bot.digest_time = getattr(conf, "DAILY_DIGEST_TIME", "")
        _bot.quiet_mode = getattr(conf, "QUIET_MODE", False)
        _bot.caption_template = ""
        _bot.clean_filename_enabled = False
        _bot.last_caption_context = None
        _bot.larger_output_policy = "warn"
        _bot.smart_audio_policy = "off"
        _bot.adaptive_crf_mode = "off"
        _bot.night_preset_name = ""
        _bot.night_window = "01:00-08:00"
        _bot.smart_thumb = False
        _bot.clean_metadata = False
        _bot.reuse_exact_variant = False
        _bot.reused_variants = 0
        _bot.run_session = None
        conf.CACHE_DL_MAX_ITEMS = orig_cache_max
        conf.AUTO_CGROUP_TUNE = orig_cgtune
        conf.PIPELINE_OVERLAP = orig_pipeline_overlap
        conf.LARGER_OUTPUT_POLICY = orig_larger_output_policy
        conf.SMART_AUDIO_POLICY = orig_smart_audio_policy
        conf.ADAPTIVE_CRF_MODE = orig_adaptive_crf_mode
        conf.NIGHT_PRESET_NAME = orig_night_preset_name
        conf.NIGHT_WINDOW = orig_night_window
        conf.SMART_THUMB = orig_smart_thumb
        conf.CLEAN_METADATA = orig_clean_metadata
        for dyn_attr in ("cache_dl_max_items", "auto_cgroup_tune", "pipeline_overlap"):
            if hasattr(_bot, dyn_attr):
                delattr(_bot, dyn_attr)
        pipeline.upload_pipeline.reset()
        compare_utils.reset_compare_state()
        sub_utils.reset_pending_hardsub_files()
        transcode._job_attempts.clear()
        transcode._scope_cooldowns.clear()
        transcode._scope_reentry.clear()
        try:
            transcode.ejob.reset(force=True)
        except NotImplementedError:
            pass
        transcode.einfo.reset()
        media_profile.clear_media_profile_cache()
        tg_media_gate.reset()
        queue_query.clear_queue_undo_snapshot()
        ani_utils.clear_ani_cache()
        track_utils._TRACK_SESSIONS.clear()
        track_utils._SESSION_SEQ = 0
        reaper = getattr(track_utils, "_REAPER_TASK", None)
        if reaper is not None and not reaper.done():
            try:
                reaper.cancel()
            except Exception:
                pass
        track_utils._REAPER_TASK = None
        dl_helpers.prefetch_manager.ready.clear()
        dl_helpers.prefetch_manager.in_flight.clear()
        dl_helpers.prefetch_manager.stage_paths.clear()
        dl_helpers._cache_task = None
        dl_helpers._cache_dashboard_binding = None
        dl_helpers._cache_dl_path = None
        dl_helpers._cache_stage_path = None
        dl_helpers._cache_target_qid = None
        dl_helpers._self_cached_qid = None
        sess = getattr(http_pool, "_session", None)
        if sess is not None and not getattr(sess, "closed", True):
            conn = getattr(sess, "_connector", None)
            if conn is not None and not getattr(conn, "closed", True):
                try:
                    conn._close()
                except Exception:
                    pass
            try:
                sess._connector = None
            except Exception:
                pass
        http_pool._session = None
        http_pool._session_loop = None

    _reset_state()
    yield
    _reset_state()


@pytest_asyncio.fixture(autouse=True)
async def reset_tg_gate(_isolate_global_bot_state):
    """Ensure TelegramGate, upload_pipeline, http_pool, and track_utils async resources close cleanly inside the loop."""
    from bot.utils import http_pool, track_utils
    from bot.utils.tg_gate import tg_gate
    from bot.workers.auto import pipeline as auto_pipeline

    tg_gate.reset()
    yield
    worker_task = getattr(auto_pipeline.upload_pipeline, "_worker_task", None)
    if worker_task is not None and not worker_task.done():
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and getattr(worker_task, "get_loop", lambda: None)() is running_loop:
            try:
                await auto_pipeline.upload_pipeline.shutdown(timeout=0.5, preserve_checkpoints=False)
            except Exception:
                pass
    auto_pipeline.upload_pipeline.reset()
    tg_gate.reset()
    track_utils._TRACK_SESSIONS.clear()
    track_utils._SESSION_SEQ = 0
    reaper = getattr(track_utils, "_REAPER_TASK", None)
    if reaper is not None and not reaper.done():
        reaper.cancel()
        try:
            await reaper
        except (asyncio.CancelledError, Exception):
            pass
    track_utils._REAPER_TASK = None
    had_session = getattr(http_pool, "_session", None) is not None
    await http_pool.close_http_session()
    if had_session:
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def aiohttp_server():
    """
    Self-contained fixture to spin up a real local test aiohttp server.
    """
    runners = []

    async def _make_server(app: web.Application):
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        class TestServer:
            def make_url(self, path: str = "") -> str:
                return f"http://127.0.0.1:{port}{path}"

        runners.append(runner)
        return TestServer()

    yield _make_server

    for runner in runners:
        try:
            await runner.cleanup()
        except Exception:
            pass



@pytest.fixture
def healthy_pipeline_disk(monkeypatch):
    """Opt-in healthy storage for mocked media pipelines not testing disk admission."""
    monkeypatch.setattr("bot.workers.auto.transcode.get_disk_guard_status",
                        lambda *args, **kwargs: {"ok": True, "free_gb": 50.0})
