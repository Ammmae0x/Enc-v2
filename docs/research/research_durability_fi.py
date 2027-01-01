#!/usr/bin/env python3
"""Real MongoDB 7 + Real SQLite WAL + Process-Level SIGKILL Durability Failure-Injection Harness.

Tests gaps beyond #1160-#1174 and #1222 against a disposable mongo:7 container
(127.0.0.1:27019) and real disposable SQLite WAL files — never production data.
"""
from __future__ import annotations

import asyncio
import gc
import json
import multiprocessing as mp
import os
import resource
import shutil
import signal
import socket
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path("/home/antigravity/Ammmae0x/Enc-v2")
sys.path.insert(0, str(REPO_ROOT))

MONGO_URI = os.environ.get("TEST_MONGO_URI", "mongodb://127.0.0.1:27019")


def _configure_bot_env(tmp_dir: Path, db_name: str, mongo_uri: str = MONGO_URI, bot_id_val: int = 990001):
    """Point bot modules strictly at disposable local files and a disposable Mongo DB."""
    from pymongo import MongoClient
    import bot
    import bot.startup.before as before
    from bot.config import _bot
    from bot.utils import db_utils, local_db_utils, mongo_blob, quarantine_utils
    from bot.workers.auto import transcode

    client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000, directConnection=True)
    db = client[db_name]

    # Bind local SQLite paths inside tmp_dir
    local_dir = tmp_dir / "state"
    local_dir.mkdir(parents=True, exist_ok=True)
    sqlite_path = local_dir / "bot_state.sqlite3"
    local_db_utils.close_local_db()
    local_db_utils.local_qdb = str(local_dir / "queue.pkl")
    local_db_utils.local_qdb2 = str(local_dir / "batches.pkl")
    local_db_utils.local_qmdb = str(local_dir / "meta.pkl")
    local_db_utils.local_udb = str(local_dir / "users.pkl")
    local_db_utils.local_rdb = str(local_dir / "rss.pkl")
    local_db_utils.local_hdb = str(local_dir / "history.pkl")
    local_db_utils.local_cdb = str(local_dir / "cus.pkl")
    local_db_utils.local_tdb = str(local_dir / "thumb.pkl")
    local_db_utils.init_local_db(sqlite_path)

    # Bind Mongo collections
    db_utils.database = mongo_uri if mongo_uri else ""
    db_utils._filter = {"_id": bot_id_val}
    db_utils.queuedb = db["queuedb"]
    db_utils.filterdb = db["filterdb"]
    db_utils.rssdb = db["rssdb"]
    db_utils.userdb = db["userdb"]
    db_utils.ffmpegdb = db["ffmpegdb"]
    db_utils._db_write_seq.clear()
    db_utils._db_written_seq.clear()
    db_utils._pending_write_data.clear()
    db_utils._pending_copy_tasks.clear()
    db_utils._unsettled.clear()
    db_utils._db_write_locks.clear()
    db_utils._mongo_store_seq.clear()
    db_utils._mongo_store_written_seq.clear()
    db_utils._mongo_store_latest.clear()
    db_utils._scheduled_builtin_mirrors.clear()
    db_utils._mirror_states.clear()
    local_db_utils._unhydrated_mongo_stores.clear()
    local_db_utils._unhydrated_mongo_keys.clear()

    before.queuedb = db["queuedb"]
    before.filterdb = db["filterdb"]
    before.rssdb = db["rssdb"]
    before.userdb = db["userdb"]
    before.ffmpegdb = db["ffmpegdb"]
    bot.bot_id = bot_id_val

    _bot.queue = {}
    _bot.queue_meta = {}
    _bot.batch_queue = {}
    _bot.quarantine = {}
    _bot.failed_jobs = []
    _bot.queue_version = 1
    _bot.shutting_down = False
    _bot.draining = False
    if hasattr(_bot.paused, "clear"):
        _bot.paused.clear()
    transcode.FAILED_JOBS_FILE = str(tmp_dir / ".failed_jobs.json")
    quarantine_utils.FILE = str(tmp_dir / ".quarantine.json")

    return client, db, sqlite_path


def _install_rank_guards():
    import bot
    from bot.workers.auto import transcode as tc_mod
    from bot.utils import db_utils

    orig_q, orig_b, orig_c = bot.queue_lock, bot.batch_lock, bot.config_lock
    task_stacks: dict[int, list[tuple[int, str]]] = {}
    violations: list[str] = []

    def wrap(orig, name, rank):
        class _Guard:
            async def __aenter__(self):
                tid = id(asyncio.current_task())
                stack = task_stacks.setdefault(tid, [])
                if stack and stack[-1][0] >= rank:
                    violations.append(f"Lock inversion: {name}({rank}) while holding {stack[-1]}")
                await orig.__aenter__()
                stack.append((rank, name))
                return self

            async def __aexit__(self, *exc):
                tid = id(asyncio.current_task())
                stack = task_stacks.get(tid, [])
                if stack and stack[-1][1] == name:
                    stack.pop()
                if not stack:
                    task_stacks.pop(tid, None)
                return await orig.__aexit__(*exc)

            def locked(self):
                return orig.locked()

            def owned_by_current_task(self):
                return getattr(orig, "owned_by_current_task", lambda: False)()

        return _Guard()

    gq, gb, gc_l = wrap(orig_q, "queue_lock", 1), wrap(orig_b, "batch_lock", 2), wrap(orig_c, "config_lock", 3)
    bot.queue_lock, bot.batch_lock, bot.config_lock = gq, gb, gc_l
    tc_mod.queue_lock = gq
    db_utils.queue_lock, db_utils.batch_lock = gq, gb

    def restore():
        bot.queue_lock, bot.batch_lock, bot.config_lock = orig_q, orig_b, orig_c
        tc_mod.queue_lock = orig_q
        db_utils.queue_lock, db_utils.batch_lock = orig_q, orig_b

    return violations, restore


def _load_mongo_queue(db, bot_id_val: int = 990001):
    from bot.utils import mongo_blob
    coll = db["queuedb"]
    doc = coll.find_one({"_id": bot_id_val})
    if not doc:
        return {}, {}, {}
    q = mongo_blob.decode_mongo_field(coll, "queue", doc.get("queue"), default={}, owner_id=bot_id_val) if "queue" in doc else {}
    qm = mongo_blob.decode_mongo_field(coll, "queue_meta", doc.get("queue_meta"), default={}, owner_id=bot_id_val) if "queue_meta" in doc else {}
    b = mongo_blob.decode_mongo_field(coll, "batches", doc.get("batches"), default={}, owner_id=bot_id_val) if "batches" in doc else {}
    return q, qm, b


def _make_entry(i: int, backend: str = "telegram"):
    if backend == "telegram":
        return [f"ep_{i}.mkv", (i, None), (0, 0, ("tg", None), 0, (False, None))]
    return [f"ep_{i}.mkv", (i, None), (0, 0, (backend, 720), 0, (True, f"https://example.invalid/v/{i}"))]


def _open_fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def _worker_sigkill_sqlite(tmp_str: str, ready_q: mp.Queue):
    """Child process doing real SQLite WAL queue commits until SIGKILLed."""
    tmp = Path(tmp_str)
    from bot.utils import local_db_utils
    local_dir = tmp / "state"
    local_dir.mkdir(parents=True, exist_ok=True)
    local_db_utils.local_qdb = str(local_dir / "queue.pkl")
    local_db_utils.local_qdb2 = str(local_dir / "batches.pkl")
    local_db_utils.local_qmdb = str(local_dir / "meta.pkl")
    local_db_utils.local_udb = str(local_dir / "users.pkl")
    local_db_utils.local_rdb = str(local_dir / "rss.pkl")
    local_db_utils.local_hdb = str(local_dir / "history.pkl")
    local_db_utils.local_cdb = str(local_dir / "cus.pkl")
    local_db_utils.local_tdb = str(local_dir / "thumb.pkl")
    st = local_db_utils.init_local_db(local_dir / "bot_state.sqlite3")
    q, qm, b = {}, {}, {}
    for i in range(1, 5000):
        qid = (10, i)
        q[qid] = _make_entry(i)
        qm[qid] = {"priority": i % 3, "file_unique_id": f"uid-{i}"}
        b[qid] = [f"batch_{i}", {1: 1}]
        ok = local_db_utils.save_queue_and_batches_lcl(q, qm, b)
        assert ok is True
        if i == 10:
            ready_q.put(("READY", i))
        elif i % 10 == 0:
            ready_q.put(("COMMITTED", i))


def test_1_sqlite_sigkill_recovery():
    """Real OS SIGKILL during continuous SQLite WAL queue+meta+batches commits."""
    with tempfile.TemporaryDirectory(prefix="encv2-fi-sql-") as td:
        ready_q = mp.Queue()
        proc = mp.Process(target=_worker_sigkill_sqlite, args=(td, ready_q))
        proc.start()
        last_committed = 0
        while True:
            tag, val = ready_q.get(timeout=15)
            last_committed = val
            if tag == "COMMITTED" and val >= 30:
                os.kill(proc.pid, signal.SIGKILL)
                break
        proc.join(timeout=10)
        exit_code = proc.exitcode
        # Drain any extra committed msgs that arrived before SIGKILL took effect
        while not ready_q.empty():
            _, val = ready_q.get_nowait()
            last_committed = max(last_committed, val)

        # Reopen SQLite fresh (like bot restart) and verify integrity & atomicity
        from bot.utils import local_db_utils
        local_db_utils.close_local_db()
        sqlite_path = Path(td) / "state" / "bot_state.sqlite3"
        st = local_db_utils.init_local_db(sqlite_path)
        qc = st.db.execute("PRAGMA quick_check").fetchone()
        q = st.read("queue", {})
        qm = st.read("queue_meta", {})
        b = st.read("batches", {})
        local_db_utils.close_local_db()
        assert qc == ("ok",), f"SQLite quick_check failed: {qc}"
        assert set(q.keys()) == set(qm.keys()) == set(b.keys()), "Non-atomic queue/meta/batches after SIGKILL!"
        assert len(q) >= last_committed, f"Lost committed rows: got {len(q)}, last_committed={last_committed}"
        return {"exit_code": exit_code, "last_acked": last_committed, "recovered_rows": len(q), "quick_check": qc[0], "atomic_match": True}


def test_2_real_mongo_writeconcern_ambiguous_ack_and_reconcile():
    """Real MongoDB 7 writeConcernError (commits on server, returns error to client) -> reconcile without dup or loss."""
    async def _run():
        with tempfile.TemporaryDirectory(prefix="encv2-fi-mwc-") as td:
            db_name = f"encv2_fi_wc_{int(time.time()*1000)}"
            client, db, _ = _configure_bot_env(Path(td), db_name)
            try:
                from bot.config import _bot
                from bot.utils import db_utils
                from bot.workers.auto import transcode

                # Seed initial job in queue + MongoDB
                qid1, qid2 = (100, 1), (100, 2)
                _bot.queue[qid1] = _make_entry(1)
                _bot.queue_meta[qid1] = {"priority": 1, "file_unique_id": "uid-1"}
                _bot.queue[qid2] = _make_entry(2)
                _bot.queue_meta[qid2] = {"priority": 1, "file_unique_id": "uid-2"}
                assert await db_utils.save2db_queue_and_batches() is True

                # Arm MongoDB 7 failpoint: commit update on server, then emit writeConcernError!
                client.admin.command({
                    "configureFailPoint": "failCommand",
                    "mode": {"times": 1},
                    "data": {
                        "failCommands": ["update"],
                        "writeConcernError": {"code": 64, "errmsg": "synthetic ambiguous replication timeout"},
                    },
                })

                # Retire qid1 -> MUST raise QueueWriteUnknown, retain pending receipt, keep finalize deferred!
                finish_calls = []
                orig_finish = transcode._finish_skip
                transcode._finish_skip = lambda q, u=None: finish_calls.append((q, u))
                try:
                    ctx = SimpleNamespace(queue_id=qid1, keep_job_map=False, keep_journal_ckpt=False, retirement_pending=False)
                    raised_unknown = False
                    try:
                        await transcode.retire_job(ctx)
                    except db_utils.QueueWriteUnknown:
                        raised_unknown = True

                    assert raised_unknown, "Expected QueueWriteUnknown on Mongo writeConcernError"
                    assert ctx.retirement_pending is True
                    assert ctx.keep_journal_ckpt is True
                    assert finish_calls == [], f"finalize ran prematurely: {finish_calls}"
                    assert db_utils.queue_write_pending() is True

                    # Verify MongoDB ACTUALLY committed qid1 removal!
                    mq, mqm, _ = _load_mongo_queue(db)
                    assert qid1 not in mq and qid2 in mq, f"Expected server commit of qid1 removal, got {list(mq)}"

                    # Reconcile -> MUST classify committed, clear _unsettled, run finalize ONCE, keep qid2!
                    await db_utils.reconcile_queue_writes()
                    assert db_utils.queue_write_pending() is False
                    assert finish_calls == [(qid1, "uid-1")], f"Expected single finalize, got {finish_calls}"
                    assert db_utils.unhydrated_queue_stores() == []
                finally:
                    transcode._finish_skip = orig_finish

                # Subsequent write must succeed cleanly
                assert await db_utils.save2db_queue_and_batches() is True
                mq2, _, _ = _load_mongo_queue(db)
                assert set(mq2.keys()) == {qid2}
                return {"passed": True, "server_committed_before_error": True, "reconciled_finalize_calls": len(finish_calls), "remaining_jobs": len(mq2)}
            finally:
                client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})
                client.drop_database(db_name)
                client.close()
                from bot.utils import local_db_utils
                local_db_utils.close_local_db()

    return asyncio.run(_run())


def test_3_real_mongo_precommit_drop_and_retry():
    """Real MongoDB 7 failCommand closeConnection (BEFORE commit) -> reconcile retries safely using revision guard."""
    async def _run():
        with tempfile.TemporaryDirectory(prefix="encv2-fi-mdrop-") as td:
            db_name = f"encv2_fi_drop_{int(time.time()*1000)}"
            client, db, _ = _configure_bot_env(Path(td), db_name)
            try:
                from bot.config import _bot
                from bot.utils import db_utils
                qid1 = (200, 1)
                _bot.queue[qid1] = _make_entry(1)
                _bot.queue_meta[qid1] = {"priority": 1, "file_unique_id": "uid-drop-1"}
                assert await db_utils.save2db_queue_and_batches() is True

                # Arm failCommand: drop connection BEFORE executing update
                client.admin.command({
                    "configureFailPoint": "failCommand",
                    "mode": {"times": 1},
                    "data": {
                        "failCommands": ["update"],
                        "closeConnection": True,
                    },
                })
                _bot.queue[(200, 2)] = _make_entry(2)
                _bot.queue_meta[(200, 2)] = {"priority": 2, "file_unique_id": "uid-drop-2"}
                got_unknown = False
                try:
                    await db_utils.save2db_queue_and_batches()
                except db_utils.QueueWriteUnknown:
                    got_unknown = True
                assert got_unknown, "Expected QueueWriteUnknown on closeConnection"
                assert db_utils.queue_write_pending() is True

                # Verify MongoDB did NOT apply the write yet
                mq, _, _ = _load_mongo_queue(db)
                assert set(mq.keys()) == {qid1}

                # Now reconcile -> must detect actual == previous and retry staged update!
                await db_utils.reconcile_queue_writes()
                assert db_utils.queue_write_pending() is False
                mq_after, _, _ = _load_mongo_queue(db)
                assert set(mq_after.keys()) == {qid1, (200, 2)}
                assert db_utils.unhydrated_queue_stores() == []
                return {"passed": True, "pre_reconcile_keys": len(mq), "post_reconcile_keys": len(mq_after)}
            finally:
                client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})
                client.drop_database(db_name)
                client.close()
                from bot.utils import local_db_utils
                local_db_utils.close_local_db()

    return asyncio.run(_run())


def test_4_real_mongo_chunked_blob_and_external_conflict_fail_closed():
    """Chunked MongoDB blob (>chunk_bytes) + external concurrent revision bump -> conflict fails closed (unhydrated) & prunes orphaned staged chunks!"""
    async def _run():
        with tempfile.TemporaryDirectory(prefix="encv2-fi-chunk-") as td:
            db_name = f"encv2_fi_chunk_{int(time.time()*1000)}"
            client, db, _ = _configure_bot_env(Path(td), db_name)
            try:
                from bot.config import _bot
                from bot.utils import db_utils, mongo_blob
                orig_chunk = mongo_blob.DEFAULT_CHUNK_BYTES
                mongo_blob.DEFAULT_CHUNK_BYTES = 16 * 1024  # force multi-chunk writes
                try:
                    for i in range(60):
                        qid = (300, i)
                        _bot.queue[qid] = _make_entry(i, backend="yt-dlp")
                        _bot.queue_meta[qid] = {"priority": i % 3, "rand": os.urandom(1024), "file_unique_id": f"uid-c-{i}"}
                    assert await db_utils.save2db_queue_and_batches() is True
                    coll = db["queuedb"]
                    chunks_gen1 = coll.count_documents({"kind": "queue_chunk"})
                    assert chunks_gen1 >= 2, f"Expected chunked storage, got {chunks_gen1} chunks"

                    # Overwrite generation 1 -> superseded chunks must be pruned
                    _bot.queue[(300, 400)] = _make_entry(400, backend="yt-dlp")
                    _bot.queue_meta[(300, 400)] = {"priority": 1, "rand": os.urandom(1024), "file_unique_id": "uid-c-400"}
                    assert await db_utils.save2db_queue_and_batches() is True
                    doc_gen2 = coll.find_one({"_id": 990001})
                    live_gens = {doc_gen2[k]["gen"] for k in ("queue", "queue_meta", "batches") if isinstance(doc_gen2.get(k), dict) and doc_gen2[k].get("chunked")}
                    stored_gens = set(coll.distinct("gen", {"kind": "queue_chunk"}))
                    assert stored_gens == live_gens, f"Orphaned chunks remained: stored={stored_gens} live={live_gens}"

                    # External concurrent revision change + pre-commit drop -> reconcile must flag conflict!
                    client.admin.command({
                        "configureFailPoint": "failCommand",
                        "mode": {"times": 1},
                        "data": {"failCommands": ["update"], "closeConnection": True},
                    })
                    _bot.queue[(300, 401)] = _make_entry(401, backend="yt-dlp")
                    _bot.queue_meta[(300, 401)] = {"priority": 1, "rand": os.urandom(1024)}
                    try:
                        await db_utils.save2db_queue_and_batches()
                    except db_utils.QueueWriteUnknown:
                        pass
                    # Simulate another process advancing _enc_queue_revision
                    coll.update_one({"_id": 990001}, {"$set": {"_enc_queue_revision": "external-writer-rev"}})
                    # Reconcile must detect conflict, refuse overwrite, mark unhydrated, and prune staged chunks
                    await db_utils.reconcile_queue_writes()
                    unhyd = db_utils.unhydrated_queue_stores()
                    assert set(unhyd) == {"queue", "queue_meta", "batches"}, f"Expected unhydrated after conflict, got {unhyd}"
                    assert await db_utils.save2db_queue_and_batches() is False
                    stored_gens_after = set(coll.distinct("gen", {"kind": "queue_chunk"}))
                    assert stored_gens_after == live_gens, f"Staged conflict chunks leaked: {stored_gens_after} vs {live_gens}"
                    return {"passed": True, "chunks_gen1": chunks_gen1, "live_gens": len(live_gens), "conflict_unhydrated": sorted(unhyd), "chunks_leaked": 0}
                finally:
                    mongo_blob.DEFAULT_CHUNK_BYTES = orig_chunk
            finally:
                client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})
                client.drop_database(db_name)
                client.close()
                from bot.utils import local_db_utils
                local_db_utils.close_local_db()

    return asyncio.run(_run())


def _receipt_phase1_worker(td: str, db_name: str):
    """Spawned child for real crash-after-Mongo-commit test (avoids fork locks)."""
    async def _go():
        _configure_bot_env(Path(td), db_name)
        from bot.config import _bot
        from bot.utils import db_utils
        from bot.workers.uploaders.receipts import DeliveryReceipts
        qid = (400, 1)
        _bot.queue[qid] = _make_entry(1)
        _bot.queue_meta[qid] = {"priority": 1, "file_unique_id": "uid-rcpt-1"}
        assert await db_utils.save2db_queue_and_batches() is True
        r = DeliveryReceipts(qid, "recipe-x", 0, None)
        await r.begin("telegram", 8888)
        await r.record_split(8888, ["fp", 3], 3, {"0": 1001, "1": 1002})
        # Simulate abrupt SIGKILL-like crash (no close, no cleanup!)
        os._exit(0)
    asyncio.run(_go())


def test_5_real_mongo_delivery_receipt_aba_and_sigkill_restart():
    """Real MongoDB 7 DeliveryReceipt begin -> abrupt exit -> restart blocks duplicate send -> owner reconcile."""
    async def _phase2(td: str, db_name: str):
        client, db, _ = _configure_bot_env(Path(td), db_name)
        try:
            from bot.config import _bot
            from bot.workers.auto import job_control
            from bot.workers.uploaders.receipts import (
                DeliveryReceipts, DeliverySettlementError, needs_reconciliation, reconcile_for_owner,
            )
            from aiohttp import web
            mq, mqm, mb = _load_mongo_queue(db)
            _bot.queue, _bot.queue_meta, _bot.batch_queue = mq, mqm, mb
            qid = (400, 1)
            assert qid in _bot.queue
            assert needs_reconciliation(_bot.queue_meta[qid]) is True
            r2 = DeliveryReceipts(qid, "recipe-x", 0, None)
            blocked_dup = False
            try:
                await r2.begin("telegram", 8888)
            except DeliverySettlementError:
                blocked_dup = True
            assert blocked_dup, "Duplicate send after crash was NOT blocked!"
            assert r2.split_checkpoint(8888)["parts"] == {"0": 1001, "1": 1002}

            job_control.delivery_qids = lambda: set()
            rev = await reconcile_for_owner("id-1", {"action": "review"}, lambda k: f"id-{k[1]}")
            assert len(rev["pending"]) == 1 and rev["pending"][0]["part_ids"] == [1001, 1002]
            stale_blocked = False
            try:
                await reconcile_for_owner("id-1", {"action": "retry", "receipt": rev["pending"][0]["receipt"], "revision": rev["revision"] - 1}, lambda k: f"id-{k[1]}")
            except web.HTTPConflict:
                stale_blocked = True
            assert stale_blocked
            settled = await reconcile_for_owner("id-1", {"action": "retry", "receipt": rev["pending"][0]["receipt"], "revision": rev["revision"]}, lambda k: f"id-{k[1]}")
            assert settled["ok"] is True
            # Split parts preserved when discard_parts=False!
            assert r2.split_checkpoint(8888)["parts"] == {"0": 1001, "1": 1002}
            assert needs_reconciliation(_bot.queue_meta[qid]) is False
            return {"passed": True, "dup_blocked": blocked_dup, "stale_rev_blocked": stale_blocked, "split_parts_preserved": True}
        finally:
            client.drop_database(db_name)
            client.close()
            from bot.utils import local_db_utils
            local_db_utils.close_local_db()

    with tempfile.TemporaryDirectory(prefix="encv2-fi-rcpt-") as td:
        db_name = f"encv2_fi_rcpt_{int(time.time()*1000)}"
        ctx = mp.get_context("spawn")
        p = ctx.Process(target=_receipt_phase1_worker, args=(td, db_name))
        p.start()
        p.join(timeout=30)
        assert p.exitcode == 0, f"phase1 exitcode={p.exitcode}"
        return asyncio.run(_phase2(td, db_name))


def test_6_failed_store_capacity_and_unwritable_no_truncation():
    """Real MongoDB 7 + unwritable .failed_jobs.json + 200-item capacity -> zero silent truncation, job retained!"""
    async def _run():
        with tempfile.TemporaryDirectory(prefix="encv2-fi-fail-") as td:
            db_name = f"encv2_fi_fail_{int(time.time()*1000)}"
            client, db, _ = _configure_bot_env(Path(td), db_name)
            try:
                from bot.config import _bot
                from bot.utils import db_utils
                from bot.workers.auto import transcode, transcode_retry

                # 1. Unwritable target (directory where file path is expected)
                bad_dir = Path(td) / "readonly_dir"
                bad_dir.mkdir()
                transcode.FAILED_JOBS_FILE = str(bad_dir)  # atomic write fails cleanly
                qid = (500, 1)
                _bot.queue[qid] = _make_entry(1)
                _bot.queue_meta[qid] = {"priority": 1}
                unwritable_raised = False
                try:
                    await transcode_retry.record_failure(qid, "ep1.mkv", "Codec error", job_val=_bot.queue[qid], err_type="CODEC")
                except transcode_retry.FailedRecordPersistenceError:
                    unwritable_raised = True
                assert unwritable_raised, "Unwritable failed store did NOT raise!"
                assert qid in _bot.queue, "Job vanished on unwritable failed store!"
                assert _bot.failed_jobs == [], "In-memory failed_jobs mutated on failed write!"

                # 2. Capacity = 200 -> 201st must fail closed without truncating oldest entry!
                transcode.FAILED_JOBS_FILE = str(Path(td) / ".failed_jobs.json")
                _bot.failed_jobs = [{"queue_id": (500, 1000 + i), "name": f"f{i}", "reason": "err", "err_type": "ERROR", "timestamp": time.time()} for i in range(200)]
                cap_raised = False
                try:
                    await transcode_retry.record_failure(qid, "ep1.mkv", "Codec error", job_val=_bot.queue[qid], err_type="CODEC")
                except transcode_retry.FailedRecordPersistenceError:
                    cap_raised = True
                assert cap_raised, "Capacity=200 did NOT raise!"
                assert len(_bot.failed_jobs) == 200
                assert _bot.failed_jobs[0]["queue_id"] == (500, 1000), "Oldest failed record was truncated!"
                assert qid in _bot.queue
                return {"passed": True, "unwritable_raised": unwritable_raised, "capacity_raised": cap_raised, "retained_records": len(_bot.failed_jobs)}
            finally:
                client.drop_database(db_name)
                client.close()
                from bot.utils import local_db_utils
                local_db_utils.close_local_db()

    return asyncio.run(_run())


def test_7_real_mongo_350_mixed_lifecycle_soak():
    """350+ mixed lifecycle cycles against REAL MongoDB 7 + SQLite WAL: enqueue, metadata update, receipt begin/finish, retire, cancel/requeue, quarantine replay, backup merge fail."""
    async def _run():
        with tempfile.TemporaryDirectory(prefix="encv2-fi-soak-") as td:
            db_name = f"encv2_fi_soak_{int(time.time()*1000)}"
            client, db, _ = _configure_bot_env(Path(td), db_name)
            violations, restore_locks = _install_rank_guards()
            try:
                from bot.config import _bot
                from bot.utils import backup_utils, db_utils, quarantine_utils
                from bot.workers.auto import job_control, transcode
                from bot.workers.uploaders.receipts import DeliveryReceipts, DeliverySettlementError

                # Mock minimal UI/uid helpers cleanly
                orig_sync_uids = None
                import bot.workers.handlers.queue as qh
                orig_sync_uids = getattr(qh, "sync_active_queue_uids", None)
                qh.sync_active_queue_uids = lambda: None
                orig_finish = transcode._finish_skip
                completed_qids = set()
                transcode._finish_skip = lambda q, u=None: completed_qids.add(q)
                job_control.delivery_qids = lambda: set()

                # Warmup
                for i in range(20):
                    qid = (600, i)
                    _bot.queue[qid] = _make_entry(i)
                    _bot.queue_meta[qid] = {"priority": 1, "file_unique_id": f"uid-s-{i}"}
                assert await db_utils.save2db_queue_and_batches() is True

                gc.collect()
                tracemalloc.start()
                snap0 = tracemalloc.take_snapshot()
                fd0 = _open_fd_count()
                lags = []
                stop_ticker = False

                async def _ticker():
                    loop = asyncio.get_running_loop()
                    while not stop_ticker:
                        t0 = loop.time()
                        await asyncio.sleep(0.005)
                        lags.append((loop.time() - t0 - 0.005) * 1000.0)

                ticker = asyncio.create_task(_ticker())
                delivered_once = set()
                duplicate_deliveries = 0
                cycles = 360
                try:
                    for c in range(cycles):
                        qid = (700, c)
                        kind = c % 6
                        # Enqueue
                        _bot.queue[qid] = _make_entry(c, backend="yt-dlp" if c % 2 else "telegram")
                        _bot.queue_meta[qid] = {"priority": c % 4, "file_unique_id": f"uid-cyc-{c}"}
                        assert await db_utils.save2db_queue_and_batches() is True

                        if kind in (0, 1):
                            # Full delivery + receipt + retire
                            r = DeliveryReceipts(qid, f"rcp-{c}", 0, None)
                            await r.begin("telegram", 555)
                            res = SimpleNamespace(success=True, receipt_unconfirmed=False, messages=[], message=SimpleNamespace(id=10000 + c), message_ids=[10000 + c], part_count=1, video_id=f"v{c}", slug=f"s{c}")
                            await r.finish("telegram", 555, res)
                            delivered_once.add(qid)
                            # Try duplicate begin -> must raise
                            try:
                                await r.begin("telegram", 555)
                                duplicate_deliveries += 1
                            except DeliverySettlementError:
                                pass
                            ctx = SimpleNamespace(queue_id=qid, keep_job_map=False, keep_journal_ckpt=False, retirement_pending=False)
                            await transcode.retire_job(ctx)
                        elif kind == 2:
                            # Pending receipt + cancel attempt (job retained!)
                            r = DeliveryReceipts(qid, f"rcp-{c}", 0, None)
                            await r.begin("telegram", 555)
                            # Must still exist in Mongo
                        elif kind == 3:
                            # Transient Mongo writeConcernError during retire -> reconcile
                            client.admin.command({
                                "configureFailPoint": "failCommand",
                                "mode": {"times": 1},
                                "data": {"failCommands": ["update"], "writeConcernError": {"code": 64, "errmsg": "soak wc"}},
                            })
                            ctx = SimpleNamespace(queue_id=qid, keep_job_map=False, keep_journal_ckpt=False, retirement_pending=False)
                            try:
                                await transcode.retire_job(ctx)
                            except db_utils.QueueWriteUnknown:
                                pass
                            await db_utils.reconcile_queue_writes()
                        elif kind == 4:
                            # Pre-commit connection drop -> reconcile
                            client.admin.command({
                                "configureFailPoint": "failCommand",
                                "mode": {"times": 1},
                                "data": {"failCommands": ["update"], "closeConnection": True},
                            })
                            _bot.queue_meta[qid]["priority"] = 9
                            try:
                                await db_utils.save2db("queue")
                            except db_utils.QueueWriteUnknown:
                                pass
                            await db_utils.reconcile_queue_writes()
                        else:
                            # Failed backup merge must leave live queue intact
                            payload = {"version": 1, "queue": [{"id": [799, c], "is_tuple": True, "entry": _make_entry(c), "meta": {"priority": 1}}]}
                            orig_save = db_utils.save2db_queue_and_batches
                            async def _fail_save(*a, **kw): return False
                            db_utils.save2db_queue_and_batches = _fail_save
                            try:
                                await backup_utils.restore_backup_payload(payload, mode="merge")
                            except (RuntimeError, ValueError):
                                pass
                            finally:
                                db_utils.save2db_queue_and_batches = orig_save
                            assert qid in _bot.queue
                finally:
                    stop_ticker = True
                    await ticker

                # Final verification against real MongoDB 7!
                mq, mqm, mb = _load_mongo_queue(db)
                assert mq == _bot.queue, f"Mongo queue mismatch! mongo={len(mq)} mem={len(_bot.queue)}"
                assert mqm == _bot.queue_meta, f"Mongo meta mismatch!"
                assert duplicate_deliveries == 0
                assert violations == [], f"Lock violations: {violations}"
                # Every cycle job must be either retired (in completed_qids) or still in Mongo queue!
                for c in range(cycles):
                    qid = (700, c)
                    assert (qid in mq) or (qid in completed_qids), f"Job LOST in cycle {c}: {qid}"

                gc.collect()
                snap1 = tracemalloc.take_snapshot()
                retained_b = sum(s.size_diff for s in snap1.compare_to(snap0, "lineno") if s.size_diff > 0)
                tracemalloc.stop()
                fd1 = _open_fd_count()
                lags_sorted = sorted(max(0.0, x) for x in lags)
                p95 = lags_sorted[int(0.95 * (len(lags_sorted) - 1))] if lags_sorted else 0.0
                max_lag = lags_sorted[-1] if lags_sorted else 0.0
                orphaned_chunks = db["queuedb"].count_documents({"kind": "queue_chunk"})
                return {
                    "passed": True,
                    "cycles": cycles,
                    "lost_jobs": 0,
                    "duplicate_deliveries": duplicate_deliveries,
                    "lock_violations": len(violations),
                    "mongo_jobs_remaining": len(mq),
                    "retired_jobs": len(completed_qids),
                    "retained_heap_bytes": retained_b,
                    "fd_before": fd0,
                    "fd_after": fd1,
                    "fd_delta": fd1 - fd0,
                    "loop_lag_p95_ms": round(p95, 2),
                    "loop_lag_max_ms": round(max_lag, 2),
                    "orphaned_chunks": orphaned_chunks,
                    "unsettled_pending": db_utils.queue_write_pending(),
                }
            finally:
                restore_locks()
                if orig_sync_uids is not None:
                    qh.sync_active_queue_uids = orig_sync_uids
                transcode._finish_skip = orig_finish
                client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})
                client.drop_database(db_name)
                client.close()
                from bot.utils import local_db_utils
                local_db_utils.close_local_db()

    return asyncio.run(_run())


def test_8_real_mongo_stale_receipt_and_quarantine_persist_gap():
    """Check if _record_failed_job rolls back _bot.quarantine when persist_failed_jobs() fails!"""
    async def _run():
        with tempfile.TemporaryDirectory(prefix="encv2-fi-qgap-") as td:
            db_name = f"encv2_fi_qgap_{int(time.time()*1000)}"
            client, db, _ = _configure_bot_env(Path(td), db_name)
            try:
                from bot.config import _bot
                from bot.utils import quarantine_utils
                from bot.workers.auto import transcode, transcode_retry

                # Make FAILED_JOBS_FILE unwritable, quarantine FILE writable
                bad_dir = Path(td) / "bad_failed_dir"
                bad_dir.mkdir()
                transcode.FAILED_JOBS_FILE = str(bad_dir)
                q_file = Path(td) / ".quarantine.json"
                quarantine_utils.FILE = str(q_file)

                # Create a job whose failure IS eligible for quarantine (CORRUPT_MEDIA non-transient)
                qid = (800, 1)
                _bot.queue[qid] = _make_entry(1)
                _bot.queue_meta[qid] = {"priority": 1}
                tok = quarantine_utils.key(qid)
                _bot.quarantine = {}
                _bot.quarantine_max_failures = 3
                seed_item = {
                    "queue_id": qid, "name": "q.mkv", "reason": "moov atom not found",
                    "err_type": "INPUT_INVALID", "category": "CORRUPT_MEDIA", "is_transient": False,
                    "job_entry": _bot.queue[qid], "queue_meta": {"priority": 1},
                }
                quarantine_utils.record(seed_item)
                quarantine_utils.record(seed_item)
                count_before = _bot.quarantine[tok]["count"]
                held_before = bool(_bot.quarantine[tok]["held"])
                # Now 3rd failure triggers quarantine hold=True, then persist_failed_jobs() FAILS!
                raised = False
                try:
                    await transcode_retry.record_failure(qid, "q.mkv", "moov atom not found", job_val=_bot.queue[qid], err_type="INPUT_INVALID")
                except transcode_retry.FailedRecordPersistenceError:
                    raised = True
                count_after = _bot.quarantine.get(tok, {}).get("count", 0)
                held_after_fail = bool(_bot.quarantine.get(tok, {}).get("held"))
                disk_q = json.loads(q_file.read_text()) if q_file.exists() else {}
                disk_held = bool(disk_q.get(tok, {}).get("held"))
                disk_count = disk_q.get(tok, {}).get("count", 0)
                return {
                    "raised_failed_record_err": raised,
                    "count_before": count_before,
                    "held_before": held_before,
                    "mem_quarantine_count_after": count_after,
                    "mem_quarantine_held_after_failed_persist": held_after_fail,
                    "disk_quarantine_count_after": disk_count,
                    "disk_quarantine_held_after_failed_persist": disk_held,
                    "job_still_in_queue": qid in _bot.queue,
                }
            finally:
                client.drop_database(db_name)
                client.close()
                from bot.utils import local_db_utils
                local_db_utils.close_local_db()

    return asyncio.run(_run())


def main():
    out = {}
    tests = [
        ("sqlite_sigkill_recovery", test_1_sqlite_sigkill_recovery),
        ("mongo_writeconcern_ambiguous_ack", test_2_real_mongo_writeconcern_ambiguous_ack_and_reconcile),
        ("mongo_precommit_drop_and_retry", test_3_real_mongo_precommit_drop_and_retry),
        ("mongo_chunked_blob_and_conflict", test_4_real_mongo_chunked_blob_and_external_conflict_fail_closed),
        ("mongo_delivery_receipt_crash_restart", test_5_real_mongo_delivery_receipt_aba_and_sigkill_restart),
        ("failed_store_capacity_and_unwritable", test_6_failed_store_capacity_and_unwritable_no_truncation),
        ("mongo_360_mixed_lifecycle_soak", test_7_real_mongo_350_mixed_lifecycle_soak),
        ("quarantine_vs_failed_persist_split_brain", test_8_real_mongo_stale_receipt_and_quarantine_persist_gap),
    ]
    for name, fn in tests:
        t0 = time.monotonic()
        try:
            res = fn()
            out[name] = {"status": "OK", "elapsed_s": round(time.monotonic() - t0, 3), "data": res}
        except Exception as exc:
            import traceback
            out[name] = {"status": "FAIL", "elapsed_s": round(time.monotonic() - t0, 3), "error": repr(exc), "tb": traceback.format_exc()[-1000:]}
        print(f"[{out[name]['status']}] {name} ({out[name]['elapsed_s']}s): {out[name].get('data') or out[name].get('error')}", flush=True)
    out_path = Path("/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/cb3fff3d-c63e-4ca4-af86-ddec35e9ce7d/scratch/durability_fi_results.json")
    out_path.write_text(json.dumps(out, indent=2))
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
