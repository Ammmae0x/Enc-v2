"""Deterministic regression tests for P0 Gap D: generation-scoped MongoDB terminal ack,
fail-closed terminal failure paths, non-truncating backup restore/merge, and selective recovery."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils import (
    backup_utils,
    db_utils,
    journal_utils,
    local_db_utils,
    quarantine_utils,
)
from bot.utils import host_circuit_breaker as cb
from bot.utils.media_registry import classify_media_error
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode as tc
from bot.workers.auto import (
    transcode_download,
    transcode_encode,
    transcode_encode_exec,
    transcode_post,
)
from bot.workers.auto import transcode_retry as retry
from bot.workers.handlers import media_tools
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult
from bot.workers.uploaders.receipts import DeliveryReceipts


def _make_job_entry(
    name: str,
    *,
    sender_id: int = 1001,
    uri: str | None = None,
    backend: str = "tg",
) -> list:
    if uri:
        return [name, (sender_id, None), ("v1", "", (backend, "None"), None, (True, uri))]
    return [name, (sender_id, None), ("v1", "", ("tg", "None"), None, (False, None))]


def _make_failed_snapshot(
    qid: tuple[int, int],
    name: str,
    *,
    reason: str,
    err_type: str = "DOWNLOAD",
    category: str = "TRANSIENT_NET",
    is_transient: bool = True,
    recovery_category: str | None = None,
    uri: str | None = None,
    backend: str = "yt-dlp",
    queue_meta: dict | None = None,
    timestamp: float = 1700000000.0,
) -> dict:
    rec = {
        "queue_id": qid,
        "name": name,
        "reason": reason,
        "err_type": err_type,
        "category": category,
        "is_transient": is_transient,
        "timestamp": timestamp,
        "job_entry": _make_job_entry(name, uri=uri, backend=backend),
        "queue_meta": queue_meta,
    }
    if recovery_category is not None:
        rec["recovery_category"] = recovery_category
    return rec


@pytest.fixture
def isolated_durability_state(monkeypatch, tmp_path):
    """Isolate queue, failed_jobs, quarantine, journal, and Mongo mirror state per test."""
    failed_path = tmp_path / ".failed_jobs.json"
    quarantine_path = tmp_path / ".quarantine.json"
    journal_path = tmp_path / ".job_journal.json"

    monkeypatch.setattr(tc, "FAILED_JOBS_FILE", str(failed_path))
    monkeypatch.setattr(quarantine_utils, "STORE", quarantine_path)
    monkeypatch.setattr(journal_utils, "JOURNAL_FILE", str(journal_path))

    monkeypatch.setattr(tc._bot, "queue", {})
    monkeypatch.setattr(tc._bot, "queue_meta", {})
    monkeypatch.setattr(tc._bot, "batch_queue", {})
    monkeypatch.setattr(tc._bot, "failed_jobs", [])
    monkeypatch.setattr(tc._bot, "quarantine", {})
    monkeypatch.setattr(tc, "_job_attempts", {})
    monkeypatch.setattr(tc, "_scope_cooldowns", {})
    monkeypatch.setattr(tc, "_scope_reentry", {})

    monkeypatch.setattr(db_utils, "_mirror_states", {})
    monkeypatch.setattr(db_utils, "_PENDING_MIRRORS", set())
    monkeypatch.setattr(local_db_utils, "_unhydrated_mongo_keys", set())
    monkeypatch.setattr(local_db_utils, "_unhydrated_mongo_stores", set())
    monkeypatch.setattr(tc.entime, "ind_pause", False)
    monkeypatch.setattr(tc.entime, "time", 0)
    monkeypatch.setattr(tc.entime, "msg", [])
    monkeypatch.setattr(retry, "_MONGO_ACK_TIMEOUT_SECONDS", 0.15)

    return SimpleNamespace(
        failed_path=failed_path,
        quarantine_path=quarantine_path,
        journal_path=journal_path,
        tmp_path=tmp_path,
    )


# ----------------------------------------------------------------------
# 1. Host cooldown before transfer -> 0 attempts consumed, queue retained, bounded retry deadline
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_host_cooldown_before_transfer_consumes_zero_attempts_and_retains_queue(
    isolated_durability_state, monkeypatch
):
    qid = (-100, 101)
    url = "https://cdn.example.test/episode_01.mp4"
    entry = _make_job_entry("episode_01.mp4", uri=url, backend="yt-dlp")
    _bot.queue[qid] = entry
    _bot.queue_meta[qid] = {"priority": 1, "preset": "hevc720_railway"}

    monkeypatch.setattr(cb, "breaker", SimpleNamespace(cooldown=lambda host: 45 if host == "cdn.example.test" else 0, snapshot=list))
    save_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(tc, "save2db", save_mock)
    monkeypatch.setattr(tc, "save2db_queue_and_batches", save_mock)
    monkeypatch.setattr(tc.time, "time", lambda: 1000.0)
    monkeypatch.setattr(tc.random, "uniform", lambda *_: 1.0)

    for _ in range(3):
        assert await tc.schedule_retry(
            qid,
            "Media host cooling down",
            scope="host:cdn.example.test",
            cooldown_only=True,
        )

    assert qid in _bot.queue
    assert tc.retry_attempts(qid) == 0
    retry_row = _bot.queue_meta[qid]["retry"]
    assert retry_row["attempts"] == 0
    assert retry_row["scope"] == "host:cdn.example.test"
    assert 1000.0 < retry_row["eligible_at"] == 1045.0
    assert not _bot.failed_jobs


# ----------------------------------------------------------------------
# 2. Real network transfer failure -> attempt incremented, retry cap enforced
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_network_transfer_failure_increments_attempts_and_enforces_cap(
    isolated_durability_state, monkeypatch
):
    qid = (-100, 102)
    url = "https://cdn.example.test/episode_02.mp4"
    _bot.queue[qid] = _make_job_entry("episode_02.mp4", uri=url, backend="yt-dlp")
    _bot.queue_meta[qid] = {"priority": 1}

    monkeypatch.setattr(cb, "breaker", SimpleNamespace(cooldown=lambda _: 0, snapshot=list))
    monkeypatch.setattr(tc, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(tc, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(tc.time, "time", lambda: 2000.0)
    monkeypatch.setattr(tc.random, "uniform", lambda *_: 1.0)

    # First real transfer failure consumes attempt 1 (< MAX_JOB_RETRIES=2)
    assert await tc.schedule_retry(qid, "Download timed out", scope="host:cdn.example.test") is True
    assert tc.retry_attempts(qid) == 1
    assert _bot.queue_meta[qid]["retry"]["attempts"] == 1
    assert _bot.queue_meta[qid]["retry"]["eligible_at"] == 2060.0

    # Second real transfer failure reaches MAX_JOB_RETRIES=2 -> cap enforced
    assert await tc.schedule_retry(qid, "Download timed out", scope="host:cdn.example.test") is False
    assert tc.retry_attempts(qid) == 1
    assert qid in _bot.queue


# ----------------------------------------------------------------------
# 3. Auth/policy source -> excluded from automatic replay
# ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_err",
    [
        "Sign in to view this video",
        "JavaScript challenge, verify you are human",
        "This video is unavailable in your region",
        "HTTP 403 Forbidden",
    ],
)
async def test_auth_or_policy_source_excluded_from_automatic_replay(
    isolated_durability_state, monkeypatch, raw_err
):
    summary = classify_media_error(raw_err)["summary"] if "403" not in raw_err else raw_err
    assert retry.recovery_category(summary, "DOWNLOAD") == "auth_or_policy"
    assert retry.download_retry_scope(summary, None, "cdn.example.test") is None

    qid = (-100, 103)
    entry = _make_job_entry("private.mp4", uri="https://cdn.example.test/private.mp4", backend="yt-dlp")
    monkeypatch.setattr(db_utils, "database", None)
    await retry.record_failure(qid, "private.mp4", summary, job_val=entry, err_type="DOWNLOAD")
    assert len(_bot.failed_jobs) == 1
    assert _bot.failed_jobs[0]["recovery_category"] == "auth_or_policy"
    assert _bot.failed_jobs[0]["category"] == "AUTH_OR_POLICY"
    assert _bot.failed_jobs[0]["is_transient"] is False

    monkeypatch.setattr(media_tools, "save2db", AsyncMock(return_value=True))
    requeued, already, unretryable = await media_tools._requeue_failed_jobs(only_transient=True)
    assert (requeued, already, unretryable) == (0, 0, 0)
    assert qid not in _bot.queue
    assert len(_bot.failed_jobs) == 1


# ----------------------------------------------------------------------
# 4. Stale historical failed records -> repaired classification after persisted roundtrip
# ----------------------------------------------------------------------


def test_stale_historical_failed_records_repaired_across_persisted_roundtrip(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", None)
    stale_auth = {
        "queue_id": [-100, 201],
        "queue_id_is_tuple": True,
        "name": "cookie_gated.mp4",
        "reason": "Cookie, login, or password required — only public non-paywalled videos are supported.",
        "err_type": "DOWNLOAD",
        "category": "TRANSIENT_NET",
        "is_transient": True,
        "recovery_category": "transient_network",
        "timestamp": 1700000001.0,
        "job_entry": _make_job_entry("cookie_gated.mp4", uri="https://cdn.example.test/c.mp4", backend="yt-dlp"),
        "queue_meta": {"priority": 1},
    }
    stale_cooldown = {
        "queue_id": [-100, 202],
        "queue_id_is_tuple": True,
        "name": "rate_limited.mp4",
        "reason": "Media host cooling down",
        "err_type": "DOWNLOAD",
        "category": "CODEC_CONFIG",
        "is_transient": False,
        "recovery_category": "ffmpeg_stream_compat",
        "timestamp": 1700000002.0,
        "job_entry": _make_job_entry("rate_limited.mp4", uri="https://cdn.example.test/r.mp4", backend="yt-dlp"),
        "queue_meta": {"priority": 2, "preset": "hevc720_railway"},
    }
    isolated_durability_state.failed_path.write_text(
        json.dumps([stale_auth, stale_cooldown]), encoding="utf-8"
    )

    loaded = retry.load_failed_jobs_from_disk()
    assert loaded == 2
    assert retry.persist_failed_jobs() is True

    persisted = json.loads(isolated_durability_state.failed_path.read_text(encoding="utf-8"))
    by_qid = {tuple(row["queue_id"]): row for row in persisted}
    assert by_qid[(-100, 201)]["recovery_category"] == "auth_or_policy"
    assert by_qid[(-100, 201)]["is_transient"] is False
    assert by_qid[(-100, 202)]["recovery_category"] == "cdn_rate_limit"
    assert by_qid[(-100, 202)]["is_transient"] is True


# ----------------------------------------------------------------------
# 5. Failed store at capacity (200) -> original receipts untouched, new queue item retained
#    (both live record_failure AND backup restore/merge)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_store_at_capacity_200_keeps_original_receipts_and_retains_new_queue_item(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", None)
    original = [
        _make_failed_snapshot(
            (-100, idx),
            f"existing_{idx}.mp4",
            reason="Media host cooling down",
            uri=f"https://cdn.example.test/e_{idx}.mp4",
        )
        for idx in range(1, 201)
    ]
    _bot.failed_jobs[:] = list(original)
    new_qid = (-100, 999)
    new_entry = _make_job_entry("overflow.mp4", uri="https://cdn.example.test/overflow.mp4", backend="yt-dlp")
    _bot.queue[new_qid] = new_entry

    pause = Mock()
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)

    with pytest.raises(retry.FailedRecordPersistenceError, match="capacity"):
        await retry.record_failure(new_qid, "overflow.mp4", "Download timed out", job_val=new_entry, err_type="DOWNLOAD")

    assert len(_bot.failed_jobs) == 200
    assert [row["queue_id"] for row in _bot.failed_jobs] == [row["queue_id"] for row in original]
    assert new_qid in _bot.queue
    pause.assert_called_once_with()


@pytest.mark.asyncio
async def test_backup_restore_merge_and_replace_refuse_destructive_truncation_at_capacity(
    isolated_durability_state, monkeypatch, caplog
):
    monkeypatch.setattr(db_utils, "database", None)
    original = [
        _make_failed_snapshot(
            (-100, idx),
            f"existing_{idx}.mp4",
            reason="Media host cooling down",
            uri=f"https://cdn.example.test/e_{idx}.mp4",
        )
        for idx in range(1, 201)
    ]
    _bot.failed_jobs[:] = list(original)
    _bot.queue[(-100, 500)] = _make_job_entry("queued_ok.mp4")

    merge_backup = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {"queue_id": [-100, 501], "queue_id_is_tuple": True, "entry": _make_job_entry("incoming_q.mp4")}
        ],
        "failed_jobs": [
            {
                "queue_id": [-100, 777],
                "queue_id_is_tuple": True,
                "name": "incoming_fail.mp4",
                "reason": "Download timed out",
                "err_type": "DOWNLOAD",
            }
        ],
    }

    # Preview surfaces clear owner warning without mutating anything
    preview = await backup_utils.restore_backup_payload(merge_backup, mode="merge", dry_run=True, persist_db=False)
    assert any("Refused destructive truncation" in w for w in preview.get("warnings", []))
    assert len(_bot.failed_jobs) == 200

    # Real merge refuses destructive truncation and leaves existing 200 receipts & queue untouched
    with pytest.raises(ValueError, match="Refused destructive truncation"):
        await backup_utils.restore_backup_payload(merge_backup, mode="merge", persist_db=False)

    assert len(_bot.failed_jobs) == 200
    assert [r["queue_id"] for r in _bot.failed_jobs] == [r["queue_id"] for r in original]
    assert list(_bot.queue.keys()) == [(-100, 500)]

    # Replace mode with 201 distinct failed jobs also refuses destructive truncation
    replace_backup = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {"queue_id": [-100, 502], "queue_id_is_tuple": True, "entry": _make_job_entry("rep.mp4")}
        ],
        "failed_jobs": [
            {
                "queue_id": [-100, idx],
                "queue_id_is_tuple": True,
                "name": f"rep_{idx}.mp4",
                "reason": "Download timed out",
                "err_type": "DOWNLOAD",
            }
            for idx in range(1, 202)
        ],
    }
    with pytest.raises(ValueError, match="Refused destructive truncation"):
        await backup_utils.restore_backup_payload(replace_backup, mode="replace", persist_db=False)

    assert len(_bot.failed_jobs) == 200
    assert [r["queue_id"] for r in _bot.failed_jobs] == [r["queue_id"] for r in original]
    assert list(_bot.queue.keys()) == [(-100, 500)]

    # persist_failed_jobs and load_failed_jobs_from_disk never silently truncate legacy >200 rows
    _bot.failed_jobs.append(
        _make_failed_snapshot((-100, 201), "legacy_201.mp4", reason="Download timed out")
    )
    assert retry.persist_failed_jobs() is True
    on_disk = json.loads(isolated_durability_state.failed_path.read_text(encoding="utf-8"))
    assert len(on_disk) == 201
    _bot.failed_jobs.clear()
    assert retry.load_failed_jobs_from_disk() == 201
    assert len(_bot.failed_jobs) == 201


# ----------------------------------------------------------------------
# 6. Local atomic write error OR MongoDB mirror failure/timeout -> fail closed
#    (generation-scoped ack, no unrelated flush, no shared-task cancellation,
#     no queue retirement, no premature output/checkpoint deletion, acquisition paused)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generation_scoped_mongo_ack_ignores_unrelated_hanging_mirror_and_never_cancels_shared_task(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")

    presets_started = asyncio.Event()
    presets_release = asyncio.Event()
    presets_cancelled = False
    fj_gate = asyncio.Event()
    fj_cancelled = False
    fj_writes = []

    async def fake_save2db2(payload, db):
        nonlocal presets_cancelled, fj_cancelled
        if db == "presets":
            presets_started.set()
            try:
                await presets_release.wait()
            except asyncio.CancelledError:
                presets_cancelled = True
                raise
            return True
        if db == "failed_jobs":
            fj_writes.append(payload)
            try:
                await fj_gate.wait()
            except asyncio.CancelledError:
                fj_cancelled = True
                raise
            return True
        return True

    monkeypatch.setattr(db_utils, "save2db2", fake_save2db2)

    # Start an unrelated hanging mirror for "presets"
    p_gen = db_utils.schedule_mongo_mirror({"preset": "slow"}, "presets")
    assert p_gen == 1
    await presets_started.wait()

    # 6a: failed_jobs succeeds immediately without waiting on or flushing "presets"
    fj_gate.set()
    qid = (-100, 301)
    entry = _make_job_entry("ok_ack.mp4")
    _bot.queue[qid] = entry
    await retry.record_failure(qid, "ok_ack.mp4", "Download timed out", job_val=entry, err_type="DOWNLOAD")
    assert len(fj_writes) == 1
    assert db_utils.mongo_mirror_status("presets") == "pending"
    assert not presets_cancelled
    assert not tc.entime.ind_pause

    # 6b: failed_jobs mirror times out -> fails closed WITHOUT cancelling shared mirror task
    fj_gate.clear()
    monkeypatch.setattr(retry, "_MONGO_ACK_TIMEOUT_SECONDS", 0.05)
    qid2 = (-100, 302)
    entry2 = _make_job_entry("slow_ack.mp4")
    _bot.queue[qid2] = entry2
    pause = Mock()
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)

    with pytest.raises(retry.FailedRecordPersistenceError, match="MongoDB acknowledgement unconfirmed"):
        await retry.record_failure(qid2, "slow_ack.mp4", "Download timed out", job_val=entry2, err_type="DOWNLOAD")

    assert qid2 in _bot.queue
    assert any(r["queue_id"] == qid2 for r in _bot.failed_jobs)
    assert any(r["queue_id"] == [-100, 302] for r in json.loads(isolated_durability_state.failed_path.read_text()))
    pause.assert_called_once_with()
    assert not fj_cancelled
    assert not presets_cancelled

    # Shared mirror task is still alive and completes cleanly when MongoDB recovers
    loop = asyncio.get_running_loop()
    fj_state = db_utils._mirror_states[loop]["failed_jobs"]
    assert fj_state.task is not None and not fj_state.task.done()
    fj_gate.set()
    presets_release.set()
    assert await db_utils.await_mongo_mirror_ack("failed_jobs", fj_state.generation, timeout=2.0) is True
    assert await db_utils.await_mongo_mirror_ack("presets", p_gen, timeout=2.0) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["local_write_error", "mongo_error", "mongo_timeout", "quarantine_mongo_error"])
async def test_record_failure_fails_closed_on_local_or_mongo_failure_preserving_state(
    isolated_durability_state, monkeypatch, failure_mode
):
    qid = (-100, 310)
    entry = _make_job_entry("fragile.mkv")
    _bot.queue[qid] = entry
    pause = Mock()
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)
    warnings = []
    monkeypatch.setattr(tc.LOGS, "warning", lambda msg, *args: warnings.append(msg % args if args else str(msg)))

    release = asyncio.Event()
    if failure_mode == "local_write_error":
        monkeypatch.setattr(db_utils, "database", None)
        monkeypatch.setattr(tc, "atomic_write_text", Mock(side_effect=OSError("disk full")))
    elif failure_mode == "mongo_error":
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
        monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=False))
    elif failure_mode == "mongo_timeout":
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
        monkeypatch.setattr(retry, "_MONGO_ACK_TIMEOUT_SECONDS", 0.04)

        async def slow_write(payload, db):
            await release.wait()
            return True

        monkeypatch.setattr(db_utils, "save2db2", slow_write)
    elif failure_mode == "quarantine_mongo_error":
        monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
        monkeypatch.setattr(_bot, "quarantine_max_failures", 1)

        async def fail_quarantine(payload, db):
            return db != "quarantine"

        monkeypatch.setattr(db_utils, "save2db2", fail_quarantine)

    err_type = "INPUT_INVALID" if failure_mode == "quarantine_mongo_error" else "DOWNLOAD"
    reason = "Invalid data found when processing input" if failure_mode == "quarantine_mongo_error" else "Download timed out"

    try:
        with pytest.raises(retry.FailedRecordPersistenceError):
            await retry.record_failure(qid, "fragile.mkv", reason, job_val=entry, err_type=err_type)

        assert qid in _bot.queue
        pause.assert_called_once_with()
        assert any("Owner action required" in w and "/pause off" in w for w in warnings)
        if failure_mode == "local_write_error":
            assert not _bot.failed_jobs
            assert not isolated_durability_state.failed_path.exists()
        else:
            # Local snapshot preserved on uncertain/failed MongoDB ack
            assert isolated_durability_state.failed_path.exists()
            if failure_mode == "quarantine_mongo_error":
                assert isolated_durability_state.quarantine_path.exists()
    finally:
        release.set()
        if db_utils._PENDING_MIRRORS:
            await asyncio.gather(*list(db_utils._PENDING_MIRRORS), return_exceptions=True)


@pytest.mark.asyncio
async def test_download_terminal_failure_does_not_swallow_persistence_error_or_retire(
    isolated_durability_state, monkeypatch
):
    """Audit check: transcode_download.acquire's except Exception must NOT catch FailedRecordPersistenceError and retire."""
    qid = (-100, 320)
    entry = _make_job_entry("dl_fail.mp4", uri="https://cdn.example.test/dl_fail.mp4", backend="yt-dlp")
    _bot.queue[qid] = entry

    dl_mock = SimpleNamespace(
        is_cancelled=False,
        download_error="HTTP 404 Not Found",
        host_cooldown_deferred=False,
        path=None,
        start=AsyncMock(return_value=None),
        un_register=Mock(),
        clean_download=AsyncMock(),
        dashboard_progress=SimpleNamespace(display_name=""),
    )
    retire_spy = AsyncMock()
    monkeypatch.setattr(tc, "downloader", lambda *a, **kw: dl_mock)
    monkeypatch.setattr(tc, "report_failed_download", AsyncMock(return_value=None))
    monkeypatch.setattr(tc, "retire_job", retire_spy)
    monkeypatch.setattr(tc, "record_failure", AsyncMock(side_effect=retry.FailedRecordPersistenceError("mongo ack timeout")))
    monkeypatch.setattr(tc.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(tc, "_is_quiet_mode", lambda: True)
    monkeypatch.setattr(tc, "_update_quiet_dashboard", AsyncMock())
    monkeypatch.setattr(tc.tg_gate, "get_cached_user", AsyncMock(return_value=None))
    monkeypatch.setattr(tc, "cache_dl", AsyncMock(return_value=False))
    monkeypatch.setattr(tc, "get_disk_guard_status", lambda **kw: {"ok": True, "free_gb": 50.0})

    ctx = tc.TranscodeJob()
    with pytest.raises(retry.FailedRecordPersistenceError, match="mongo ack timeout"):
        await transcode_download.acquire(ctx)

    retire_spy.assert_not_awaited()
    assert qid in _bot.queue


@pytest.mark.asyncio
@pytest.mark.parametrize("path_kind", ["output_validation", "inline_upload", "pipeline_upload", "mux_failure", "encode_failure"])
async def test_terminal_paths_preserve_queue_output_and_checkpoint_when_persistence_fails(
    isolated_durability_state, monkeypatch, path_kind
):
    qid = (-100, 330)
    tmp_path = isolated_durability_state.tmp_path
    dl_file = tmp_path / "source.mkv"
    out_file = tmp_path / "encoded.mkv"
    dl_file.write_bytes(b"source-media")
    out_file.write_bytes(b"encoded-media")

    entry = _make_job_entry("source.mkv")
    _bot.queue[qid] = entry
    journal_utils.record_checkpoint(
        qid, "ENCODED", pass_index=0, dl_path=str(dl_file), out_path=str(out_file), source_name="source.mkv"
    )

    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=False))
    pause = Mock()
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)
    retire_spy = AsyncMock()
    monkeypatch.setattr(tc, "retire_job", retire_spy)

    if path_kind == "output_validation":
        ctx = tc.TranscodeJob(
            queue_id=qid,
            queue=_bot.queue,
            name="source.mkv",
            job_val=entry,
            _id="enc:1",
            dl=str(dl_file),
            out=str(out_file),
            encode=SimpleNamespace(get_stderr_text=lambda: "bad output"),
        )
        with pytest.raises(retry.FailedRecordPersistenceError):
            await transcode_encode._invalid_output(ctx, "Duration mismatch")
        retire_spy.assert_not_awaited()
    elif path_kind == "inline_upload":
        ctx = tc.TranscodeJob(
            queue_id=qid,
            queue=_bot.queue,
            chat_id=-100,
            target_chat_id=-100,
            target_c_id=-100,
            name="source.mkv",
            job_val=entry,
            _id="enc:2",
            dl=str(dl_file),
            out=str(out_file),
            eet=10.0,
            _set=5.0,
            sdt=1.0,
            edt=2.0,
            sut=10.0,
            dtime="1s",
            etime="5s",
            nani="ffmpeg",
            decisions={"category": "anime"},
            policies={"video_cover_mode": "smart_frame", "hd_video_cover": True},
            quiet_mode=True,
        )
        failed_stage = UploadStageResult(
            telegram=UploadResult("telegram", False, "FAILED", error="permanent reject", retryable=False),
            turbo=None,
        )
        monkeypatch.setattr(tc, "_build_effective_job_caption", AsyncMock(return_value=("cap", {}, None, None)))
        monkeypatch.setattr(tc, "_update_quiet_dashboard", AsyncMock())
        monkeypatch.setattr(tc, "upload_to_all", AsyncMock(return_value=failed_stage))
        monkeypatch.setattr(tc, "cleanup_split_upload_state", AsyncMock())
        monkeypatch.setattr(pipeline_mod, "is_pipeline_overlap_enabled", lambda: False)
        with pytest.raises(retry.FailedRecordPersistenceError):
            await transcode_post.deliver(ctx)
        retire_spy.assert_not_awaited()
        tc.cleanup_split_upload_state.assert_not_awaited()
    elif path_kind == "pipeline_upload":
        mgr = pipeline_mod.UploadPipelineManager(maxsize=1)
        upload_ctx = pipeline_mod.UploadJobContext(
            queue_id=qid,
            chat_id=-100,
            target_chat_id=-100,
            target_c_id=-100,
            enc_id="enc:3",
            log_enc_id=None,
            name="source.mkv",
            fname="encoded.mkv",
            out=str(out_file),
            dl_to_clean=str(dl_file),
            dl_client=None,
            used_prefetch=False,
            thumb_path=None,
            src_uri=None,
            org_size=12,
            out_size=13,
            meta={},
            job_val=entry,
            message=None,
            msg_p=None,
            msg_t=None,
            op=None,
            sender_id=1001,
            sender_id_num=1001,
            caption="cap",
            caption_template=None,
            caption_context=None,
            caption_parse_mode=None,
            spoiler=False,
            src_meta=None,
            sminfo=None,
            input_duration=10.0,
            encode_s=5.0,
            etime="5s",
            dl_s=1.0,
            dtime="1s",
            mux_msg="",
            pass_idx=0,
            param_file="ffmpeg.txt",
            pending_files=(),
            remaining_jobs=1,
            template_hash="tpl",
            nani="ffmpeg",
            checkpoint_stage="ENCODED",
            resumed_stage=None,
            ckpt_uploaded_targets=frozenset(),
            upload_targets=("telegram",),
            log_channel=None,
            fchannel=None,
            fbanner=False,
            fsticker=None,
            fcodec=None,
            v="",
            f="",
            n=None,
            ani=False,
            rlsgrp=None,
            select=None,
            cached_dl=False,
            quiet_mode=True,
            job_preset_name=None,
        )
        failed_stage = UploadStageResult(
            telegram=UploadResult("telegram", False, "FAILED", error="permanent reject", retryable=False),
            turbo=None,
        )
        monkeypatch.setattr(tc, "upload_to_all", AsyncMock(return_value=failed_stage))
        monkeypatch.setattr(tc, "_update_quiet_dashboard", AsyncMock())
        save_spy = AsyncMock(return_value=True)
        monkeypatch.setattr(tc, "save2db_queue_and_batches", save_spy)
        await mgr._process_job(upload_ctx)
        save_spy.assert_not_awaited()
    elif path_kind == "mux_failure":
        mux_enc = SimpleNamespace(
            process=SimpleNamespace(returncode=1),
            is_cancelled=False,
            _killed_by_watchdog=False,
            _stall_action=None,
            content_category=None,
            start=AsyncMock(),
            callback=AsyncMock(),
            await_completion=AsyncMock(return_value=(b"", b"Muxer error")),
            get_stderr_text=lambda: "Muxer error",
        )
        ctx = tc.TranscodeJob(
            queue_id=qid,
            queue=_bot.queue,
            chat_id=-100,
            name="source.mkv",
            job_val=entry,
            _id="enc:4",
            dl=str(dl_file),
            out=str(out_file),
            v="v1",
            f="",
            n=None,
            ani=False,
            param_file="ffmpeg.txt",
            download_ready=True,
        )
        ctx.resume.stage = "ENCODED"
        ctx.resume.output = str(out_file)
        monkeypatch.setattr(tc, "_resolve_encode_template", lambda *a: ("ffmpeg -i {} {}", None, None))
        monkeypatch.setattr(tc, "parse", AsyncMock(return_value=("encoded.mkv", "meta")))
        monkeypatch.setattr(tc, "safe_join_under", lambda _d, name: str(tmp_path / name))
        monkeypatch.setattr(tc, "dynamicthumb", AsyncMock(return_value=("Title", None, None, None)))
        monkeypatch.setattr(tc, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None)))
        monkeypatch.setattr(tc, "validate_input_file", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(tc, "get_file_duration", AsyncMock(return_value=10.0))
        monkeypatch.setattr(tc, "_evaluate_post_probe_autorules", AsyncMock(return_value=(set(), None, {}, {})))
        monkeypatch.setattr(tc, "encoder", lambda *a, **kw: mux_enc)
        monkeypatch.setattr(tc, "_wait_if_paused_for_encode", AsyncMock())
        monkeypatch.setattr(tc, "report_encode_status", AsyncMock())
        monkeypatch.setattr(tc.asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(transcode_encode_exec, "_read_mux_args", lambda: "-map 0")
        monkeypatch.setattr(
            tc,
            "file_exists",
            lambda p: True if p == tc.mux_file else (p in (str(dl_file), str(out_file))),
        )
        with pytest.raises(retry.FailedRecordPersistenceError):
            await transcode_encode_exec.run_encode(ctx, transcode_encode._invalid_output, transcode_encode._invalid_final)
        retire_spy.assert_not_awaited()
    elif path_kind == "encode_failure":
        fail_enc = SimpleNamespace(
            process=SimpleNamespace(returncode=1),
            is_cancelled=False,
            _killed_by_watchdog=False,
            _stall_action=None,
            _oom_fallback_used=False,
            oom_codec_changed=False,
            get_stderr_text=lambda: "Unknown encoder libx999",
        )
        ctx = tc.TranscodeJob(
            queue_id=qid,
            queue=_bot.queue,
            chat_id=-100,
            name="source.mkv",
            job_val=entry,
            _id="enc:5",
            dl=str(dl_file),
            out=str(out_file),
            v="v1",
            f="",
            n=None,
            ani=False,
            param_file="ffmpeg.txt",
            download_ready=True,
        )
        monkeypatch.setattr(tc, "_resolve_encode_template", lambda *a: ("ffmpeg -i {} -c:v libx265 {}", None, None))
        monkeypatch.setattr(tc, "parse", AsyncMock(return_value=("encoded.mkv", "meta")))
        monkeypatch.setattr(tc, "safe_join_under", lambda _d, name: str(tmp_path / name))
        monkeypatch.setattr(tc, "dynamicthumb", AsyncMock(return_value=("Title", None, None, None)))
        monkeypatch.setattr(tc, "another", AsyncMock(return_value=("ffmpeg -i {} -c:v libx265 {}", None, None)))
        monkeypatch.setattr(tc, "validate_input_file", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(tc, "get_file_duration", AsyncMock(return_value=10.0))
        monkeypatch.setattr(tc, "_evaluate_post_probe_autorules", AsyncMock(return_value=(set(), None, {}, {})))
        monkeypatch.setattr(tc, "_wait_if_paused_for_encode", AsyncMock())
        monkeypatch.setattr(tc, "report_encode_status", AsyncMock())
        monkeypatch.setattr(transcode_encode_exec, "execute_attempts", AsyncMock(side_effect=lambda c, cmd: (setattr(c, "encode", fail_enc) or (cmd, b"", b"Unknown encoder"))))
        monkeypatch.setattr(tc, "file_exists", lambda p: p in (str(dl_file), str(out_file)))
        with pytest.raises(retry.FailedRecordPersistenceError):
            await transcode_encode_exec.run_encode(ctx, transcode_encode._invalid_output, transcode_encode._invalid_final)
        retire_spy.assert_not_awaited()

    # Core Durability Invariant holds across every single path:
    assert qid in _bot.queue
    assert out_file.exists()
    assert dl_file.exists()
    assert journal_utils.load_valid_checkpoint(qid, pass_index=0, source_name="source.mkv") is not None
    pause.assert_called_once_with()


# ----------------------------------------------------------------------
# 7. Duplicate queue_id recording -> safe in-place replacement without duplication
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_queue_id_recording_replaces_in_place_without_duplication(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    mirrored = []

    async def ok_save2db2(payload, db):
        mirrored.append((db, json.loads(payload)))
        return True

    monkeypatch.setattr(db_utils, "save2db2", ok_save2db2)
    monkeypatch.setattr(tc, "_MAX_FAILED_JOBS", 2)

    qid_a = (-100, 401)
    qid_b = (-100, 402)
    await retry.record_failure(qid_a, "first.mp4", "Download timed out", job_val=_make_job_entry("first.mp4"), err_type="DOWNLOAD")
    await retry.record_failure(qid_b, "second.mp4", "Download timed out", job_val=_make_job_entry("second.mp4"), err_type="DOWNLOAD")
    assert len(_bot.failed_jobs) == 2

    # Re-record qid_a at full capacity -> replaces in-place with updated reason, no duplication, qid_b preserved
    await retry.record_failure(qid_a, "first_updated.mp4", "Connection reset", job_val=_make_job_entry("first_updated.mp4"), err_type="DOWNLOAD")
    assert len(_bot.failed_jobs) == 2
    qids = [r["queue_id"] for r in _bot.failed_jobs]
    assert qids.count(qid_a) == 1 and qids.count(qid_b) == 1
    by_qid = {r["queue_id"]: r for r in _bot.failed_jobs}
    assert by_qid[qid_a]["name"] == "first_updated.mp4"
    assert by_qid[qid_a]["reason"] == "Connection reset"
    assert len(mirrored[-1][1]) == 2


# ----------------------------------------------------------------------
# 8. Restart after uncertain remote ack -> idempotent reconciliation without loss or duplicate delivery
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_after_uncertain_remote_ack_reconciles_idempotently_without_loss_or_duplicate_delivery(
    isolated_durability_state, monkeypatch
):
    qid = (-100, 501)
    entry = _make_job_entry("ep_uncertain.mp4", uri="https://cdn.example.test/ep_uncertain.mp4", backend="yt-dlp")
    _bot.queue[qid] = entry
    _bot.queue_meta[qid] = {"priority": 2, "preset": "hevc720_railway"}

    # Simulate an already-confirmed delivery receipt on this queue item (post-upload uncertain state)
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    receipts = DeliveryReceipts(qid, "recipe-hash-1", 0, None)
    await receipts.begin("telegram", -100)
    await receipts.finish(
        "telegram",
        -100,
        UploadResult("telegram", True, "SUCCESS", message_ids=[9001], part_count=1),
    )

    # Now simulate uncertain remote ack on failed_jobs: ack times out, THEN remote write lands!
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(retry, "_MONGO_ACK_TIMEOUT_SECONDS", 0.04)
    gate = asyncio.Event()
    remote_docs = {}

    async def delayed_remote_save(payload, db):
        await gate.wait()
        remote_docs[db] = payload
        return True

    monkeypatch.setattr(db_utils, "save2db2", delayed_remote_save)

    with pytest.raises(retry.FailedRecordPersistenceError, match="unconfirmed"):
        await retry.record_failure(qid, "ep_uncertain.mp4", "Turbo timeout", job_val=entry, err_type="UPLOAD")

    # Failed closed: queue entry & local snapshot preserved, acquisition paused
    assert qid in _bot.queue
    assert tc.entime.ind_pause is True
    assert isolated_durability_state.failed_path.exists()

    # Remote write actually committed AFTER our timeout (uncertain remote ack landed!)
    gate.set()
    await asyncio.gather(*list(db_utils._PENDING_MIRRORS))
    assert "failed_jobs" in remote_docs

    # --- Simulate process restart ---
    saved_queue = {qid: entry}
    saved_meta = {qid: dict(_bot.queue_meta[qid])}
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.failed_jobs.clear()
    db_utils._mirror_states.clear()
    db_utils._PENDING_MIRRORS.clear()
    tc.entime.ind_pause = False

    # Boot rehydrates queuedb (still has qid + confirmed delivery receipt) and filterdb['failed_jobs'] (has qid)
    _bot.queue.update(saved_queue)
    _bot.queue_meta.update(saved_meta)
    isolated_durability_state.failed_path.write_text(remote_docs["failed_jobs"] + "\n", encoding="utf-8")
    assert retry.load_failed_jobs_from_disk() == 1

    # 1. No duplicate delivery: confirmed Telegram receipt survives restart
    restarted_receipts = DeliveryReceipts(qid, "recipe-hash-1", 0, None)
    confirmed = restarted_receipts.confirmed("telegram", -100)
    assert confirmed is not None and confirmed["message_ids"] == [9001]

    # 2. No duplicate requeue: /failed retry sees qid is already in _bot.queue
    monkeypatch.setattr(media_tools, "save2db", AsyncMock(return_value=True))
    requeued, already, unretryable = await media_tools._requeue_failed_jobs(only_transient=True)
    assert (requeued, already, unretryable) == (0, 1, 0)
    assert len(_bot.queue) == 1

    # 3. Healthy re-record of the same qid replaces cleanly in-place without duplication and succeeds
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    await retry.record_failure(qid, "ep_uncertain.mp4", "Turbo timeout retry", job_val=entry, err_type="UPLOAD")
    assert len(_bot.failed_jobs) == 1
    assert _bot.failed_jobs[0]["queue_id"] == qid
    assert _bot.failed_jobs[0]["reason"] == "Turbo timeout retry"


# ----------------------------------------------------------------------
# 9. Selective recovery of 196 synthetic cooldown snapshots + 4 auth entries
#    -> exact dedup, auth excluded, exact queue cardinality & metadata preserved
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_selective_recovery_196_cooldown_plus_4_auth_preserves_dedup_cardinality_and_metadata(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(media_tools, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(tc, "persist_failed_jobs", Mock(return_value=True))

    # Pre-populate queue with 6 already-queued items:
    # - 3 sharing exact queue_ids (1, 2, 3) with cooldown snapshots
    # - 2 sharing file_unique_id ("UID_DUP_4", "UID_DUP_5") with different queue_ids (4, 5)
    # - 1 unrelated active/existing item at slot 0
    _bot.queue[(-100, 9000)] = _make_job_entry("active_slot0.mkv")
    _bot.queue_meta[(-100, 9000)] = {"priority": 1, "preset": "default"}
    for dup_idx in (1, 2, 3):
        dqid = (-100, dup_idx)
        _bot.queue[dqid] = _make_job_entry(
            f"cooldown_{dup_idx}.mp4", uri=f"https://cdn.example.test/v_{dup_idx}.mp4", backend="yt-dlp"
        )
        _bot.queue_meta[dqid] = {"priority": 2, "preset": "hevc720_railway", "file_unique_id": f"UID_{dup_idx}"}
    for uid_dup_idx in (4, 5):
        other_qid = (-100, 8000 + uid_dup_idx)
        _bot.queue[other_qid] = _make_job_entry(f"already_by_uid_{uid_dup_idx}.mp4")
        _bot.queue_meta[other_qid] = {"priority": 1, "file_unique_id": f"UID_{uid_dup_idx}"}

    # Build 196 synthetic cooldown snapshots (including stale legacy flags and exhausted retry dicts!)
    cooldown_records = []
    presets = ("hevc720_railway", "svtav1", "x265_1080p")
    for idx in range(1, 197):
        qid = (-100, idx)
        pri = idx % 3  # mixes LOW=0, NORMAL=1, HIGH=2
        preset = presets[idx % len(presets)]
        stale_flag = idx % 4 == 0  # every 4th record simulates stale legacy is_transient=False!
        cooldown_records.append(
            _make_failed_snapshot(
                qid,
                f"cooldown_{idx}.mp4",
                reason="Media host cooling down" if idx % 2 else "Rate-limited or quota exceeded by host — retry shortly.",
                err_type="DOWNLOAD",
                category="CODEC_CONFIG" if stale_flag else "TRANSIENT_NET",
                is_transient=not stale_flag,
                recovery_category="ffmpeg_stream_compat" if stale_flag else "cdn_rate_limit",
                uri=f"https://cdn.example.test/v_{idx}.mp4",
                backend="yt-dlp",
                queue_meta={
                    "priority": pri,
                    "preset": preset,
                    "file_unique_id": f"UID_{idx}",
                    "yt_height": 1080 if idx % 2 else 720,
                    "retry": {"attempts": 2, "eligible_at": 9999999999.0, "scope": "host:cdn.example.test"},
                },
            )
        )
        tc._job_attempts[qid] = 2

    # Build 4 auth/policy entries (including stale legacy is_transient=True to verify repair!)
    auth_specs = [
        ((-100, 901), "auth_cookie.mp4", "Cookie, login, or password required — only public non-paywalled videos are supported.", True),
        ((-100, 902), "auth_js.mp4", "Protected by a JavaScript/anti-bot challenge — unsupported.", True),
        ((-100, 903), "auth_geo.mp4", "Geo-blocked — this video is unavailable in this server region.", False),
        ((-100, 904), "auth_403.mp4", "HTTP 403 Forbidden by host policy", True),
    ]
    auth_records = [
        _make_failed_snapshot(
            aqid,
            aname,
            reason=areason,
            err_type="DOWNLOAD",
            category="TRANSIENT_NET",
            is_transient=stale_trans,
            recovery_category="transient_network" if stale_trans else "auth_or_policy",
            uri=f"https://restricted.example.test/{aname}",
            backend="yt-dlp",
            queue_meta={"priority": 2, "preset": "hevc720_railway"},
        )
        for aqid, aname, areason, stale_trans in auth_specs
    ]

    _bot.failed_jobs[:] = cooldown_records + auth_records
    assert len(_bot.failed_jobs) == 200

    requeued, already, unretryable = await media_tools._requeue_failed_jobs(only_transient=True)

    # 196 cooldown snapshots: 5 already queued (3 by qid + 2 by file_unique_id), 191 newly requeued
    assert requeued == 191
    assert already == 5
    assert unretryable == 0

    # Exact queue cardinality: 6 pre-existing + 191 newly requeued = 197
    assert len(_bot.queue) == 197
    # All 4 auth entries excluded from queue and retained in failed_jobs (+ the 5 already-queued skipped rows)
    auth_qids = {spec[0] for spec in auth_specs}
    assert not (auth_qids & set(_bot.queue.keys()))
    remaining_failed_qids = {r["queue_id"] for r in _bot.failed_jobs}
    assert auth_qids.issubset(remaining_failed_qids)
    assert remaining_failed_qids == auth_qids | {(-100, 1), (-100, 2), (-100, 3), (-100, 4), (-100, 5)}

    # Verify original source identities, queue_meta, priority, presets, and fresh retry semantics
    for idx in range(6, 197):
        qid = (-100, idx)
        assert qid in _bot.queue
        entry = _bot.queue[qid]
        assert entry[0] == f"cooldown_{idx}.mp4"
        assert entry[1] == (1001, None)
        assert entry[2][2] == ("yt-dlp", "None")
        assert entry[2][4] == (True, f"https://cdn.example.test/v_{idx}.mp4")

        meta = _bot.queue_meta[qid]
        assert meta["priority"] == idx % 3
        assert meta["preset"] == presets[idx % len(presets)]
        assert meta["file_unique_id"] == f"UID_{idx}"
        assert meta["yt_height"] == (1080 if idx % 2 else 720)
        # Stale exhausted retry record cleared so recovered jobs have full retry budget
        assert "retry" not in meta
        assert qid not in tc._job_attempts

    # Verify priority lane ordering after active slot 0 (HIGH=2 before NORMAL=1 before LOW=0)
    pending_keys = list(_bot.queue.keys())[1:]
    # Exclude pre-existing items whose slots were before/mixed; check newly requeued priority monotonicity
    requeued_priorities = [
        _bot.queue_meta[k]["priority"]
        for k in pending_keys
        if isinstance(k, tuple) and 6 <= k[1] <= 196
    ]
    assert requeued_priorities == sorted(requeued_priorities, reverse=True)

    # Verify recovered job can cleanly defer a retry with fresh attempt budget
    sample_qid = (-100, 10)
    monkeypatch.setattr(cb, "breaker", SimpleNamespace(cooldown=lambda _: 0, snapshot=list))
    monkeypatch.setattr(tc.time, "time", lambda: 5000.0)
    monkeypatch.setattr(tc.random, "uniform", lambda *_: 1.0)
    assert retry.defer_retry(sample_qid, "Download timed out", scope="host:cdn.example.test", now=5000.0) is True
    assert _bot.queue_meta[sample_qid]["retry"]["attempts"] == 1


# ----------------------------------------------------------------------
# 10. Coalesced mirror generations & unhydrated store fail-closed checks
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_coalesced_mirror_generations_wake_exact_waiters_and_preserve_ordering(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    gen1_started = asyncio.Event()
    gen1_release = asyncio.Event()
    gen2_release = asyncio.Event()
    written = []

    async def sequenced_save(payload, db):
        written.append(payload)
        if payload == "v1":
            gen1_started.set()
            await gen1_release.wait()
        elif payload == "v2":
            await gen2_release.wait()
        return True

    monkeypatch.setattr(db_utils, "save2db2", sequenced_save)

    g1 = db_utils.schedule_mongo_mirror("v1", "failed_jobs")
    assert g1 == 1
    await gen1_started.wait()
    g2 = db_utils.schedule_mongo_mirror("v2", "failed_jobs")
    assert g2 == 2

    waiter1 = asyncio.create_task(db_utils.await_mongo_mirror_ack("failed_jobs", g1, timeout=2.0))
    waiter2 = asyncio.create_task(db_utils.await_mongo_mirror_ack("failed_jobs", g2, timeout=2.0))
    await asyncio.sleep(0)

    # Completing gen 1 wakes waiter 1 immediately while waiter 2 continues waiting for gen 2
    gen1_release.set()
    assert await asyncio.wait_for(waiter1, timeout=1.0) is True
    assert not waiter2.done()

    gen2_release.set()
    assert await asyncio.wait_for(waiter2, timeout=1.0) is True
    assert written == ["v1", "v2"]


@pytest.mark.asyncio
async def test_unhydrated_failed_jobs_store_fails_closed_when_mongo_configured(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    local_db_utils.mark_store_unhydrated("failed_jobs")
    qid = (-100, 601)
    entry = _make_job_entry("unhydrated.mkv")
    _bot.queue[qid] = entry
    pause = Mock()
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)

    with pytest.raises(retry.FailedRecordPersistenceError, match="MongoDB mirror unavailable"):
        await retry.record_failure(qid, "unhydrated.mkv", "Download timed out", job_val=entry, err_type="DOWNLOAD")

    assert qid in _bot.queue
    pause.assert_called_once_with()


@pytest.mark.asyncio
async def test_thing_top_level_exception_preserves_output_and_checkpoint_on_persistence_failure(
    isolated_durability_state, monkeypatch
):
    qid = (-100, 602)
    tmp_path = isolated_durability_state.tmp_path
    dl_file = tmp_path / "dl_top.mkv"
    out_file = tmp_path / "out_top.mkv"
    dl_file.write_bytes(b"dl")
    out_file.write_bytes(b"out")
    entry = _make_job_entry("dl_top.mkv")
    _bot.queue[qid] = entry
    tc._job_attempts[qid] = tc.MAX_JOB_RETRIES
    journal_utils.record_checkpoint(
        qid, "ENCODED", pass_index=0, dl_path=str(dl_file), out_path=str(out_file), source_name="dl_top.mkv"
    )

    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=False))
    pause = Mock()
    monkeypatch.setattr(tc.entime, "pause_indefinitely", pause)
    monkeypatch.setattr(tc, "logger", AsyncMock())
    monkeypatch.setattr(tc, "retire_job", AsyncMock())
    monkeypatch.setattr(tc.asyncio, "sleep", AsyncMock())

    async def fake_acquire(ctx):
        ctx.queue_id = qid
        ctx.name = "dl_top.mkv"
        ctx.job_val = entry
        ctx.dl = str(dl_file)
        ctx.out = str(out_file)
        ctx.download_ready = True
        return True

    async def fake_encode(ctx):
        raise ValueError("synthetic terminal runtime error")

    monkeypatch.setattr(transcode_download, "acquire", fake_acquire)
    monkeypatch.setattr(transcode_download, "record_downloaded_timeline", AsyncMock())
    monkeypatch.setattr(transcode_encode, "encode_media", fake_encode)

    await tc.thing()

    tc.retire_job.assert_not_awaited()
    assert qid in _bot.queue
    assert out_file.exists()
    assert dl_file.exists()
    assert journal_utils.load_valid_checkpoint(qid, pass_index=0, source_name="dl_top.mkv") is not None
    pause.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["failed_jobs", "quarantine"])
async def test_newer_ack_cannot_retire_job_after_terminal_receipt_disappears(
    isolated_durability_state, monkeypatch, store
):
    """A coalesced newer write can succeed without retaining the failed receipt."""
    qid = (-100, 990)
    entry = _make_job_entry("receipt.mkv")
    _bot.queue[qid] = entry
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(tc.entime, "pause_indefinitely", Mock())
    retired = AsyncMock(return_value=True)
    monkeypatch.setattr(tc, "save2db_queue_and_batches", retired)

    if store == "quarantine":
        monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
        await retry.record_failure(qid, "receipt.mkv", "Invalid data found when processing input",
                                   job_val=entry, err_type="INPUT_INVALID")
        assert quarantine_utils.key(qid) in _bot.quarantine
        _bot.quarantine.clear()
    else:
        await retry.record_failure(qid, "receipt.mkv", "Download timed out",
                                   job_val=entry, err_type="DOWNLOAD")
        assert _bot.failed_jobs
        _bot.failed_jobs.clear()

    generation = db_utils.schedule_mongo_mirror("{}" if store == "quarantine" else "[]", store)
    assert await db_utils.await_mongo_mirror_ack(store, generation)
    assert db_utils.mongo_mirror_status(store) == "acknowledged"
    ctx = tc.TranscodeJob()
    ctx.queue_id = qid
    with pytest.raises(retry.FailedRecordPersistenceError, match="changed before queue retirement"):
        await tc.retire_job(ctx)
    assert qid in _bot.queue
    retired.assert_not_awaited()
    tc.entime.pause_indefinitely.assert_called_once_with()


@pytest.mark.asyncio
async def test_retirement_guard_keeps_config_locked_until_queue_commit(
    isolated_durability_state, monkeypatch
):
    from bot import config_lock

    qid = (-100, 991)
    entry = _make_job_entry("receipt.mkv")
    _bot.queue[qid] = entry
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    await retry.record_failure(qid, "receipt.mkv", "Download timed out", job_val=entry,
                               err_type="DOWNLOAD")
    entered = asyncio.Event()

    async def clear():
        async with config_lock:
            entered.set()
            _bot.failed_jobs.clear()

    async with retry.terminal_retirement_guard(qid):
        competing = asyncio.create_task(clear())
        await asyncio.sleep(0)
        assert not entered.is_set()
        assert _bot.failed_jobs
    await competing
    assert entered.is_set()


@pytest.mark.asyncio
async def test_pending_newer_mirror_blocks_retirement_without_cancelling_mirror(
    isolated_durability_state, monkeypatch
):
    qid = (-100, 992)
    entry = _make_job_entry("receipt.mkv")
    _bot.queue[qid] = entry
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    await retry.record_failure(qid, "receipt.mkv", "Download timed out",
                               job_val=entry, err_type="DOWNLOAD")
    release = asyncio.Event()

    async def delayed_write(*args):
        await release.wait()
        return True

    monkeypatch.setattr(db_utils, "save2db2", delayed_write)
    monkeypatch.setattr(tc.entime, "pause_indefinitely", Mock())
    generation = db_utils.schedule_mongo_mirror("newer", "failed_jobs")
    try:
        with pytest.raises(retry.FailedRecordPersistenceError, match="changed before queue retirement"):
            async with retry.terminal_retirement_guard(qid):
                pytest.fail("Unacknowledged latest snapshot permitted retirement")
        assert qid in _bot.queue
        assert _bot.failed_jobs
        state = db_utils._mirror_states[asyncio.get_running_loop()]["failed_jobs"]
        assert state.task is not None and not state.task.cancelled()
    finally:
        release.set()
        assert await db_utils.await_mongo_mirror_ack("failed_jobs", generation)


# An access restriction is retained, including legacy rows with stale labels.
@pytest.mark.parametrize("err_type", ["DOWNLOAD", "ERROR", "TRANSIENT_NET"])
@pytest.mark.parametrize("summary", [
    "Cookie, login, or password required — only public non-paywalled videos are supported.",
    "RuntimeError: Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
    "Geo-blocked — this video is unavailable from the server's region.",
    "Blocked by SSRF safety guard (private or invalid destination).",
    "Authentication required (HTTP 401) — valid credentials or a public link are required.",
    "Access forbidden (HTTP 403) — blocked by host anti-bot or datacenter IP policy.",
])
def test_canonical_source_access_legacy_row_is_permanent_and_not_codec_retryable(err_type, summary):
    item = _make_failed_snapshot((-100, 1701), "source.mkv", reason=summary, err_type=err_type,
                                 recovery_category="transient_network", is_transient=True)
    assert retry.is_source_access_blocked(item)
    assert retry.failure_playbook(item)["recovery_category"] == "auth_or_policy"
    assert retry._failed_record_is_transient(item, True) is False
    assert media_tools._failed_item_category(item) == ("AUTH_OR_POLICY", False)
    assert not retry.can_quick_codec_retry(item)
    serialized = retry._serialize_failed_job_record(item)
    assert serialized["category"] == "AUTH_OR_POLICY"
    assert item["category"] == "TRANSIENT_NET"  # No in-place mutation of the live snapshot.
    restored = retry._deserialize_failed_job_record(serialized)
    assert restored["is_transient"] is False
    assert restored["category"] == "AUTH_OR_POLICY"
    legacy_restored = retry._deserialize_failed_job_record(dict(serialized, category="TRANSIENT_NET"))
    assert legacy_restored["category"] == "AUTH_OR_POLICY"
    assert retry.is_source_access_blocked(restored)


@pytest.mark.asyncio
@pytest.mark.parametrize("err_type", ["DOWNLOAD", "ERROR", "TRANSIENT_NET"])
async def test_new_canonical_source_failure_stores_proven_category(
    isolated_durability_state, monkeypatch, err_type
):
    reason = "Cookie, login, or password required — only public non-paywalled videos are supported."
    qid = (-100, 1710)
    entry = _make_job_entry("source.mkv", uri="https://example.test/source", backend="yt-dlp")
    monkeypatch.setattr(db_utils, "database", None)
    from bot.utils import webhook_utils

    emit = Mock()
    monkeypatch.setattr(webhook_utils, "emit", emit)
    await retry.record_failure(qid, "source.mkv", reason, job_val=entry, err_type=err_type)
    assert len(_bot.failed_jobs) == 1
    item = _bot.failed_jobs[0]
    assert item["queue_id"] == qid and item["job_entry"] is not None
    assert item["category"] == "AUTH_OR_POLICY"
    assert item["recovery_category"] == "auth_or_policy" and item["is_transient"] is False
    assert retry._serialize_failed_job_record(item)["category"] == "AUTH_OR_POLICY"
    assert any(call.args and call.args[0] == "encode_failed"
               and call.kwargs.get("category") == "AUTH_OR_POLICY" for call in emit.call_args_list)


@pytest.mark.parametrize("err_type,backend,uri,reason,blocked", [
    ("DOWNLOAD", "yt-dlp", "https://example.test/file", "HTTP 403 Forbidden", True),
    ("DOWNLOAD", "yt-dlp", "https://example.test/file", "HTTP 401 Unauthorized", True),
    ("UPLOAD", "tg", None, "Telegram upload HTTP 403 Forbidden", False),
    ("DOWNLOAD", "tg", "https://t.me/example/1", "Telegram download HTTP 403 Forbidden", False),
    ("DOWNLOAD", "yt-dlp", "https://", "HTTP 403 Forbidden", False),
    ("DOWNLOAD", "yt-dlp", "https://example.test/file", "Download timed out https://example.test/403", False),
])
def test_generic_http_status_requires_nontelegram_download_source_proof(err_type, backend, uri, reason, blocked):
    item = _make_failed_snapshot((-100, 1702), "source.mkv", reason=reason, err_type=err_type,
                                 backend=backend, uri=uri)
    assert retry.is_source_access_blocked(item) is blocked
    stored = retry._serialize_failed_job_record(item)
    expected = "AUTH_OR_POLICY" if blocked else "TRANSIENT_NET"
    assert stored["category"] == expected
    assert retry._deserialize_failed_job_record(stored)["category"] == expected


@pytest.mark.asyncio
async def test_manual_and_batch_retry_retain_auth_snapshots_and_other_manual_retry_works(
    isolated_durability_state, monkeypatch
):
    from bot.utils.ui_utils import get_button_data_str

    auth = _make_failed_snapshot((-100, 1703), "blocked.mkv",
                                 reason="Cookie, login, or password required — only public non-paywalled videos are supported.",
                                 err_type="ERROR", recovery_category="transient_network",
                                 uri="https://example.test/blocked")
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(media_tools, "save2db", save)
    _bot.failed_jobs[:] = [auth]
    msg, buttons = media_tools._build_failed_view()
    assert "permanent: <code>1</code>" in msg and "Source access blocked; record kept" in msg
    assert "Retryable" not in msg
    assert "fail_all" not in [get_button_data_str(button) for row in buttons for button in row]
    assert (await media_tools._requeue_failed_jobs()) == (0, 0, 1)
    assert (await media_tools._requeue_failed_jobs(batch_ids={auth["queue_id"]})) == (0, 0, 1)
    assert (await media_tools._requeue_failed_jobs(only_transient=True)) == (0, 0, 0)
    assert _bot.failed_jobs == [auth] and not _bot.queue
    save.assert_not_awaited()

    other = _make_failed_snapshot((-100, 1704), "codec.mkv", reason="Unknown encoder",
                                  err_type="ENCODER_ERROR", category="CODEC_CONFIG",
                                  is_transient=False, recovery_category="ffmpeg_stream_compat")
    _bot.failed_jobs.append(other)
    assert (await media_tools._requeue_failed_jobs()) == (1, 0, 1)
    assert _bot.failed_jobs == [auth]
    assert set(_bot.queue) == {other["queue_id"]}
    save.assert_awaited_once()


@pytest.mark.asyncio
async def test_quarantine_replay_preserves_source_access_blocked_hold(isolated_durability_state, monkeypatch):
    import copy

    item = _make_failed_snapshot((-100, 1705), "blocked.mkv",
                                 reason="Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
                                 err_type="TRANSIENT_NET", recovery_category="transient_network",
                                 uri="https://example.test/blocked")
    token = quarantine_utils.key(item["queue_id"])
    row = {"held": True, "count": 2, "record": retry._serialize_failed_job_record(item)}
    _bot.quarantine[token] = row
    saved = copy.deepcopy(_bot.quarantine)
    write = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", write)
    msg = await quarantine_utils.command(["replay", "all"])
    assert "Skipped 1 source-access blocked job" in msg
    assert _bot.quarantine == saved and token in quarantine_utils.held_rows()
    assert not _bot.queue and not _bot.queue_meta
    write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("compensation_ack", [False, True])
async def test_retry_rollback_keeps_queue_until_failed_store_is_restored(
    isolated_durability_state, monkeypatch, compensation_ack
):
    """A committed delete with lost ack must not erase both durable copies."""
    from bot import batch_lock, config_lock, queue_lock
    from bot.utils.queue_utils import QueueSnapshot, RetrySettlementUnconfirmed

    qid = (-100, 880)
    item = _make_failed_snapshot(qid, "retry.mkv", reason="Download timed out")
    _bot.failed_jobs[:] = [item]
    prior = [retry._serialize_failed_job_record(item)]
    isolated_durability_state.failed_path.write_text(json.dumps(prior) + "\n", encoding="utf8")
    remote_failed = list(prior)
    remote_queue = {}
    writes = []

    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")

    async def ambiguous_remove(payload, store):
        assert store == "failed_jobs"
        records = json.loads(payload)
        writes.append(records)
        if not records:
            # Mongo applied the delete, but returned no usable acknowledgement.
            remote_failed.clear()
            return False
        if compensation_ack:
            remote_failed[:] = records
        return compensation_ack

    monkeypatch.setattr(db_utils, "save2db2", ambiguous_remove)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", Mock())

    async def save_queue():
        remote_queue.clear()
        remote_queue.update(_bot.queue)
        return True

    save = AsyncMock(side_effect=save_queue)
    async with queue_lock, batch_lock, config_lock:
        snap = QueueSnapshot()
        _bot.queue[qid] = item["job_entry"]
        _bot.queue_meta[qid] = {"file_unique_id": "uid-retry"}
        if compensation_ack:
            assert await snap.persist_retry(save, {id(item)}) is False
        else:
            with pytest.raises(RetrySettlementUnconfirmed, match="rollback unconfirmed"):
                await snap.persist_retry(save, {id(item)})

    assert writes == [[], prior]
    assert _bot.failed_jobs == [item]
    assert json.loads(isolated_durability_state.failed_path.read_text(encoding="utf8")) == prior
    if compensation_ack:
        assert not remote_queue and remote_failed == prior
        assert not _bot.queue and not tc.entime.ind_pause
        assert save.await_count == 2
    else:
        assert qid in remote_queue and not remote_failed
        assert qid in _bot.queue and qid in _bot.queue_meta
        assert tc.entime.ind_pause and save.await_count == 1


@pytest.mark.asyncio
async def test_retry_compensation_ack_is_not_a_newer_generation(
    isolated_durability_state, monkeypatch
):
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    first = db_utils.schedule_mongo_mirror("[1]", "failed_jobs")
    assert await db_utils.await_mongo_mirror_ack("failed_jobs", first)
    assert db_utils.mongo_mirror_generation_is_current_ack("failed_jobs", first)
    second = db_utils.schedule_mongo_mirror("[]", "failed_jobs")
    assert await db_utils.await_mongo_mirror_ack("failed_jobs", second)
    assert not db_utils.mongo_mirror_generation_is_current_ack("failed_jobs", first)
    assert db_utils.mongo_mirror_generation_is_current_ack("failed_jobs", second)


@pytest.mark.asyncio
async def test_retry_cancellation_during_compensation_keeps_durable_queue(
    isolated_durability_state, monkeypatch
):
    from bot import batch_lock, config_lock, queue_lock
    from bot.utils.queue_utils import QueueSnapshot

    qid = (-100, 881)
    item = _make_failed_snapshot(qid, "cancel.mkv", reason="Download timed out")
    _bot.failed_jobs[:] = [item]
    prior = [retry._serialize_failed_job_record(item)]
    isolated_durability_state.failed_path.write_text(json.dumps(prior), encoding="utf8")
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    compensation_started = asyncio.Event()
    release = asyncio.Event()

    async def fake_write(payload, _store):
        if not json.loads(payload):
            return False
        compensation_started.set()
        await release.wait()
        return True

    monkeypatch.setattr(db_utils, "save2db2", fake_write)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", Mock())
    save = AsyncMock(return_value=True)

    async def requeue():
        async with queue_lock, batch_lock, config_lock:
            snap = QueueSnapshot()
            _bot.queue[qid] = item["job_entry"]
            return await snap.persist_retry(save, {id(item)})

    task = asyncio.create_task(requeue())
    try:
        await asyncio.wait_for(compensation_started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert qid in _bot.queue
        assert _bot.failed_jobs == [item]
        assert tc.entime.ind_pause and save.await_count == 1
    finally:
        release.set()
        assert await db_utils.await_mongo_mirror_ack("failed_jobs", 2)


@pytest.mark.asyncio
async def test_quarantine_replay_retains_queue_on_unconfirmed_rollback(
    isolated_durability_state, monkeypatch
):
    qid = (-100, 882)
    item = _make_failed_snapshot(qid, "quarantine.mkv", reason="Download timed out")
    token = quarantine_utils.key(qid)
    row = {"record": retry._serialize_failed_job_record(item), "count": 1, "held": True}
    _bot.quarantine[token] = row
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", Mock())
    monkeypatch.setattr("bot.utils.batch_utils.retry_needs_batch_selection", lambda *_: False)
    monkeypatch.setattr("bot.utils.web_subs.retry_metadata", lambda m: dict(m or {}))

    async def unconfirmed(*_a, **_kw):
        error = RuntimeError("MongoDB acknowledgement unconfirmed")
        error.config_rollback_unconfirmed = True
        raise error

    monkeypatch.setattr(backup_utils, "change_config_locked", unconfirmed)
    result = await quarantine_utils.command(["replay", token])
    assert "rollback unconfirmed" in result
    assert _bot.quarantine[token] == row
    assert qid in _bot.queue and tc.entime.ind_pause
    save.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["merge", "replace"])
async def test_failed_restore_config_failure_restores_original_memory(
    isolated_durability_state, monkeypatch, mode
):
    item = _make_failed_snapshot((-100, 1901), "old.mkv", reason="Old failure")
    incoming = _make_failed_snapshot((-100, 1902), "new.mkv", reason="New failure")
    _bot.failed_jobs[:] = [item]
    old_queue = {(-100, 1903): _make_job_entry("old-queue.mkv")}
    _bot.queue.update(old_queue)
    old_bytes = json.dumps([retry._serialize_failed_job_record(item)])
    isolated_durability_state.failed_path.write_text(old_bytes, encoding="utf8")
    payload = {
        "version": 1,
        "queue": [{"queue_id": [-100, 1904], "queue_id_is_tuple": True,
                   "entry": _make_job_entry("new-queue.mkv")}],
        "failed_jobs": [retry._serialize_failed_job_record(incoming)],
    }
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(tc, "persist_failed_jobs", Mock(return_value=False))
    with pytest.raises(RuntimeError, match="Failed job persistence failed"):
        await backup_utils.restore_backup_payload(payload, mode=mode)
    assert _bot.failed_jobs == [item]
    assert _bot.queue == old_queue
    assert isolated_durability_state.failed_path.read_text(encoding="utf8") == old_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("compensation_ack", [True, False])
async def test_backup_restore_compensates_both_critical_mirrors(
    isolated_durability_state, monkeypatch, compensation_ack
):
    old = _make_failed_snapshot((-100, 1911), "old.mkv", reason="Old failure")
    new = _make_failed_snapshot((-100, 1912), "new.mkv", reason="New failure")
    prior = [retry._serialize_failed_job_record(old)]
    old_token = quarantine_utils.key(old["queue_id"])
    old_quarantine = {old_token: {"held": True, "count": 2, "record": prior[0]}}
    _bot.failed_jobs[:] = [old]
    _bot.quarantine = old_quarantine
    isolated_durability_state.failed_path.write_text(json.dumps(prior), encoding="utf8")
    isolated_durability_state.quarantine_path.write_text(json.dumps(old_quarantine), encoding="utf8")
    old_queue = {(-100, 1913): _make_job_entry("old-queue.mkv")}
    _bot.queue.update(old_queue)
    payload = {
        "version": 1,
        "queue": [{"queue_id": [-100, 1914], "queue_id_is_tuple": True,
                   "entry": _make_job_entry("new-queue.mkv")}],
        "failed_jobs": [retry._serialize_failed_job_record(new)],
        "quarantine": {},
    }
    remote = {"failed_jobs": prior, "quarantine": old_quarantine}
    calls = {"failed_jobs": [], "quarantine": []}
    queue_writes = []
    monkeypatch.setattr(db_utils, "database", "mongodb://synthetic.local/test")
    monkeypatch.setattr(db_utils, "is_mongo_store_active", lambda: True)

    async def write(data, store):
        records = json.loads(data)
        calls[store].append(records)
        if len(calls[store]) == 1:
            remote[store] = records
            # The failed write applied remotely but lost its confirmation.
            return store == "quarantine"
        if compensation_ack:
            remote[store] = records
        return compensation_ack

    async def save_queue():
        queue_writes.append(dict(_bot.queue))
        if len(queue_writes) == 2:
            assert len(calls["quarantine"]) == len(calls["failed_jobs"]) == 2
        return True

    monkeypatch.setattr(db_utils, "save2db2", write)
    monkeypatch.setattr(db_utils, "save2db", save_queue)
    pattern = "MongoDB acknowledgement unconfirmed" if compensation_ack else "rollback MongoDB acknowledgement unconfirmed"
    with pytest.raises(RuntimeError, match=pattern):
        await backup_utils.restore_backup_payload(payload, mode="replace")
    assert calls["failed_jobs"][-1] == prior
    assert calls["quarantine"] == [{}, old_quarantine]
    assert _bot.failed_jobs == [old]
    assert _bot.quarantine == old_quarantine
    assert _bot.queue == old_queue
    assert queue_writes[-1] == old_queue
    assert json.loads(isolated_durability_state.failed_path.read_text(encoding="utf8")) == prior
    assert json.loads(isolated_durability_state.quarantine_path.read_text(encoding="utf8")) == old_quarantine
    if compensation_ack:
        assert remote == {"failed_jobs": prior, "quarantine": old_quarantine}
        assert not tc.entime.ind_pause
    else:
        assert tc.entime.ind_pause
