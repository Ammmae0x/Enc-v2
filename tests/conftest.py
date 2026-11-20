"""
Pytest configuration and fixtures.
"""

import os
import pytest
import pytest_asyncio
from aiohttp import web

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
        journal_utils,
        local_db_utils,
        media_profile,
        preset_utils,
        queue_query,
        sub_utils,
        watermark_utils,
    )
    from bot.utils.tg_gate import tg_media_gate
    from bot.workers.auto import pipeline, schedule, transcode
    from bot.workers.downloaders import dl_helpers
    from bot.workers.handlers import settings

    orig_cache_max = conf.CACHE_DL_MAX_ITEMS
    orig_cgtune = conf.AUTO_CGROUP_TUNE
    orig_pipeline_overlap = conf.PIPELINE_OVERLAP

    for attr in ("local_qdb", "local_qdb2", "local_qmdb", "local_rdb", "local_udb", "local_hdb", "local_cdb"):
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
        conf.CACHE_DL_MAX_ITEMS = orig_cache_max
        conf.AUTO_CGROUP_TUNE = orig_cgtune
        conf.PIPELINE_OVERLAP = orig_pipeline_overlap
        for dyn_attr in ("cache_dl_max_items", "auto_cgroup_tune", "pipeline_overlap"):
            if hasattr(_bot, dyn_attr):
                delattr(_bot, dyn_attr)
        pipeline.upload_pipeline.reset()
        compare_utils.reset_compare_state()
        sub_utils.reset_pending_hardsub_files()
        transcode._job_attempts.clear()
        try:
            transcode.ejob.reset(force=True)
        except NotImplementedError:
            pass
        transcode.einfo.reset()
        media_profile.clear_media_profile_cache()
        tg_media_gate.reset()
        queue_query.clear_queue_undo_snapshot()
        ani_utils.clear_ani_cache()
        dl_helpers.prefetch_manager.ready.clear()
        dl_helpers.prefetch_manager.in_flight.clear()
        dl_helpers.prefetch_manager.stage_paths.clear()
        dl_helpers._cache_task = None
        dl_helpers._cache_dl_path = None
        dl_helpers._cache_stage_path = None
        dl_helpers._cache_target_qid = None
        dl_helpers._self_cached_qid = None
        sess = getattr(http_pool, "_session", None)
        if sess is not None and not getattr(sess, "closed", True):
            try:
                sess._connector = None  # prevent cross-loop close errors after loop teardown
            except Exception:
                pass
        http_pool._session = None
        http_pool._session_loop = None

    _reset_state()
    yield
    _reset_state()


@pytest_asyncio.fixture(autouse=True)
async def reset_tg_gate():
    """Ensure TelegramGate singleton state does not leak across tests."""
    from bot.utils.tg_gate import tg_gate
    tg_gate.reset()
    yield
    tg_gate.reset()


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
