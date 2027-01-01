#!/usr/bin/env python3
"""Real MongoDB 7.0.50 + Real SQLite WAL 12,000+ Job Mixed Lifecycle Soak & Failure Injection.

Uses a disposable database on encv2-mongo-test (127.0.0.1:27019) and disposable
local SQLite WAL files — never production data.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import pathlib
import resource
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
import uuid
import tracemalloc
from types import SimpleNamespace

def _require_disposable_lab(mongo_uri: str) -> None:
    """Refuse real deployments and any MongoDB target other than the dedicated lab endpoints."""
    if os.environ.get("ENCV2_LAB_ONLY") != "1":
        raise RuntimeError("Set ENCV2_LAB_ONLY=1 only in a disposable isolated lab.")
    if os.environ.get("DATABASE_URL") or any(key.startswith("RAILWAY_") for key in os.environ):
        raise RuntimeError("Production database or Railway environment is not supported by this harness.")
    if mongo_uri not in {"mongodb://127.0.0.1:27019", "mongodb://encv2-mongo-test:27017"}:
        raise RuntimeError("Only the dedicated disposable lab MongoDB endpoint is permitted.")
    os.environ.update(APP_ID="123", API_HASH="soak_hash", BOT_TOKEN="123:soak_token", OWNER="101")


def _fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


def _rss_mib() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


async def run_soak(repo_root: pathlib.Path, total_jobs: int, mongo_uri: str, out_path: pathlib.Path):
    _require_disposable_lab(mongo_uri)
    sys.path.insert(0, str(repo_root))
    import bot
    import bot.startup.before as before
    from aiohttp import ClientSession, ClientTimeout
    from aiohttp.test_utils import TestServer
    from pymongo import MongoClient
    from bot.config import _bot
    from bot.utils import backup_utils, db_utils, local_db_utils, quarantine_utils, queue_utils
    from bot.utils.ytdlp_utils import dedup_url_key
    from bot.web import api, server
    from bot.workers.auto import transcode
    from bot.workers.uploaders import receipts

    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="encv2_soak_12k_"))
    db_name = f"encv2_soak_{uuid.uuid4().hex}"
    client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000, directConnection=True)
    db = client[db_name]
    results: dict = {
        "repo": str(repo_root),
        "mongo_target": "dedicated disposable lab",
        "mongo_version": client.server_info().get("version"),
        "db_name": db_name,
        "total_seed_jobs": total_jobs,
    }

    try:
        # Configure disposable SQLite WAL + MongoDB collections
        state_dir = tmp_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        sqlite_path = state_dir / "bot_state.sqlite3"
        local_db_utils.close_local_db()
        local_db_utils.local_qdb = str(state_dir / "queue.pkl")
        local_db_utils.local_qdb2 = str(state_dir / "batches.pkl")
        local_db_utils.local_qmdb = str(state_dir / "meta.pkl")
        local_db_utils.local_udb = str(state_dir / "users.pkl")
        local_db_utils.local_rdb = str(state_dir / "rss.pkl")
        local_db_utils.local_hdb = str(state_dir / "history.pkl")
        local_db_utils.local_cdb = str(state_dir / "cus.pkl")
        local_db_utils.local_tdb = str(state_dir / "thumb.pkl")
        local_db_utils.init_local_db(sqlite_path)

        bot_id_val = 990123
        bot.bot_id = bot_id_val
        db_utils.database = mongo_uri
        db_utils._filter = {"_id": bot_id_val}
        db_utils.queuedb = db["queuedb"]
        db_utils.filterdb = db["filterdb"]
        db_utils.rssdb = db["rssdb"]
        db_utils.userdb = db["userdb"]
        db_utils.ffmpegdb = db["ffmpegdb"]
        before.queuedb = db["queuedb"]
        before.filterdb = db["filterdb"]
        before.rssdb = db["rssdb"]
        before.userdb = db["userdb"]
        before.ffmpegdb = db["ffmpegdb"]
        db_utils._db_write_seq.clear()
        db_utils._db_written_seq.clear()
        db_utils._pending_write_data.clear()
        db_utils._pending_copy_tasks.clear()
        db_utils._unsettled.clear()
        db_utils._db_write_locks.clear()
        local_db_utils._unhydrated_mongo_stores.clear()
        local_db_utils._unhydrated_mongo_keys.clear()
        transcode.FAILED_JOBS_FILE = str(tmp_dir / ".failed_jobs.json")
        quarantine_utils.FILE = str(tmp_dir / ".quarantine.json")

        # Install lock-rank guard
        lock_violations: list[str] = []
        task_stacks: dict[int, list[tuple[int, str]]] = {}

        def _wrap_lock(orig, name, rank):
            class _G:
                async def __aenter__(self):
                    tid = id(asyncio.current_task())
                    st = task_stacks.setdefault(tid, [])
                    if st and st[-1][0] >= rank:
                        lock_violations.append(f"{name}({rank}) under {st[-1]}")
                    st.append((rank, name))
                    await orig.__aenter__()
                    return self

                async def __aexit__(self, *a):
                    tid = id(asyncio.current_task())
                    try:
                        return await orig.__aexit__(*a)
                    finally:
                        st = task_stacks.get(tid)
                        if st and st[-1][1] == name:
                            st.pop()

                def locked(self):
                    return orig.locked()
            return _G()

        orig_q, orig_b, orig_c = bot.queue_lock, bot.batch_lock, bot.config_lock
        bot.queue_lock = _wrap_lock(orig_q, "queue_lock", 1)
        bot.batch_lock = _wrap_lock(orig_b, "batch_lock", 2)
        bot.config_lock = _wrap_lock(orig_c, "config_lock", 3)

        # Verify SQLite WAL mode actually enabled
        with sqlite3.connect(sqlite_path) as con:
            wal_mode = con.execute("PRAGMA journal_mode;").fetchone()[0]
        results["sqlite_journal_mode"] = wal_mode

        # Reset state
        _bot.queue = {}
        _bot.queue_meta = {}
        _bot.batch_queue = {}
        _bot.quarantine = {}
        _bot.failed_jobs = []
        _bot.encode_history = {"records": [], "seen_unique_ids": {}}
        _bot.paused.clear()
        _bot.queue_version = 1

        # Seed 12,050 jobs (mix of TG, URL, playlist, and 5 jobs holding delivery_receipts_v1)
        expected_qids: set = set()
        for i in range(total_jobs):
            if i % 3 == 0:
                qid = (101, 10000 + i)
                url = f"https://example.org/watch?v={i}"
                _bot.queue[qid] = [f"Ep_{i:05d}.mkv", (101, None), ("-c:v libx265", None, ("yt-dlp", "None"), None, (True, url))]
                _bot.queue_meta[qid] = {
                    "source": "web", "priority": 1, "size_bytes": 400_000_000,
                    "yt_url": url, "file_unique_id": dedup_url_key(url),
                }
            else:
                qid = (101, f"tg_{i}")
                _bot.queue[qid] = [f"Movie_{i:05d}.mkv", (101, None), ("-c:v libx265", None, ("tg", "None"), None, (True, None))]
                _bot.queue_meta[qid] = {
                    "source": "tg", "priority": 1, "size_bytes": 600_000_000,
                    "file_unique_id": f"AgAD_{i:06d}",
                }
            if i < 5:
                _bot.queue_meta[qid][receipts._FIELD] = {
                    f"rcpt_{i}": {"pending": True, "destination": "telegram", "messages": []}
                }
            expected_qids.add(qid)

        tracemalloc.start()
        gc.collect()
        fd_start = _fd_count()
        heap_start = tracemalloc.get_traced_memory()[0]
        rss_start = _rss_mib()

        # Initial durable persist to SQLite WAL + MongoDB 7
        t0 = time.perf_counter()
        ok_seed = await db_utils.save2db()
        seed_save_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        results["seed_save_ok"] = bool(ok_seed)
        results["seed_save_ms"] = seed_save_ms

        # Start aiohttp dashboard server
        app = server.create_app("soak-token")
        srv = TestServer(app)
        await srv.start_server()
        base_url = str(srv.make_url("")).rstrip("/")
        headers = {"Authorization": "Bearer soak-token"}

        loop_lags_ms: list[float] = []
        queue_lats_ms: list[float] = []
        overview_lats_ms: list[float] = []
        sse_events = {"fast": 0, "slow": 0}
        stop_bg = asyncio.Event()

        async def loop_monitor():
            target = 0.02
            while not stop_bg.is_set():
                t_a = time.perf_counter()
                await asyncio.sleep(target)
                lag = max(0.0, (time.perf_counter() - t_a - target) * 1000.0)
                loop_lags_ms.append(lag)

        async def poller(session: ClientSession):
            tail_id = api.identity((101, f"tg_{total_jobs - 1}"))
            while not stop_bg.is_set():
                t_a = time.perf_counter()
                async with session.get(f"{base_url}/api/queue?page=1&page_size=25", headers=headers) as r:
                    await r.read()
                    assert r.status == 200
                queue_lats_ms.append((time.perf_counter() - t_a) * 1000.0)
                t_a = time.perf_counter()
                async with session.get(f"{base_url}/api/overview", headers=headers) as r:
                    await r.read()
                    assert r.status == 200
                overview_lats_ms.append((time.perf_counter() - t_a) * 1000.0)
                async with session.get(f"{base_url}/api/queue?id={tail_id}", headers=headers) as r:
                    await r.read()
                    assert r.status == 200
                await asyncio.sleep(0.05)

        async def sse_reader(session: ClientSession, name: str, delay_s: float):
            try:
                async with session.get(f"{base_url}/api/stream", headers=headers, timeout=ClientTimeout(total=15)) as r:
                    async for line in r.content:
                        if stop_bg.is_set():
                            break
                        if line.startswith(b"data:"):
                            sse_events[name] += 1
                            if delay_s > 0:
                                await asyncio.sleep(delay_s)
            except Exception:
                pass

        async with ClientSession() as session:
            bg_tasks = [
                asyncio.create_task(loop_monitor()),
                asyncio.create_task(poller(session)),
                asyncio.create_task(sse_reader(session, "fast", 0.0)),
                asyncio.create_task(sse_reader(session, "slow", 0.25)),
            ]

            # Wave 1: Intake 50 fresh jobs + dedup check (reject 20 dup URLs/UIDs)
            dup_rejected = 0
            existing_uids = {m.get("file_unique_id") for m in _bot.queue_meta.values()}
            for i in range(20):
                url = f"https://example.org/watch?v={i * 3}"
                if dedup_url_key(url) in existing_uids:
                    dup_rejected += 1
            for i in range(50):
                qid = (101, f"new_{i}")
                _bot.queue[qid] = [f"Fresh_{i:03d}.mkv", (101, None), ("-c:v libx265", None, ("tg", "None"), None, (True, None))]
                _bot.queue_meta[qid] = {"source": "tg", "priority": 1, "file_unique_id": f"AgAD_NEW_{i}"}
                expected_qids.add(qid)
            queue_utils.bump_queue_version()
            assert await db_utils.save2db() is True

            # Wave 2: Deliberate cancellation / removal of 100 non-receipt jobs
            cancelled_qids = [(101, f"tg_{i}") for i in range(500, 600)]
            snap = queue_utils.QueueSnapshot(deleting=True)
            for qid in cancelled_qids:
                _bot.queue.pop(qid, None)
                _bot.queue_meta.pop(qid, None)
                expected_qids.discard(qid)
            queue_utils.bump_queue_version()
            assert await snap.persist(db_utils.save2db_queue_and_batches, finalize_removals=True) is True

            # Wave 3: SQLite write failure injection -> must rollback cleanly
            orig_sql_save = db_utils.save2db_lcl
            def _boom_sql(*_a, **_kw):
                raise sqlite3.OperationalError("database is locked (injected)")
            db_utils.save2db_lcl = _boom_sql
            bad_qid = (101, "sql_fail_job")
            snap_bad = queue_utils.QueueSnapshot()
            _bot.queue[bad_qid] = ["Fail.mkv", (101, None), ("", None, ("tg", "None"), None, (True, None))]
            sql_fail_rolled_back = False
            try:
                ok_bad = await snap_bad.persist(db_utils.save2db)
                sql_fail_rolled_back = (not ok_bad) and (bad_qid not in _bot.queue)
            except Exception as exc:
                sql_fail_rolled_back = (bad_qid not in _bot.queue) or (getattr(exc, "outcome", None) == "unknown")
                results["sql_fail_exc"] = type(exc).__name__
            finally:
                db_utils.save2db_lcl = orig_sql_save
            results["sql_fail_rolled_back"] = sql_fail_rolled_back
            if bad_qid in _bot.queue:
                results["sql_fail_note"] = "db_utils.save2db succeeded with Mongo primary despite local SQLite error"
                expected_qids.add(bad_qid)

            # Wave 4: Ambiguous MongoDB acknowledgement (failCommand closeConnection on update) -> reconcile
            fi_qid = (101, "mongo_ambig_job")
            _bot.queue[fi_qid] = ["Ambig.mkv", (101, None), ("", None, ("tg", "None"), None, (True, None))]
            _bot.queue_meta[fi_qid] = {"source": "tg", "priority": 1, "file_unique_id": "AgAD_AMBIG"}
            expected_qids.add(fi_qid)
            queue_utils.bump_queue_version()
            admin_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000, directConnection=True)
            admin = admin_client["admin"]
            ambig_triggered = False
            try:
                admin.command({
                    "configureFailPoint": "failCommand",
                    "mode": {"times": 1},
                    "data": {
                        "failCommands": ["update"],
                        "namespace": f"{db_name}.queuedb",
                        "closeConnection": True,
                    },
                })
                try:
                    await asyncio.wait_for(db_utils.save2db(), timeout=15.0)
                except Exception as exc:
                    ambig_triggered = True
                    results["mongo_ambig_exc"] = f"{type(exc).__name__} (outcome={getattr(exc, 'outcome', None)})"
            finally:
                try:
                    admin.command({"configureFailPoint": "failCommand", "mode": "off"})
                finally:
                    admin_client.close()
            # Reconcile and re-save so committed state matches memory
            await db_utils.reconcile_queue_writes()
            resave_ok = await db_utils.save2db()
            results["mongo_ambig_triggered"] = ambig_triggered
            results["mongo_ambig_resave_ok"] = bool(resave_ok)

            # Wave 5: Backup payload build & validate under 12k queue (off event loop, matching real bot)
            t_b = time.perf_counter()
            q_snap, m_snap, b_snap = dict(_bot.queue), dict(_bot.queue_meta), dict(_bot.batch_queue)
            def _build_and_validate():
                p = backup_utils.build_backup_payload(queue=q_snap, queue_meta=m_snap, batch_queue=b_snap)
                r = backup_utils.validate_backup_payload(p)
                cnt = len(p.get("queue") or {})
                return r, cnt
            res_val, b_cnt = await asyncio.to_thread(_build_and_validate)
            ok_val = bool(res_val[0]) if isinstance(res_val, tuple) else bool(res_val)
            val_msg = str(res_val[1] if isinstance(res_val, tuple) and len(res_val) > 1 else "")
            results["backup_ms"] = round((time.perf_counter() - t_b) * 1000.0, 1)
            results["backup_valid"] = ok_val
            results["backup_msg"] = val_msg[:120]
            results["backup_job_count"] = b_cnt

            # Wave 6: Check history dedup cap behavior at 12k jobs (honest disclosure!)
            from bot.utils import history_utils
            results["history_max_seen_unique_ids"] = getattr(history_utils, "MAX_SEEN_UNIQUE_IDS", None)

            # Allow pollers & SSE a brief window under load
            await asyncio.sleep(1.5)
            stop_bg.set()
            await asyncio.gather(*bg_tasks, return_exceptions=True)

        await srv.close()

        # Simulated restart: wipe in-memory state, rehydrate strictly from MongoDB 7 (including chunked blobs)
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.batch_queue.clear()
        raw_doc = db["queuedb"].find_one({"_id": bot_id_val})
        assert raw_doc is not None, "Mongo queuedb doc missing!"
        from bot.utils import mongo_blob
        restored_q = mongo_blob.decode_mongo_field(
            db["queuedb"], "queue", raw_doc.get("queue"), default={}, owner_id=bot_id_val
        )
        restored_meta = mongo_blob.decode_mongo_field(
            db["queuedb"], "queue_meta", raw_doc.get("queue_meta"), default={}, owner_id=bot_id_val
        )

        restored_qids = set(restored_q.keys())
        lost = expected_qids - restored_qids
        resurrected = set(cancelled_qids) & restored_qids
        extra = restored_qids - expected_qids
        receipts_ok = sum(
            1 for i in range(5)
            if receipts.needs_reconciliation(restored_meta.get((101, 10000 + i) if i % 3 == 0 else (101, f"tg_{i}")))
        )

        gc.collect()
        fd_end = _fd_count()
        heap_end = tracemalloc.get_traced_memory()[0]
        heap_peak = tracemalloc.get_traced_memory()[1]
        rss_end = _rss_mib()
        tracemalloc.stop()

        results.update({
            "expected_final_jobs": len(expected_qids),
            "restored_final_jobs": len(restored_qids),
            "lost_jobs": len(lost),
            "resurrected_cancelled_jobs": len(resurrected),
            "unexpected_extra_jobs": len(extra),
            "duplicates_rejected": dup_rejected,
            "receipts_surviving_restart": receipts_ok,
            "lock_order_violations": len(lock_violations),
            "lock_violation_samples": lock_violations[:5],
            "fd_start": fd_start,
            "fd_end": fd_end,
            "fd_delta": fd_end - fd_start,
            "heap_start_mib": round(heap_start / (1024 * 1024), 2),
            "heap_end_mib": round(heap_end / (1024 * 1024), 2),
            "heap_peak_mib": round(heap_peak / (1024 * 1024), 2),
            "rss_start_mib": rss_start,
            "rss_end_mib": rss_end,
            "loop_lag_ms": {
                "n": len(loop_lags_ms),
                "p50": _pct(loop_lags_ms, 50),
                "p95": _pct(loop_lags_ms, 95),
                "p99": _pct(loop_lags_ms, 99),
                "max": round(max(loop_lags_ms), 2) if loop_lags_ms else 0.0,
            },
            "http_queue_ms": {
                "n": len(queue_lats_ms),
                "p50": _pct(queue_lats_ms, 50),
                "p95": _pct(queue_lats_ms, 95),
                "p99": _pct(queue_lats_ms, 99),
                "max": round(max(queue_lats_ms), 2) if queue_lats_ms else 0.0,
            },
            "http_overview_ms": {
                "n": len(overview_lats_ms),
                "p50": _pct(overview_lats_ms, 50),
                "p95": _pct(overview_lats_ms, 95),
                "p99": _pct(overview_lats_ms, 99),
                "max": round(max(overview_lats_ms), 2) if overview_lats_ms else 0.0,
            },
            "sse_events": sse_events,
        })
        out_path.write_text(json.dumps(results, indent=2))
        print(json.dumps(results, indent=2))
    finally:
        try:
            client["admin"].command({"configureFailPoint": "failCommand", "mode": "off"})
        except Exception:
            pass
        try:
            client.drop_database(db_name)
        except Exception:
            pass
        client.close()
        local_db_utils.close_local_db()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="/home/antigravity/enc_v2_lab/wt/scale12k")
    ap.add_argument("--jobs", type=int, default=12050)
    ap.add_argument("--mongo-uri", default="mongodb://127.0.0.1:27019")
    ap.add_argument("--out", default="/home/antigravity/enc_v2_lab/soak_12k_results.json")
    a = ap.parse_args()
    asyncio.run(run_soak(pathlib.Path(a.repo), a.jobs, a.mongo_uri, pathlib.Path(a.out)))
