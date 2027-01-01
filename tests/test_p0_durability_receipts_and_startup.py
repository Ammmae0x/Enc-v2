"""Regression tests for P0 durability: startup SIGTERM guard, split-part key
normalization, exact-generation retirement guard, post-delivery forward
isolation, cached-variant ambiguous receipt retention, and checkpoint retry
exhaustion."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.utils import db_utils, local_db_utils, quarantine_utils
from bot.workers.auto import transcode as tc_mod
from bot.workers.auto import transcode_delivery, transcode_download, transcode_retry
from bot.workers.uploaders import coordinator, receipts


@pytest.mark.asyncio
async def test_startup_sigterm_before_loads_does_not_wipe_quarantine_or_settings(monkeypatch):
    """SIGTERM after signal handler registration but before settings/quarantine load must not flush empty state."""
    orig_q = dict(_bot.quarantine)
    orig_shut = _bot.shutting_down
    orig_db = conf.DATABASE_URL
    settings_saved = []
    quarantine_saved = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_startup_downloads():
        entered.set()
        await release.wait()

    def fake_save_settings(*_a, **_kw):
        settings_saved.append(True)
        return True

    def fake_quarantine_commit(data, *_a, **_kw):
        quarantine_saved.append(dict(data))
        return True

    monkeypatch.setattr(conf, "DATABASE_URL", "")
    monkeypatch.setattr(db_utils, "database", "")
    monkeypatch.setattr(db_utils, "buffered_config_write", lambda _m, fn, *a, **kw: fn(*a, **kw))
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(db_utils, "unhydrated_queue_stores", lambda: [])
    monkeypatch.setattr(db_utils, "flush_mongo_mirrors", AsyncMock(return_value=True))
    monkeypatch.setattr(local_db_utils, "is_store_unhydrated", lambda _s: False)
    monkeypatch.setattr(quarantine_utils, "commit", fake_quarantine_commit)
    monkeypatch.setattr(quarantine_utils, "load", lambda: None)
    monkeypatch.setattr("bot.workers.handlers.settings.save_settings_store", fake_save_settings)
    monkeypatch.setattr("bot.workers.handlers.settings.init_settings_on_startup", lambda: None)
    monkeypatch.setattr("bot.workers.handlers.e_callbacks.log_callback_registry", lambda: None)
    monkeypatch.setattr("bot.utils.download_utils.startup_downloads", slow_startup_downloads)
    monkeypatch.setattr(after_mod, "prune_duplicate_queue_on_boot", AsyncMock())
    monkeypatch.setattr(after_mod, "init_encode_window_on_startup", lambda: None)
    monkeypatch.setattr(after_mod, "init_daily_digest_on_startup", lambda: None)
    monkeypatch.setattr(after_mod.scheduler, "start", lambda: None)
    monkeypatch.setattr("bot.web.start_dashboard", AsyncMock())

    _bot.quarantine = {}
    _bot.shutting_down = False
    monkeypatch.setattr(after_mod, "_terminating", False)
    monkeypatch.setattr(after_mod, "_shutdown_flush_failed", False)
    monkeypatch.setattr(after_mod, "_startup_settings_pending", False)
    monkeypatch.setattr(after_mod, "_startup_quarantine_pending", False)

    startup_task = asyncio.create_task(after_mod.on_startup())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await after_mod.on_termination(exit_process=False, send_goodbye=False)
        assert settings_saved == [], "on_termination flushed uninitialized settings during startup"
        assert quarantine_saved == [], "on_termination flushed empty quarantine before load_quarantine()"
    finally:
        release.set()
        startup_task.cancel()
        try:
            await startup_task
        except BaseException:
            pass
        _bot.quarantine = orig_q
        _bot.shutting_down = orig_shut
        conf.DATABASE_URL = orig_db


def test_split_checkpoint_normalizes_json_string_part_keys(monkeypatch, tmp_path):
    """JSON-restored string keys in split.parts must match integer part indices on resume."""
    qid = (10, 42)
    monkeypatch.setitem(_bot.queue, qid, ["video.mkv", (1, None), (0, 0, ("tg", "None"), 0, (False, None))])
    monkeypatch.setitem(_bot.queue_meta, qid, {})
    dr = receipts.DeliveryReceipts(qid, "recipe-1", 0, None)
    key = dr._key("telegram", 100)
    monkeypatch.setitem(
        _bot.queue_meta,
        qid,
        {
            receipts._FIELD: {
                key: {
                    "pending": True,
                    "selection": None,
                    "destination": "telegram",
                    "split": {
                        "fingerprint": [1000, 2000],
                        "count": 2,
                        "parts": {"1": 501},
                    },
                }
            }
        },
    )
    ckpt = dr.split_checkpoint(100)
    assert ckpt is not None
    normalized = receipts.normalize_split_parts(ckpt["parts"])
    assert normalized == {1: 501}
    assert 1 in normalized
    assert receipts.normalize_split_parts({"0": 9001}) == {0: 9001}

    part2 = tmp_path / "part2.mkv"
    part2.write_bytes(b"ok")
    assert coordinator._remaining_split_parts_exist(["/nonexistent/part1.mkv", str(part2)], {"1": 501}) is True


@pytest.mark.asyncio
async def test_forward_isolates_lookup_error_after_delivery(monkeypatch):
    """Uncaught lookup/parse errors in forward_() must not bubble out and trigger post-delivery retry."""
    errors = []

    async def log_err(exc):
        errors.append(exc)

    monkeypatch.setattr(
        tc_mod,
        "get_queue",
        lambda: {
            (1, 1): ["first.mkv", (1, None), ("v", "f", ("tg", "None"), None, (False, None))],
            (1, 2): ["only_name"],
        },
    )
    monkeypatch.setattr(tc_mod, "get_bqueue", lambda: {})
    monkeypatch.setattr(tc_mod, "logger", log_err)
    monkeypatch.setattr(tc_mod.tg_gate, "execute", AsyncMock(return_value=None))

    await transcode_delivery.forward_(
        "name", None, None, None, "f\ndisable\ndisable", None, None, None,
        queue_id=(1, 1), remaining_jobs=1, current_name="name",
        fchannel=123, fbanner=False, fsticker="sticker-id", fcodec="",
    )
    assert errors, "Expected malformed queue lookup error to be logged and isolated"


@pytest.mark.asyncio
async def test_deliver_cached_variant_ambiguous_error_keeps_receipt_pending(monkeypatch):
    """An RPC exception during send_cached_media must leave delivery_receipts_v1 pending for reconciliation."""
    msg = SimpleNamespace(
        id=9,
        chat=SimpleNamespace(id=4),
        video=SimpleNamespace(file_unique_id="src-uid"),
        document=None,
        empty=False,
        media=True,
        message_thread_id=None,
        has_protected_content=False,
    )
    qid = (4, 9)
    orig_q = dict(_bot.queue)
    orig_m = dict(_bot.queue_meta)
    orig_b = dict(_bot.batch_queue)
    orig_paused = list(_bot.paused)
    _bot.paused.clear()
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.queue[qid] = ["ep.mkv", (123456, msg), ("v", "f", ("tg", "None"), None, (False, None))]
    _bot.queue_meta[qid] = {}

    async def boom(*_a, **_kw):
        raise TimeoutError("ambiguous RPC timeout after send")

    try:
        monkeypatch.setattr(coordinator, "deliver_cached_variant", boom)
        monkeypatch.setattr(tc_mod, "save2db", AsyncMock(return_value=True))
        monkeypatch.setattr(tc_mod, "get_var", lambda _k: False)
        monkeypatch.setattr(tc_mod.asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(_bot, "reuse_exact_variant", True)
        monkeypatch.setattr(tc_mod, "_resolve_encode_template", lambda *_a: ("n", "p", "cmd"))
        monkeypatch.setattr(tc_mod, "exact_variant_recipe", lambda *_a: "recipe-x")
        monkeypatch.setattr(tc_mod, "ejob", MagicMock(busy=False, pending=lambda: None, jobs=lambda: 1))
        monkeypatch.setattr(tc_mod.einfo, "queue_id", None)
        monkeypatch.setattr(tc_mod.einfo, "uri", None)
        monkeypatch.setattr(tc_mod.einfo, "batch", None)
        monkeypatch.setattr(tc_mod.einfo, "qbit", False)
        monkeypatch.setattr(tc_mod.einfo, "select", None)
        monkeypatch.setattr(
            "bot.utils.history_utils.lookup_exact_variant_receipt",
            lambda *_a, **_kw: {"recipe_fp": "recipe-x", "tg_chat_id": 4, "is_split": False, "tg_file_id": "fid"},
        )
        monkeypatch.setattr(tc_mod.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner")))
        monkeypatch.setattr(tc_mod.tg_gate, "send_status_message", AsyncMock(return_value=None))
        monkeypatch.setattr(tc_mod, "get_disk_guard_status", lambda: {"ok": True, "free_gb": 50.0})
        monkeypatch.setattr("bot.utils.disk_governor.minimum_free_gib", lambda: 0)
        monkeypatch.setattr(tc_mod, "downloader", MagicMock(side_effect=AssertionError("Must not re-download after ambiguous cached send")))
        monkeypatch.setattr("bot.utils.journal_utils.load_valid_checkpoint", lambda *_a, **_kw: None)

        ctx = tc_mod.TranscodeJob()
        ctx.post_encode_stages = ("ENCODED",)
        ctx._pass_idx = 0
        ctx._id = "job-1"
        res = await transcode_download.acquire(ctx)
        assert res is None
        assert receipts.needs_reconciliation(_bot.queue_meta.get(qid)) is True
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_m)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(orig_b)
        _bot.paused[:] = orig_paused


@pytest.mark.asyncio
async def test_checkpoint_deferred_exhaustion_records_failure_and_retires(monkeypatch):
    """When CheckpointDeferred exhausts MAX_JOB_RETRIES, the job must be recorded failed and retired."""
    from bot.utils.journal_utils import CheckpointDeferred

    qid = (5, 10)
    msg = SimpleNamespace(id=10, chat=SimpleNamespace(id=5), video=SimpleNamespace(file_unique_id="u"), document=None, empty=False, media=True)
    orig_q = dict(_bot.queue)
    orig_paused = list(_bot.paused)
    _bot.paused.clear()
    _bot.queue.clear()
    _bot.queue[qid] = ["ep.mkv", (123456, msg), ("v", "f", ("tg", "None"), None, (False, None))]
    recorded = []
    retired = []

    async def fail_rec(*args, **kwargs):
        recorded.append((args, kwargs))

    async def do_retire(ctx):
        retired.append(ctx.queue_id)

    try:
        monkeypatch.setattr(tc_mod, "get_var", lambda _k: False)
        monkeypatch.setattr(tc_mod, "ejob", MagicMock(busy=False, pending=lambda: None, jobs=lambda: 1))
        monkeypatch.setattr(tc_mod.einfo, "queue_id", None)
        monkeypatch.setattr(tc_mod.einfo, "uri", None)
        monkeypatch.setattr(tc_mod.einfo, "batch", None)
        monkeypatch.setattr(tc_mod.einfo, "qbit", False)
        monkeypatch.setattr(tc_mod.einfo, "select", None)
        monkeypatch.setattr("bot.utils.journal_utils.load_valid_checkpoint", lambda *_a, **_kw: {"stage": "DOWNLOADED", "dl_path": "/tmp/x.mkv"})
        monkeypatch.setattr("bot.utils.journal_utils.verify_checkpoint_integrity", AsyncMock(side_effect=CheckpointDeferred("busy")))
        monkeypatch.setattr(tc_mod, "schedule_retry", AsyncMock(return_value=False))
        monkeypatch.setattr(tc_mod, "record_failure", fail_rec)
        monkeypatch.setattr(tc_mod, "retire_job", do_retire)
        monkeypatch.setattr(tc_mod.asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(tc_mod, "file_exists", lambda _p: True)

        ctx = tc_mod.TranscodeJob()
        ctx.post_encode_stages = ("ENCODED",)
        ctx._pass_idx = 0
        ctx._id = "job-ckpt"
        await transcode_download.acquire(ctx)
        assert len(recorded) == 1
        assert retired == [qid]
        assert ctx.keep_journal_ckpt is False
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.paused[:] = orig_paused
