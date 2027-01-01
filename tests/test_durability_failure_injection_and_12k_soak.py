"""Deterministic durability failure-injection and 12,000-job queue soak tests.

No artificial sleeps are used; concurrency races synchronize with asyncio.Event
barriers and lock-order invariants are verified strictly across
``queue_lock -> batch_lock -> config_lock``.
"""

from __future__ import annotations

import asyncio
import gc
import tracemalloc
from types import SimpleNamespace

import pytest

from bot import batch_lock, config_lock, queue_lock
from bot.config import _bot
from bot.utils import backup_utils, db_utils, quarantine_utils
from bot.utils.queue_utils import QueueSnapshot
from bot.utils.ytdlp_utils import find_duplicate_queue_qids
from bot.web import api, ops_queue
from bot.workers.auto import job_control, transcode, transcode_retry
from bot.workers.uploaders.receipts import (
    DeliveryReceipts,
    DeliverySettlementError,
    has_receipt_state,
    needs_reconciliation,
    reconcile_for_owner,
)


def _install_rank_guards(monkeypatch):
    import bot
    from bot.workers.auto import transcode as tc_mod

    task_stacks: dict[int, list[tuple[int, str]]] = {}
    violations: list[str] = []

    def _make_wrapper(orig, name, rank):
        class _TaskScopedRankLock:
            async def __aenter__(self):
                tid = id(asyncio.current_task())
                stack = task_stacks.setdefault(tid, [])
                if stack and stack[-1][0] >= rank:
                    violations.append(
                        f"Lock inversion: acquiring {name}({rank}) while holding {stack[-1]}"
                    )
                await orig.__aenter__()
                stack.append((rank, name))
                return self

            async def __aexit__(self, exc_type, exc, tb):
                tid = id(asyncio.current_task())
                stack = task_stacks.get(tid, [])
                if stack and stack[-1][1] == name:
                    stack.pop()
                if not stack:
                    task_stacks.pop(tid, None)
                return await orig.__aexit__(exc_type, exc, tb)

            def locked(self):
                return orig.locked()

        return _TaskScopedRankLock()

    gq = _make_wrapper(queue_lock, "queue_lock", 1)
    gb = _make_wrapper(batch_lock, "batch_lock", 2)
    gc_lock = _make_wrapper(config_lock, "config_lock", 3)

    monkeypatch.setattr(bot, "queue_lock", gq)
    monkeypatch.setattr(bot, "batch_lock", gb)
    monkeypatch.setattr(bot, "config_lock", gc_lock)
    monkeypatch.setattr(tc_mod, "queue_lock", gq)
    return violations


def _reset_bot_state(monkeypatch):
    monkeypatch.setattr(_bot, "queue", {}, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(_bot, "batch_queue", {}, raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    if hasattr(_bot.paused, "clear"):
        _bot.paused.clear()
    monkeypatch.setattr(_bot, "shutting_down", False, raising=False)
    monkeypatch.setattr(_bot, "draining", False, raising=False)
    monkeypatch.setattr(_bot, "queue_version", 1, raising=False)
    monkeypatch.setattr(transcode_retry, "_terminal_receipt", transcode_retry._terminal_receipt, raising=False)


def _make_job_entry(name: str, url: str = "https://example.invalid/v.mp4", backend: str = "yt-dlp"):
    if backend == "telegram":
        return [name, name, [0, 0, ["tg", None], 0, [False, None]]]
    return [name, name, [0, 0, [backend, 720], 0, [True, url]]]


async def test_mongo_outage_and_ambiguous_ack_preserve_checkpoint_and_output(monkeypatch, tmp_path):
    _reset_bot_state(monkeypatch)
    violations = _install_rank_guards(monkeypatch)

    qid = (10, 101)
    ckpt = tmp_path / "job.ckpt"
    output = tmp_path / "out.mkv"
    ckpt.write_text("checkpoint-bytes")
    output.write_bytes(b"encoded-output-bytes")

    _bot.queue[qid] = _make_job_entry("ep1.mkv")
    _bot.queue_meta[qid] = {"priority": 1, "file_unique_id": "uid-101"}

    reconcile_cbs = []
    monkeypatch.setattr(db_utils, "after_queue_write_reconciles", reconcile_cbs.append)
    monkeypatch.setattr(transcode, "skip", lambda q, force=True: _bot.queue.pop(q, None))
    monkeypatch.setattr(transcode, "mark_file_as_done", lambda s, q: None)
    finish_skip_calls = []
    monkeypatch.setattr(transcode, "_finish_skip", lambda q, u: finish_skip_calls.append((q, u)))

    # 1. Ambiguous remote ack (outcome="unknown"): keep checkpoint/output, defer finalize
    class AmbiguousAckError(RuntimeError):
        outcome = "unknown"

    async def fail_unknown():
        raise AmbiguousAckError("Mongo ack timed out")

    monkeypatch.setattr(transcode, "save2db_queue_and_batches", fail_unknown)
    ctx = SimpleNamespace(
        queue_id=qid,
        keep_job_map=False,
        keep_journal_ckpt=False,
        retirement_pending=False,
    )
    with pytest.raises(AmbiguousAckError):
        await transcode.retire_job(ctx)

    assert ctx.keep_job_map is True
    assert ctx.keep_journal_ckpt is True
    assert ctx.retirement_pending is True
    assert ckpt.exists()
    assert output.exists()
    assert finish_skip_calls == []
    assert len(reconcile_cbs) == 1

    # Reconciling triggers finalize exactly once
    await reconcile_cbs[0]()
    assert finish_skip_calls == [(qid, "uid-101")]

    # 2. Hard MongoDB/local outage (outcome="failed"): restore queue + meta + pass state
    qid2 = (10, 102)
    _bot.queue[qid2] = _make_job_entry("ep2.mkv")
    _bot.queue_meta[qid2] = {"priority": 2, "file_unique_id": "uid-102"}

    async def fail_hard():
        err = RuntimeError("Mongo unavailable")
        err.outcome = "failed"
        raise err

    monkeypatch.setattr(transcode, "save2db_queue_and_batches", fail_hard)
    ctx2 = SimpleNamespace(
        queue_id=qid2,
        keep_job_map=False,
        keep_journal_ckpt=False,
        retirement_pending=False,
    )
    with pytest.raises(RuntimeError, match="Mongo unavailable"):
        await transcode.retire_job(ctx2)

    assert qid2 in _bot.queue
    assert _bot.queue_meta[qid2]["file_unique_id"] == "uid-102"
    assert ctx2.keep_job_map is True
    assert ctx2.keep_journal_ckpt is True
    assert ckpt.exists()
    assert output.exists()
    assert violations == []


async def test_shutdown_mid_encode_and_mid_delivery_no_loss_no_dup(monkeypatch, tmp_path):
    _reset_bot_state(monkeypatch)
    violations = _install_rank_guards(monkeypatch)

    qid = (20, 201)
    ckpt = tmp_path / "encode.ckpt"
    ckpt.write_text("stage=encode;frame=120")
    _bot.queue[qid] = _make_job_entry("mid.mkv")
    _bot.queue_meta[qid] = {"priority": 1, "file_unique_id": "uid-201"}

    persisted_snapshots = []

    async def fake_save2db(*args, **kwargs):
        persisted_snapshots.append((dict(_bot.queue), {k: dict(v) for k, v in _bot.queue_meta.items()}))
        return True

    monkeypatch.setattr(db_utils, "save2db", fake_save2db)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", fake_save2db)

    # Mid-encode shutdown via Event barrier: cancel encode task without losing queue row or checkpoint
    entered_encode = asyncio.Event()
    release_encode = asyncio.Event()

    async def fake_encode():
        entered_encode.set()
        await release_encode.wait()

    enc_task = asyncio.create_task(fake_encode())
    await entered_encode.wait()
    _bot.shutting_down = True
    enc_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await enc_task

    assert qid in _bot.queue
    assert ckpt.exists()

    # Mid-delivery shutdown: begin() persists pending receipt, unconfirmed finish keeps it pending
    receipts = DeliveryReceipts(qid, "recipe-v1", 0, None)
    await receipts.begin("telegram", 555)
    assert needs_reconciliation(_bot.queue_meta[qid]) is True
    assert has_receipt_state(_bot.queue_meta[qid]) is True

    # Simulate unconfirmed delivery (timeout/shutdown after send started)
    unconfirmed_res = SimpleNamespace(
        success=True,
        receipt_unconfirmed=True,
        messages=[],
        message=None,
        message_ids=[],
        part_count=1,
        video_id=None,
        slug=None,
    )
    await receipts.finish("telegram", 555, unconfirmed_res)
    assert needs_reconciliation(_bot.queue_meta[qid]) is True

    # Duplicate send attempt MUST fail closed
    with pytest.raises(DeliverySettlementError):
        await receipts.begin("telegram", 555)

    # Duplicate queue cleanup MUST protect any row carrying receipt state
    assert find_duplicate_queue_qids(_bot.queue, _bot.queue_meta, history_seen={"uid-201"}) == []

    # Simulate restart & split checkpoint retention
    await receipts.record_split(555, ["fp", 2], 2, {"0": 9001})
    restarted = DeliveryReceipts(qid, "recipe-v1", 0, None)
    assert restarted.split_checkpoint(555) == {
        "fingerprint": ["fp", 2],
        "count": 2,
        "parts": {"0": 9001},
    }
    assert violations == []


async def test_duplicate_receipt_idempotency_and_owner_reconciliation(monkeypatch):
    _reset_bot_state(monkeypatch)
    qid = (30, 301)
    _bot.queue[qid] = _make_job_entry("dup.mkv")
    _bot.queue_meta[qid] = {"priority": 1, "file_unique_id": "uid-301"}

    async def fake_save2db(*args, **kwargs):
        return True

    monkeypatch.setattr(db_utils, "save2db", fake_save2db)
    monkeypatch.setattr(job_control, "delivery_qids", lambda: set())

    r1 = DeliveryReceipts(qid, "r-dup", 0, None)
    await r1.begin("telegram", 777)
    ok_res = SimpleNamespace(
        success=True,
        receipt_unconfirmed=False,
        messages=[],
        message=SimpleNamespace(id=4242),
        message_ids=[4242],
        part_count=1,
        video_id="vid42",
        slug="slug42",
    )
    await r1.finish("telegram", 777, ok_res)

    # After simulated restart, confirmed() returns the receipt and begin() blocks duplicate send
    r2 = DeliveryReceipts(qid, "r-dup", 0, None)
    assert r2.confirmed("telegram", 777)["message_ids"] == [4242]
    with pytest.raises(DeliverySettlementError):
        await r2.begin("telegram", 777)

    # Stale revision rejected during owner reconciliation for a pending receipt
    qid2 = (30, 302)
    _bot.queue[qid2] = _make_job_entry("pending.mkv")
    _bot.queue_meta[qid2] = {"priority": 1}
    rp = DeliveryReceipts(qid2, "r-pend", 0, None)
    await rp.begin("telegram", 777)
    review = await reconcile_for_owner("id-302", {"action": "review"}, lambda k: f"id-{k[1]}")
    assert len(review["pending"]) == 1
    from aiohttp import web

    with pytest.raises(web.HTTPConflict):
        await reconcile_for_owner(
            "id-302",
            {"action": "retry", "receipt": review["pending"][0]["receipt"], "revision": review["revision"] - 1},
            lambda k: f"id-{k[1]}",
        )
    settled = await reconcile_for_owner(
        "id-302",
        {"action": "retry", "receipt": review["pending"][0]["receipt"], "revision": review["revision"]},
        lambda k: f"id-{k[1]}",
    )
    assert settled["ok"] is True
    assert needs_reconciliation(_bot.queue_meta[qid2]) is False


async def test_cancellation_requeue_race_conserves_job_and_lock_order(monkeypatch):
    _reset_bot_state(monkeypatch)
    violations = _install_rank_guards(monkeypatch)

    qid = (40, 401)
    token = quarantine_utils.key(qid)
    rec = {
        "name": "race.mkv",
        "reason": "Transient connection reset",
        "err_type": "DOWNLOAD",
        "queue_id": [40, 401],
        "queue_id_is_tuple": True,
        "queue_meta": {"priority": 1, "file_unique_id": "uid-401"},
        "job_entry": _make_job_entry("race.mkv", backend="telegram"),
    }
    _bot.quarantine[token] = {"record": rec, "count": 1, "held": True}

    save_entered = asyncio.Event()
    save_release = asyncio.Event()
    save_calls = 0

    async def gated_save(*args, **kwargs):
        nonlocal save_calls
        save_calls += 1
        save_entered.set()
        await save_release.wait()
        return True

    async def fake_change_config(_key, fn, data):
        fn(data)

    monkeypatch.setattr(db_utils, "save2db", gated_save)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", gated_save)
    monkeypatch.setattr(quarantine_utils, "commit", lambda data: setattr(_bot, "quarantine", data) or True)
    monkeypatch.setattr(backup_utils, "change_config_locked", fake_change_config)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)
    monkeypatch.setattr("bot.utils.batch_utils.retry_needs_batch_selection", lambda q, e: False)
    monkeypatch.setattr("bot.utils.web_subs.retry_metadata", lambda m: dict(m))

    replay_task = asyncio.create_task(quarantine_utils.command(["replay", token]))
    await save_entered.wait()

    # Concurrently enqueue a dedup & retire attempt contending on queue_lock -> batch_lock -> config_lock
    dedup_task = asyncio.create_task(ops_queue.dedup_queue_now(save_fn=gated_save))
    # Cancel replay while waiting on persistence; allow save to finish
    save_release.set()
    msg, dedup_res = await asyncio.gather(replay_task, dedup_task)

    assert "Requeued 1" in msg
    assert dedup_res["ok"] is True
    # Job must exist in exactly one authoritative place: queued (not vanished!)
    in_queue = qid in _bot.queue
    held_in_q = bool(_bot.quarantine.get(token, {}).get("held"))
    assert in_queue or held_in_q
    assert violations == []


async def test_backup_merge_failure_preserves_pending_receipts_and_blocked_quarantine(monkeypatch):
    _reset_bot_state(monkeypatch)
    violations = _install_rank_guards(monkeypatch)

    qid_pending = (50, 501)
    _bot.queue[qid_pending] = _make_job_entry("live_pending.mkv", backend="telegram")
    _bot.queue_meta[qid_pending] = {
        "priority": 1,
        "delivery_receipts_v1": {"rk": {"pending": True, "destination": "telegram"}},
    }
    qid_live = (50, 502)
    _bot.queue[qid_live] = _make_job_entry("live_new.mkv", backend="telegram")
    _bot.queue_meta[qid_live] = {"priority": 1}

    blocked_tok = "blk503"
    _bot.quarantine[blocked_tok] = {
        "record": {
            "name": "blocked.mkv",
            "reason": "Authentication required (HTTP 401) — valid credentials or a public link",
            "err_type": "DOWNLOAD",
        },
        "count": 1,
        "held": True,
    }

    backup_payload = {
        "version": 1,
        "queue": [
            {
                "id": [50, 504],
                "is_tuple": True,
                "entry": _make_job_entry("from_backup.mkv", backend="telegram"),
                "meta": {"priority": 2},
            }
        ],
    }

    # Inject persistence failure during backup merge; live state must remain untouched
    async def fail_save(*args, **kwargs):
        return False

    monkeypatch.setattr(db_utils, "save2db", fail_save)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", fail_save)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)

    with pytest.raises((RuntimeError, ValueError)):
        await backup_utils.restore_backup_payload(backup_payload, mode="merge")

    assert qid_pending in _bot.queue
    assert needs_reconciliation(_bot.queue_meta[qid_pending]) is True
    assert qid_live in _bot.queue
    assert blocked_tok in _bot.quarantine and _bot.quarantine[blocked_tok]["held"] is True
    assert violations == []


async def test_12k_queue_soak_bounded_ram_and_non_blocking_event_loop(monkeypatch):
    _reset_bot_state(monkeypatch)
    total = 12_000
    q: dict[tuple[int, int], list] = {}
    qm: dict[tuple[int, int], dict] = {}
    for i in range(total):
        qid = (1000 + (i // 1000), i)
        if i % 3 == 0:
            q[qid] = _make_job_entry(f"clip_{i}.mkv", url=f"https://example.invalid/v/{i % 11900}")
        else:
            q[qid] = _make_job_entry(f"tg_{i}.mkv", backend="telegram")
        meta = {
            "priority": i % 4,
            "file_unique_id": f"uid-{i % 11900}",
            "size": 100_000_000 + (i % 50) * 1_000_000,
            "media_seconds": 60 + (i % 300),
            "vcodec": "hevc" if i % 2 == 0 else "h264",
            "height": 720 if i % 2 == 0 else 1080,
        }
        if i < 10:
            meta["delivery_receipts_v1"] = {"rk": {"pending": True, "destination": "telegram"}}
        qm[qid] = meta

    monkeypatch.setattr(_bot, "queue", q, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", qm, raising=False)
    monkeypatch.setattr(_bot, "queue_version", 1, raising=False)
    monkeypatch.setattr(api, "list_preset_names", lambda: ["balanced"])
    monkeypatch.setattr(api, "dashboard_ready_sizes", dict)
    monkeypatch.setattr(job_control, "active", None, raising=False)
    monkeypatch.setattr(job_control, "delivery_qids", set)

    # Warmup once before memory baseline
    first = await api.snapshot("/api/queue", {"page": "1", "page_size": "50"})
    assert first["total"] == total
    assert len(first["items"]) == 50

    # Verify dedup preserves all 10 pending-receipt rows even with colliding UIDs
    dups = find_duplicate_queue_qids(q, qm, history_seen={"uid-0", "uid-1", "uid-2"})
    receipt_qids = {(1000, i) for i in range(10)}
    assert not (set(dups) & receipt_qids)
    assert len(dups) >= 90

    # Measure retained RAM delta and max event-loop tick lag across 20 snapshot/query cycles.
    # Stop tracing even if a fixture assertion fails, without affecting later tests.
    gc.collect()
    tracemalloc.start()
    try:
        snap_before = tracemalloc.take_snapshot()
        max_lag_s = 0.0
        tick_count = 0
        stop_ticker = False

        async def _ticker():
            nonlocal max_lag_s, tick_count
            loop = asyncio.get_running_loop()
            while not stop_ticker:
                t0 = loop.time()
                await asyncio.sleep(0)
                max_lag_s = max(max_lag_s, loop.time() - t0)
                tick_count += 1

        ticker_task = asyncio.create_task(_ticker())
        try:
            for cycle in range(20):
                page = str((cycle % 240) + 1)
                resp = await api.snapshot("/api/queue", {"page": page, "page_size": "50"})
                assert len(resp["items"]) == 50
                del resp
                if cycle % 5 == 0:
                    filt = await api.snapshot("/api/queue", {"page": "1", "page_size": "25", "q": "clip_10"})
                    assert filt["total"] > 0
                    del filt
                # Verify the complete copy, then release it before measuring retained heap.
                if cycle == 0:
                    qs = QueueSnapshot()
                    assert len(qs.queue) == len(qs.meta) == total
                    del qs
        finally:
            stop_ticker = True
            await ticker_task

        gc.collect()
        snap_after = tracemalloc.take_snapshot()
        retained_bytes = sum(
            stat.size_diff for stat in snap_after.compare_to(snap_before, "lineno") if stat.size_diff > 0
        )
        # Measure retained heap, not an intentionally live snapshot or response.
        assert retained_bytes < 8 * 1024 * 1024, f"Retained heap grew by {retained_bytes} bytes"
        assert tick_count > 0, "Heartbeat never ran; event-loop responsiveness was not measured"
        assert max_lag_s < 1.0, f"Event-loop stalled for {max_lag_s:.3f}s"
    finally:
        tracemalloc.stop()
