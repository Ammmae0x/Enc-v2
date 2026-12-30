import asyncio
import fnmatch
import pickle
import re
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from pymongo.errors import AutoReconnect

from bot import web as dashboard
from bot.config import _bot, conf
from bot.startup import after, before
from bot.utils import db_utils, download_utils, local_db_utils, mongo_blob, web_subs, webhook_utils
from bot.web import api, intake_uploads
from bot.workers.auto import transcode, transcode_download
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.handlers import settings


QID = (42, 1)
ENTRY = ["episode.mkv", (42, None), ("", "", ("tg", "None"), None, (False, None))]


@pytest.fixture
def pending_job(monkeypatch):
    monkeypatch.setattr(_bot, "queue", {QID: ENTRY.copy()})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "batch_queue", {})
    monkeypatch.setattr(_bot, "paused", [0])
    monkeypatch.setattr(_bot, "shutting_down", False)
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(transcode, "_job_attempts", {QID: 1})


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_retirement_settles_before_shutdown_flush(monkeypatch, pending_job, ambiguous):
    entered, release = threading.Event(), threading.Event()
    primary = {"queue": pickle.dumps(_bot.queue)}
    writes = []

    def update_one(query, update, *, upsert):
        fields = update["$set"]
        writes.append(fields)
        if len(writes) == 1:
            entered.set()
            assert release.wait(3)
            if ambiguous:
                raise AutoReconnect("simulated disconnected primary")
        primary.update(fields)
        return SimpleNamespace(acknowledged=True)

    monkeypatch.setattr(conf, "DATABASE_URL", "mongodb://mock")
    monkeypatch.setattr(db_utils, "database", True)
    collection = SimpleNamespace(
        update_one=update_one, find_one=lambda *_: primary.copy(),
        delete_many=Mock(),
    )
    monkeypatch.setattr(db_utils, "queuedb", collection)
    for attr in ("_unsettled", "_db_write_locks", "_db_write_seq", "_db_written_seq", "_pending_write_data"):
        monkeypatch.setattr(db_utils, attr, {})
    finalize = Mock()
    monkeypatch.setattr(transcode, "_finish_skip", finalize)
    ctx = transcode.TranscodeJob(queue_id=QID)
    retire = asyncio.create_task(transcode.retire_job(ctx))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        if not ambiguous:
            retire.cancel()
            await asyncio.sleep(0)
    finally:
        release.set()
    expected = db_utils.QueueWriteUnknown if ambiguous else db_utils.SettledCancellation
    with pytest.raises(expected) as error:
        await retire
    assert error.value.outcome == ("unknown" if ambiguous else "committed")
    assert QID not in _bot.queue
    assert QID not in transcode._job_attempts
    assert ctx.retirement_pending is ambiguous
    assert finalize.call_count == (0 if ambiguous else 1)

    monkeypatch.setattr(after, "_terminating", False)
    monkeypatch.setattr(after, "_find_queue_worker_tasks", list)
    monkeypatch.setattr(after, "pyro", SimpleNamespace(stop=AsyncMock()))
    monkeypatch.setattr(after, "tele", SimpleNamespace(disconnect=AsyncMock()))
    monkeypatch.setattr(after, "kill_all_active_encoders", AsyncMock())
    monkeypatch.setattr(after, "cancel_background_tasks", AsyncMock())
    monkeypatch.setattr(after, "scheduler", Mock())
    monkeypatch.setattr(after, "window_scheduler", Mock())
    monkeypatch.setattr(webhook_utils, "stop", AsyncMock())
    monkeypatch.setattr(dashboard, "stop_dashboard", AsyncMock())
    monkeypatch.setattr(upload_pipeline, "begin_shutdown", Mock())
    monkeypatch.setattr(upload_pipeline, "shutdown", AsyncMock())
    monkeypatch.setattr(settings, "save_settings_store", Mock(return_value=True))
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(local_db_utils, "close_local_db", Mock())

    await after.on_termination(exit_process=False, send_goodbye=False)
    assert QID not in _bot.queue
    assert all(QID not in mongo_blob.decode_mongo_field(collection, "queue", write["queue"]) for write in writes)
    if ambiguous:
        assert len(writes) == 1
        assert QID in mongo_blob.decode_mongo_field(collection, "queue", primary["queue"])
        finalize.assert_not_called()
        # If the original write subsequently becomes visible, finalize once.
        primary.update(writes[0])
        await db_utils.reconcile_queue_writes()
        await db_utils.reconcile_queue_writes()
    else:
        assert len(writes) == 2
    assert not db_utils.queue_write_pending()
    assert QID not in mongo_blob.decode_mongo_field(collection, "queue", primary["queue"])
    finalize.assert_called_once_with(QID, None)


async def test_atomic_queue_hydration_blocks_selection_until_complete(monkeypatch, pending_job):
    monkeypatch.setattr(db_utils, "database", True)
    monkeypatch.setattr(before, "time", SimpleNamespace(sleep=Mock()))
    primary = {"queue": pickle.dumps({QID: ENTRY}), "queue_meta": b"invalid"}
    collection = SimpleNamespace(find_one=Mock(return_value=primary))
    stores = {"queue": 1, "queue_meta": 1, "batches": 1}
    try:
        assert not before.hydrate_mongo_queue(collection)
        collection.find_one.assert_called_once_with({"_id": before.bot_id}, stores)
        assert set(db_utils.unhydrated_queue_stores()) == set(stores)
        assert QID in _bot.queue
        for claim in (False, True):
            assert transcode.get_next_processable_job(_bot.queue, claim=claim) == (None, None)
        assert await db_utils.save2db_queue_and_batches() is False

        primary["queue_meta"] = pickle.dumps({QID: {"priority": 1}})
        collection.find_one.side_effect = [AutoReconnect(), primary]
        assert before.hydrate_mongo_queue(collection)
        before.time.sleep.assert_called_once_with(0.25)
        assert not db_utils.unhydrated_queue_stores()
        assert _bot.queue_meta == {QID: {"priority": 1}}
        for claim in (False, True):
            assert transcode.get_next_processable_job(_bot.queue, claim=claim)[0] == QID
    finally:
        for store in stores:
            local_db_utils.mark_store_hydrated(store)


@pytest.mark.parametrize("failure_stage", ["before_dashboard", "after_dashboard"])
async def test_startup_propagates_mandatory_failure(monkeypatch, failure_stage):
    failure = RuntimeError("mandatory initialization failed")
    monkeypatch.setattr(_bot, "started", True)
    monkeypatch.setattr(after, "_queue_worker_task", None)
    monkeypatch.setattr(after, "scheduler", Mock())
    monkeypatch.setattr(after, "init_encode_window_on_startup", Mock())
    monkeypatch.setattr(after, "init_daily_digest_on_startup", Mock())
    monkeypatch.setattr(after, "prune_duplicate_queue_on_boot", AsyncMock())
    monkeypatch.setattr(after, "onstart", AsyncMock())
    monkeypatch.setattr(after, "onrestart", AsyncMock())
    monkeypatch.setattr(after, "register_bot_commands", AsyncMock())
    monkeypatch.setattr(after, "track_background_task", lambda coro, name: coro.close())
    monkeypatch.setattr(after.asyncio.get_running_loop(), "add_signal_handler", Mock())
    monkeypatch.setattr(webhook_utils, "load", AsyncMock())
    monkeypatch.setattr(dashboard, "start_dashboard", AsyncMock())
    monkeypatch.setattr(download_utils, "startup_downloads", AsyncMock(
        side_effect=failure if failure_stage == "before_dashboard" else None,
    ))
    monkeypatch.setattr(after, "entime", SimpleNamespace(start=AsyncMock(side_effect=failure)))
    with pytest.raises(RuntimeError, match="mandatory initialization failed"):
        await after.on_startup()
    assert not _bot.started
    assert after._queue_worker_task is None
    assert dashboard.start_dashboard.await_count == (failure_stage == "after_dashboard")


def test_entrypoint_cleans_up_and_reraises_startup_failure(monkeypatch):
    from bot import __main__ as entrypoint

    startup = AsyncMock(side_effect=RuntimeError("mandatory startup failed"))
    cleanup = AsyncMock()
    client = SimpleNamespace(is_connected=True, loop=None)
    monkeypatch.setattr(entrypoint, "pyro", client)
    monkeypatch.setattr(entrypoint, "connect", AsyncMock())
    monkeypatch.setattr(entrypoint, "register_handlers", Mock())
    monkeypatch.setattr(entrypoint, "on_startup", startup)
    monkeypatch.setattr(after, "_terminating", False)
    monkeypatch.setattr(after, "on_termination", cleanup)
    monkeypatch.setattr(settings, "init_settings_on_startup", Mock())
    with pytest.raises(RuntimeError, match="mandatory startup failed"):
        entrypoint.main()
    cleanup.assert_awaited_once_with(exit_process=False)
    assert client.loop.is_closed()


@pytest.mark.parametrize("result", ["rollback", "committed_cancel", "unknown", "success"])
async def test_subtitle_replacement_respects_save_outcome(monkeypatch, tmp_path, pending_job, result):
    monkeypatch.chdir(tmp_path)
    old_path = f"{web_subs.ROOT}/{'a' * 32}.srt"
    web_subs.store(old_path, b"old")
    old = {"web_subtitle": old_path, "subtitle_mode": "softsub"}
    _bot.queue_meta[QID] = old
    paths = []
    on_reconcile = []
    monkeypatch.setattr(db_utils, "after_queue_write_reconciles", on_reconcile.append)

    async def save():
        paths.append(Path(_bot.queue_meta[QID]["web_subtitle"]))
        assert paths[0].is_file()
        if result == "committed_cancel":
            raise db_utils.SettledCancellation("committed")
        if result == "unknown":
            raise db_utils.QueueWriteUnknown()
        return result == "success"

    monkeypatch.setattr(api, "save2db", save)
    attach = intake_uploads.attach_subtitle(
        {"job_id": api.identity(QID)}, ".srt", b"1\n00:00:01,000 --> 00:00:02,000\nhello\n",
    )
    exceptions = {"rollback": web.HTTPServiceUnavailable, "committed_cancel": db_utils.SettledCancellation,
                  "unknown": db_utils.QueueWriteUnknown}
    if result in exceptions:
        with pytest.raises(exceptions[result]):
            await attach
    else:
        assert (await attach)["ok"]
    assert paths[0].exists() is (result != "rollback")
    assert Path(old_path).exists() is (result in ("rollback", "unknown"))
    assert (_bot.queue_meta[QID] == old) is (result == "rollback")
    if result == "unknown":
        assert len(on_reconcile) == 1
        await on_reconcile[0]()
        assert paths[0].exists()
        assert not Path(old_path).exists()


@pytest.mark.parametrize("policy", ["fifo", "smart_hybrid"])
@pytest.mark.parametrize("shutdown", [False, True])
async def test_locked_claim_rechecks_pause_or_shutdown(monkeypatch, pending_job, policy, shutdown):
    _bot.paused.clear()
    monkeypatch.setattr(_bot, "queue_scheduler", policy)
    select = Mock()
    monkeypatch.setattr(transcode, "get_next_processable_job", select)

    async def sleep(delay):
        if shutdown:
            _bot.shutting_down = True
        else:
            _bot.paused.append(0)

    monkeypatch.setattr(transcode, "asyncio", SimpleNamespace(
        sleep=sleep, get_running_loop=asyncio.get_running_loop,
    ))
    await transcode_download.acquire(SimpleNamespace())
    select.assert_not_called()


async def test_continuous_growth_cannot_starve_first_claim(monkeypatch, pending_job):
    _bot.paused.clear()
    elapsed = 0

    async def grow(delay):
        nonlocal elapsed
        elapsed += delay
        _bot.queue[(42, len(_bot.queue) + 1)] = ENTRY

    def select_job(*args):
        assert elapsed <= 12
        return None, None

    select = Mock(side_effect=select_job)
    monkeypatch.setattr(transcode, "get_next_processable_job", select)
    monkeypatch.setattr(transcode, "asyncio", SimpleNamespace(
        sleep=grow, get_running_loop=lambda: SimpleNamespace(time=lambda: elapsed),
    ))
    await transcode_download.acquire(SimpleNamespace())
    select.assert_called_once()


def test_docker_runtime_inputs_match_railway_watch_patterns():
    root = Path(__file__).resolve().parents[1]
    patterns = tomllib.loads((root / "railway.toml").read_text())["build"]["watchPatterns"]
    dockerfile = (root / "Dockerfile").read_text()
    inputs = {"Dockerfile", ".dockerignore", "bot/__main__.py", "version.txt"}
    inputs.update(re.findall(r"^COPY ([\w-][\w.-]*) \.$", dockerfile, re.M))
    inputs.update(re.findall(r"/bot/(scripts/[\w.-]+)", dockerfile))
    inputs.update(re.findall(r'^CMD \["bash", "([^"]+)"\]', dockerfile, re.M))
    unwatched = {path for path in inputs if not any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)}
    assert not unwatched
