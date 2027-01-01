"""Offline dashboard contracts and worker controls."""

import asyncio
import gzip
import hashlib
import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import batch_lock, queue_lock
from bot.config import _bot, conf
from bot.utils import backup_utils, db_utils, public_http
from bot.web import api, ops
from bot.web.server import create_app
from bot.workers.auto import job_control, transcode
from bot.workers.handlers import settings
from tests.dashboard_client import dashboard_post

AUTH = {"Authorization": "Bearer dashboard-test"}
URL = "https://93.184.216.34/movie.mkv"


@pytest.fixture
async def client():
    async with TestClient(TestServer(create_app("dashboard-test"))) as c:
        yield c


@pytest.mark.parametrize(
    "path",
    [
        "encode/pause",
        "backup/restore",
        "queue/probe_url",
        "webhooks/test",
        "queue/sort",
    ],
)
async def test_no_null_origin_bearer(client, path):
    response = await dashboard_post(client,
        "/api/" + path, headers={**AUTH, "Origin": "null"}, json={}
    )
    assert response.status == 403


async def test_live_control_and_stream(client, monkeypatch):
    from bot.workers.encoders.encode_progress import FFmpegProgressState

    state = FFmpegProgressState()
    for seconds, size in ((10, 1 << 20), (25, 5 << 20)):
        state.update("out_time_us", str(seconds * 1_000_000))
        state.update("total_size", str(size))
        state.update("progress", "continue")
    state.update("fps", "23.976")
    state.update("speed", "2x")
    state.update("bitrate", "255k")
    enc = SimpleNamespace(
        _progress_state=state,
        _total_duration=100,
        _input_bytes=40 << 20,
        _output_file="test.mkv",
        _compute_eta_seconds=lambda *_: 37,
        _get_active_elapsed_seconds=lambda: 13,
        _is_paused=False,
        pause=Mock(return_value=True),
        resume=Mock(return_value=True),
    )
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    for action in ("pause", "resume"):
        assert (
            await dashboard_post(client, "/api/encode/" + action, json={}, headers=AUTH)
        ).status == 200
        getattr(enc, action).assert_called_once()
    async with client.get("/api/stream?once=1", headers=AUTH) as response:
        lines = (await response.text()).splitlines()
        overview = json.loads(lines[1].removeprefix("data: "))
        assert "test.mkv" not in lines[1]
        assert "filename" not in overview["stages"]["encode"]
        active = overview["active_job"]
        assert "filename" not in active
    assert active["progress_pct"] == 25 and active["eta_seconds"] == 37
    assert active["input_mb"] == 40 and active["est_output_mb"] == 20
    assert active["fps"] == state.fps and active["bitrate"] == state.bitrate
    for body in ({}, {"confirm": 1}, {"confirm": True, "requeue": "false"}):
        assert (
            await dashboard_post(client, "/api/encode/cancel", headers=AUTH, json=body)
        ).status == 400
    assert (
        await dashboard_post(client, "/api/encode/pause", headers=AUTH, json={"id": "stale"})
    ).status == 409


async def test_overview_transfer_names_stay_private(client, monkeypatch):
    from bot.web import progress
    from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager

    monkeypatch.setattr(conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api, "get_all_active_encoders", list)
    pipeline = UploadPipelineManager()
    upload_ctx = UploadJobContext(
        queue_id=(1, 3), chat_id=1, target_chat_id=1, target_c_id=1,
        enc_id="private-upload", name="private-upload.mkv", fname="private-upload.mkv",
        out="private-upload.mkv",
    )
    pipeline._active_ctx = upload_ctx
    slot = progress.TransferSlot()
    pipeline._bind_dashboard_upload_slot(upload_ctx, slot)
    monkeypatch.setattr(api, "upload_pipeline", pipeline)
    job = SimpleNamespace(
        name="private-download.mkv", download=True, queue_id=(1, 2), sdt=None
    )
    monkeypatch.setattr(
        job_control, "active", SimpleNamespace(stage="download", job=job)
    )
    for done in (25, 50):
        progress.transfer("download", job.name, done, 100, speed=5)
        if done == 50:
            progress.transfer("upload", "private-upload.mkv", 10, 100, speed=2, slot=slot)
        response = await client.get("/api/overview", headers=AUTH)
        data = await response.json()
        assert "private-" not in json.dumps(data)
        assert data["active_job"]["progress_pct"] == done
        assert data["stages"]["download"]["eta"] == (100 - done) / 5
        assert data["stages"]["upload"]["progress"] == (10 if done == 50 else None)


@pytest.mark.parametrize("stage", ["encode", "download"])
@pytest.mark.parametrize(
    "requeue,saved", [(False, True), (True, True), (True, False), (False, False)]
)
async def test_cancel_job_keeps_consumer_alive(
    client, monkeypatch, stage, requeue, saved
):
    qid, other = (12, 1), (12, 2)
    _bot.queue.update({qid: ["episode 1"], other: ["episode 2"]})
    _bot.queue_meta[qid] = {"preset": "fast720"}
    source = SimpleNamespace(chat_id=12, id=1, delete=AsyncMock())
    progress = SimpleNamespace(chat_id=12, id=10, delete=AsyncMock())
    log_progress = SimpleNamespace(chat_id=34, id=10, delete=AsyncMock())
    ctx = transcode.TranscodeJob(
        queue_id=qid, download=object(), _id="queue-fixture",
        message=source, msg_p=progress, msg_t=progress, op=log_progress,
    )
    cancelled_updates = Mock()
    info_log, warning_log = Mock(), Mock()
    monkeypatch.setattr(transcode.LOGS, "info", info_log)
    monkeypatch.setattr(transcode.LOGS, "warning", warning_log)
    monkeypatch.setattr(transcode.tg_gate, "cancel_progress", cancelled_updates)

    async def execute(delete, **_kwargs):
        assert not queue_lock.owned_by_current_task() and not batch_lock.owned_by_current_task()
        await delete()

    monkeypatch.setattr(transcode.tg_gate, "execute", execute)
    monkeypatch.setattr(api.einfo, "queue_id", qid)
    monkeypatch.setattr(
        api, "get_all_active_encoders", lambda: [SimpleNamespace(enc_id=ctx._id)] if stage == "encode" else []
    )
    ready, stopped = asyncio.Event(), asyncio.Event()

    async def running(job):
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def persist():
        assert queue_lock.owned_by_current_task() and batch_lock.owned_by_current_task()
        return saved

    monkeypatch.setattr(transcode, "save2db_queue_and_batches", persist)
    consumer = asyncio.create_task(job_control.run(ctx, stage, running))
    await ready.wait()
    response = await dashboard_post(client,
        "/api/encode/cancel", headers=AUTH, json={"confirm": True, "requeue": requeue}
    )
    assert response.status == (200 if saved else 503)
    assert await consumer is False and stopped.is_set()
    assert list(_bot.queue) == (
        [qid, other] if not saved else [other, qid] if requeue else [other]
    )
    assert (qid in _bot.queue_meta) == (requeue or not saved)
    assert progress.delete.await_count == int(saved)
    assert log_progress.delete.await_count == int(saved)
    assert cancelled_updates.call_count == 2 * int(saved)
    source.delete.assert_not_awaited()
    fingerprint = hashlib.sha256(repr(qid).encode("utf-8")).hexdigest()[:16]
    disposition = "requeue" if requeue else "remove"
    committed = [c for c in info_log.call_args_list if c.args and str(c.args[0]).startswith("[job_control] Cancellation committed")]
    refused = [c for c in warning_log.call_args_list if c.args and str(c.args[0]).startswith("[job_control] Cancellation not committed")]
    assert len(committed) == int(saved) and len(refused) == int(not saved)
    observed = (committed if saved else refused)[0].args
    assert observed[1:] == (stage, disposition, fingerprint)
    assert str(qid) not in str(observed)
    assert "episode 1" not in str(observed)


async def test_cancel_progress_dedupes_and_ignores_source(monkeypatch):
    source = SimpleNamespace(chat_id=12, id=1, delete=AsyncMock())
    alias = SimpleNamespace(chat_id=12, id=1, delete=AsyncMock())
    progress = SimpleNamespace(chat_id=12, id=10, delete=AsyncMock())
    duplicate = SimpleNamespace(chat_id=12, id=10, delete=AsyncMock())
    cancel = Mock()
    monkeypatch.setattr(transcode.tg_gate, "cancel_progress", cancel)

    async def execute(delete, **_kwargs):
        await delete()

    monkeypatch.setattr(transcode.tg_gate, "execute", execute)
    await job_control._delete_cancelled_progress(
        SimpleNamespace(message=source, msg_p=progress, op=duplicate)
    )
    await job_control._delete_cancelled_progress(
        SimpleNamespace(message=source, msg_p=source, op=alias)
    )
    progress.delete.assert_awaited_once()
    for message in (source, alias, duplicate):
        message.delete.assert_not_awaited()
    cancel.assert_called_once_with(progress)


async def test_cancel_progress_deletion_failure_is_best_effort(monkeypatch):
    progress = SimpleNamespace(chat_id=12, id=10, delete=AsyncMock(side_effect=OSError))
    log = SimpleNamespace(chat_id=34, id=10, delete=AsyncMock())
    monkeypatch.setattr(transcode.tg_gate, "cancel_progress", Mock())

    async def execute(delete, **_kwargs):
        await delete()

    monkeypatch.setattr(transcode.tg_gate, "execute", execute)
    await job_control._delete_cancelled_progress(SimpleNamespace(msg_p=progress, op=log))
    progress.delete.assert_awaited_once()
    log.delete.assert_awaited_once()


def form(raw, *, compressed=False, **fields):
    body = aiohttp.FormData()
    content = json.dumps(raw).encode()
    body.add_field(
        "file",
        gzip.compress(content) if compressed else content,
        filename="bot.json.gz" if compressed else "bot.json",
    )
    for k, v in fields.items():
        body.add_field(k, v)
    return body


def backup():
    return {
        "version": 1,
        "queue": [
            {
                "queue_id": [1, 1],
                "queue_id_is_tuple": True,
                "entry": [
                    "A.mkv",
                    [1, None],
                    ["", "", ["tg", "None"], None, [True, None]],
                ],
            }
        ],
        "settings": {"quiet_mode": True, "bad-setting": 1},
    }


@pytest.mark.parametrize("compressed", [False, True])
async def test_restore_preview_confirm(client, monkeypatch, compressed):
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db", save)
    _bot.queue[(1, 2)] = ["B.mkv"]
    before = _bot.queue_version
    path = "/api/backup/restore"
    response = await dashboard_post(client,
        path, headers=AUTH, data=form(backup(), mode="replace", compressed=compressed)
    )
    data = await response.json()
    assert data["preview"]["queue"] == {
        "added": 1,
        "skipped": 0,
        "removed": 1,
        "replaced": 0,
    }
    assert data["preview"]["settings"]["skipped"] == 1
    assert list(_bot.queue) == [(1, 2)] and _bot.queue_version == before
    save.assert_not_called()
    assert (
        await dashboard_post(client, path, headers=AUTH, data=form(backup(), dry_run="false"))
    ).status == 400
    response = await dashboard_post(client,
        path,
        headers=AUTH,
        data=form(
            backup(),
            mode="replace",
            compressed=compressed,
            dry_run="false",
            confirm="true",
        ),
    )
    assert (await response.json())["summary"]["queue_added"] == 1
    assert list(_bot.queue) == [(1, 1)]
    save.assert_awaited_once()


async def test_backup_limits_and_validation(client):
    for raw in ({"_validated": True}, {"version": 1, "queue": "bad"}):
        assert (
            await dashboard_post(client, "/api/backup/restore", headers=AUTH, data=form(raw))
        ).status == 400
    with pytest.raises(ops.APIError) as exc:
        ops._decode_backup(gzip.compress(b" " * (8 * 1024**2 + 1)), "bad.json.gz")
    assert exc.value.status == 413


@pytest.mark.parametrize("error", [False, OSError(), asyncio.CancelledError()])
async def test_late_backup_failure_rolls_back_config_and_queue(
    error, monkeypatch, tmp_path
):
    prev = _bot.quiet_mode
    _bot.queue[(1, 2)] = ["Old"]
    calls = []

    async def save():
        assert queue_lock.owned_by_current_task() and batch_lock.owned_by_current_task()
        calls.append(list(_bot.queue))
        return True

    monkeypatch.setattr(db_utils, "save2db", save)
    monkeypatch.setattr(
        settings,
        "save_settings_store",
        Mock(return_value=False, side_effect=error or None),
    )
    path = tmp_path / "p.json"
    payload = dict(backup(), presets={"custom": "ffmpeg -i {} -c copy {}"})
    with pytest.raises((RuntimeError, OSError, asyncio.CancelledError)):
        await backup_utils.restore_backup_payload(
            payload, mode="replace", presets_path=path
        )
    assert calls == [[(1, 1)], [(1, 2)]]
    assert (
        not path.exists() and _bot.quiet_mode == prev and list(_bot.queue) == [(1, 2)]
    )


async def test_probe_and_ladder(client, monkeypatch):
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    proc = SimpleNamespace(
        stdout=asyncio.StreamReader(), returncode=0, wait=AsyncMock()
    )
    proc.stdout.feed_data(
        json.dumps(
            {
                "streams": [
                    {
                        "index": 0,
                        "codec_type": "video",
                        "codec_name": "hevc",
                        "width": 1280,
                        "height": 720,
                    }
                ]
            }
        ).encode()
    )
    proc.stdout.feed_eof()

    async def chunks(size):
        yield b"media"

    @asynccontextmanager
    async def request(*args, **kwargs):
        yield SimpleNamespace(
            status=200, headers={}, content=SimpleNamespace(iter_chunked=chunks)
        )

    monkeypatch.setattr(public_http, "request", request)
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    path = "/api/queue/probe_url"
    assert (
        await dashboard_post(client, path, headers=AUTH, json={"url": "http://127.0.0.1"})
    ).status == 400
    response = await dashboard_post(client, path, headers=AUTH, json={"url": URL})
    inspection = (await response.json())["inspection"]
    assert (
        inspection["video"]["resolution"] == "1280x720"
        and inspection["recommendation"]["preset"]
    )
    assert not _bot.queue and URL not in spawn.call_args.args
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    response = await dashboard_post(client,
        "/api/queue/enqueue",
        headers=AUTH,
        json={
            "url": URL,
            "ladder": "720p,480p",
            "target_size": "150MB",
            "rename": "Test.mkv",
        },
    )
    assert response.status == 200
    meta = next(iter(_bot.queue_meta.values()))
    assert meta["ladder"] == [720, 480] and meta["target_size_bytes"] == 150 * 1024**2


@pytest.mark.parametrize("error", [False, OSError(), asyncio.CancelledError()])
async def test_failed_activation_preserves_active_template(
    tmp_path, monkeypatch, error
):
    from bot import config_lock
    from bot.utils import preset_utils

    target = tmp_path / "ffmpeg.txt"
    target.write_bytes(b"old\n")

    async def save(*args):
        assert config_lock.owned_by_current_task()
        if error is False:
            return False
        raise error

    monkeypatch.setattr(preset_utils, "ffmpeg_file", str(target))
    monkeypatch.setattr(db_utils, "save2db2", save)
    with pytest.raises((RuntimeError, OSError, asyncio.CancelledError)):
        await preset_utils.activate_preset(
            "fast720", path=str(tmp_path / "custom.json")
        )
    assert target.read_bytes() == b"old\n"


@pytest.mark.parametrize("error", [False, OSError(), asyncio.CancelledError()])
async def test_failed_retirement_keeps_retry_state(monkeypatch, error):
    key = (42, 123)
    _bot.queue[key] = ["Test"]
    _bot.queue_meta[key] = {"retry": {"attempt": 1}}
    monkeypatch.setattr(transcode, "_job_attempts", {key: 1})
    ctx = transcode.TranscodeJob(queue_id=key)

    async def save():
        assert queue_lock.owned_by_current_task() and batch_lock.owned_by_current_task()
        if error is False:
            return False
        raise error

    monkeypatch.setattr(transcode, "save2db_queue_and_batches", save)
    with pytest.raises((RuntimeError, OSError, asyncio.CancelledError)):
        await transcode.retire_job(ctx)
    assert key in _bot.queue and _bot.queue_meta[key]["retry"]["attempt"] == 1
    assert transcode._job_attempts[key] == 1
    assert ctx.keep_journal_ckpt and ctx.keep_job_map


async def test_cancel_after_sqlite_commit_restores_all_stores(monkeypatch, tmp_path):
    import threading

    from bot.utils import local_db_utils
    from bot.utils.sqlite_state import State

    state = State(
        tmp_path / "state.sqlite3",
        {k: tmp_path / k for k in ("queue", "queue_meta", "batches")},
    )
    old = {
        "queue": {1: ["old"], 2: ["second"]},
        "queue_meta": {1: {"priority": 2}},
        "batches": {2: [1, {}]},
    }
    state.write(**old)
    monkeypatch.setattr(local_db_utils, "_state", state)
    monkeypatch.setattr(db_utils, "database", None)
    ready = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write = db_utils.save_queue_and_batches_lcl

    def blocked(*args):
        result = write(*args)
        loop.call_soon_threadsafe(ready.set)
        release.wait(5)
        return result

    async def mutate():
        async with queue_lock, batch_lock:
            _bot.queue.update({2: ["moved"], 3: ["new"]})
            await db_utils.save2db_queue_and_batches()

    monkeypatch.setattr(db_utils, "save_queue_and_batches_lcl", blocked)
    task = asyncio.create_task(mutate())
    try:
        await asyncio.wait_for(ready.wait(), 3)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for store, expected in old.items():
            assert list(state.read(store).items()) == list(expected.items())
    finally:
        release.set()
        state.close()


async def test_cancel_dashboard_config_waits_for_file_rollback(monkeypatch, tmp_path):
    import threading

    from bot import config_lock
    from bot.utils import preset_utils

    target = tmp_path / "presets.json"
    target.write_text("{}")
    monkeypatch.setattr(preset_utils, "PRESETS_FILE", str(target))
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def commit():
        loop.call_soon_threadsafe(started.set)
        release.wait(5)
        target.write_text('{"presets":{}}')

    task = asyncio.create_task(backup_utils.change_config("presets", commit))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert config_lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert target.read_text() == "{}" and not config_lock.locked()


@pytest.mark.parametrize("size,status", [(65536, 200), (7 << 20, 200), (8 << 20, 413)])
async def test_multipart_has_a_route_specific_limit(client, size, status):
    body = aiohttp.FormData()
    raw = b'{"version":1,"queue":[]}' + b" " * size
    body.add_field("file", io.BytesIO(raw), filename="backup.json")
    response = await dashboard_post(client, "/api/backup/restore", headers=AUTH, data=body)
    assert response.status == status
    if status == 200:
        assert (await response.json())["dry_run"] is True


async def test_backup_capacity_counts_utf8_and_multipart(monkeypatch):
    import json

    payload = {"version": 1, "settings": {"title": "猫" * 5000}}
    expanded = len((json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode())
    monkeypatch.setattr(ops.db_utils, "export_portable_backup", AsyncMock(return_value=payload))
    monkeypatch.setattr(ops, "_MAX_BACKUP", expanded - 1)
    with pytest.raises(ops.APIError, match=str(expanded)) as error:
        await ops.build_gzip_backup_with_warnings()
    assert error.value.status == 413

    monkeypatch.setattr(ops, "_MAX_BACKUP", expanded)
    monkeypatch.setattr(ops, "_RESTORE_MULTIPART_RESERVE", expanded, raising=False)
    with pytest.raises(ops.APIError, match="multipart"):
        await ops.build_gzip_backup_with_warnings()


def test_recovery_snapshot_counts_full_store_and_filters_before_limit():
    from bot.workers.auto.transcode_retry import failure_playbook

    old_auth = {"name": "old", "err_type": "DOWNLOAD",
                "reason": "Cookie, login, or password required",
                "recovery_category": ["malformed"]}
    assert failure_playbook(old_auth)["recovery_category"] == "auth_or_policy"
    jobs = [old_auth] + [
        {"name": f"job-{i}", "err_type": "DOWNLOAD", "reason": "HTTP 503"}
        for i in range(15)
    ] + [{"name": "cancelled", "err_type": "CANCELLED"}] * 13 + [None]
    rows, counts = ops._failure_store_snapshot(jobs)
    assert len(rows) == 12
    assert [row["name"] for row in rows] == [f"job-{i}" for i in range(14, 2, -1)]
    assert counts == {
        "total": 30, "actionable": 16, "excluded": 14,
        "by_recovery_category": {"transient_network": 15, "auth_or_policy": 1},
    }
    assert len(jobs) == 30
    assert "reason" not in json.dumps(rows)
    assert "Cookie" not in json.dumps(counts)


async def test_ops_failure_store_visible_on_api(client, monkeypatch):
    monkeypatch.setattr(_bot, "failed_jobs", [
        {"name": "job", "err_type": "DOWNLOAD", "reason": "HTTP 403"},
    ])
    response = await client.get("/api/ops", headers=AUTH)
    assert response.status == 200
    body = await response.json()
    assert body["failure_store"]["total"] == 1
    assert body["failure_store"]["by_recovery_category"] == {"auth_or_policy": 1}


async def test_quarantine_projection_and_replay_agree_on_source_access(monkeypatch):
    held = {
        "blocked": {
            "count": 1, "record": {
                "name": "blocked", "err_type": "DOWNLOAD",
                "reason": "Cookie, login, or password required",
                "recovery_category": "transient_network",
            },
        },
        "telegram": {
            "count": 1, "record": {
                "name": "telegram", "err_type": "DOWNLOAD",
                "reason": "HTTP 403",
                "job_entry": [None, None, [0, 0, ["tg"], 0, [False, None]]],
            },
        },
        "transient": {
            "count": 1, "record": {
                "name": "transient", "err_type": "DOWNLOAD", "reason": "HTTP 503",
            },
        },
    }
    monkeypatch.setattr(ops.quarantine_utils, "held_rows", lambda: held)
    command = AsyncMock()
    monkeypatch.setattr(ops.quarantine_utils, "command", command)
    snapshot = ops.quarantine_snapshot()
    by_id = {row["id"]: row for row in snapshot["items"]}
    assert by_id["blocked"]["source_access_blocked"] is True
    assert by_id["blocked"]["recovery_category"] == "auth_or_policy"
    # A generic Telegram 403 is not evidence of website authorization.
    assert by_id["telegram"]["source_access_blocked"] is False
    assert by_id["transient"]["source_access_blocked"] is False
    with pytest.raises(ops.APIError, match="record retained") as error:
        await ops.quarantine_action("replay", {
            "id": "blocked", "revision": snapshot["revision"],
        })
    assert error.value.status == 409
    command.assert_not_awaited()
    assert len(held) == 3
