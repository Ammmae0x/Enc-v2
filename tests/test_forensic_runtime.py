"""Runtime regressions using isolated stores, local HTTP and actual child processes."""

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot, conf
from bot.utils import backup_utils as backup
from bot.utils import db_utils as db
from bot.utils import journal_utils as journal
from bot.utils import (
    local_db_utils,
    os_utils,
    queue_utils,
    rss_utils,
    sub_utils,
    web_subs,
)
from bot.utils.sqlite_state import State
from bot.web import intake, ops, server
from tests.dashboard_client import dashboard_post


@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_coalesced_write_failure_and_cancellation(
    tmp_path, monkeypatch, paired, cancel
):
    for key in ("_db_write_seq", "_db_written_seq", "_pending_write_data"):
        monkeypatch.setattr(db, key, {})
    monkeypatch.setattr(db, "database", None)
    paths = {key: tmp_path / key for key in ("queue", "queue_meta", "batches")}
    store = await asyncio.to_thread(State, tmp_path / "wal", paths)
    monkeypatch.setattr(local_db_utils, "_state", store)
    save = db.save2db_queue_and_batches if paired else db.save2db
    original = db._save_local
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fail(*args):
        entered.set()
        await release.wait()
        if cancel:
            await asyncio.Future()
        return False

    monkeypatch.setattr(db, "_save_local", fail)
    qid = (1, 1)
    _bot.queue[qid] = ["old", (1, None)]
    lock = db._get_db_write_lock("queue")
    try:
        async with lock:
            first = asyncio.create_task(save())
            await asyncio.sleep(0)
            _bot.queue[qid][0] = "intermediate"
            second = asyncio.create_task(save())
            await asyncio.sleep(0)
            # The latest caller can disappear while the two older writers wait.
            # Their retries must still commit its snapshot, never the intermediate one.
            _bot.queue[qid][0] = "new"
            newest = asyncio.create_task(save())
            await asyncio.sleep(0)
            newest.cancel()
            with pytest.raises(asyncio.CancelledError):
                await newest
        await entered.wait()
        monkeypatch.setattr(db, "_save_local", original)
        release.set()
        if cancel:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            assert not await first
        assert await second
        assert db._db_written_seq["queue"] == 3
        assert not db._pending_write_data
    finally:
        await asyncio.to_thread(store.close)

    def reopen():
        state = State(tmp_path / "wal", paths)
        try:
            assert state.db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert state.read("queue")[qid][0] == "new"
        finally:
            state.close()

    await asyncio.to_thread(reopen)


async def test_config_and_restore_mongo_mirrors(monkeypatch):
    from bot.workers.handlers import settings

    monkeypatch.setattr(db, "database", True)
    monkeypatch.setattr(db, "save2db", AsyncMock(return_value=True))
    mirror = AsyncMock()
    monkeypatch.setattr(db, "save2db2", mirror)
    await backup.change_config("settings", settings.save_settings_store)
    payload = {
        "schema": backup.BACKUP_SCHEMA_NAME,
        "version": 1,
        "settings": {"quiet_mode": True},
    }
    await backup.restore_backup_payload(payload, mode="merge")
    await db.flush_mongo_mirrors()
    assert [call.args[1] for call in mirror.await_args_list] == ["settings", "settings"]


async def test_proxy_trust_and_spoofed_xff(monkeypatch):
    for name in ("RAILWAY_ENVIRONMENT", "RAILWAY_PUBLIC_DOMAIN", "TRUSTED_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    headers = {
        "X-Forwarded-Host": "proxy.test",
        "X-Forwarded-Proto": "https",
        "Origin": "https://proxy.test",
    }
    async with TestClient(TestServer(server.create_app("secret"))) as client:
        assert (
            await dashboard_post(client, "/login", json={"token": "secret"}, headers=headers)
        ).status == 403
        monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "railway.example")
        assert not server._trust_forwarded_headers(NS(remote="203.0.113.1"))
        assert (
            await dashboard_post(client, "/login", json={"token": "secret"}, headers=headers)
        ).status == 200
        for i in range(6):
            xff = {"X-Forwarded-For": f"1.2.3.{i}, 8.8.8.8, 10.0.0.1"}
            response = await dashboard_post(client, "/login", json={"token": "bad"}, headers=xff)
            assert response.status == (401 if i < 5 else 429)


async def test_probe_url_bounded_range_writes(monkeypatch, tmp_path):
    from bot.utils import media_profile, public_http

    monkeypatch.chdir(tmp_path)
    # The range-boundary test writes only eight mock bytes. Simulate a
    # healthy disk; the actual free-space guard is tested separately below.
    monkeypatch.setattr("shutil.disk_usage", lambda _: NS(free=50 << 30))

    async def chunks(size):
        yield b"data"

    @asynccontextmanager
    async def request(*args, **kwargs):
        yield NS(
            status=206,
            headers={"Content-Range": f"bytes 0-3/{1 << 40}"},
            content=NS(iter_chunked=chunks),
        )

    async def inspect(path):
        assert (await asyncio.to_thread(os.stat, path)).st_size == 8
        return {}

    monkeypatch.setattr(public_http, "request", request)
    monkeypatch.setattr(media_profile, "inspect_local_media", inspect)
    monkeypatch.setattr(
        media_profile, "build_media_inspection", AsyncMock(return_value={})
    )
    await intake.probe_url({"url": "https://8.8.8.8/a.mp4"})


async def test_probe_url_low_disk_rejects_before_request(monkeypatch):
    from bot.utils import public_http

    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2)
    monkeypatch.setattr("shutil.disk_usage", lambda _: NS(free=1 << 30))
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url",
                        AsyncMock(return_value="https://example.invalid/fixture.mp4"))
    request = AsyncMock()
    monkeypatch.setattr(public_http, "request", request)
    with pytest.raises(ops.APIError, match="Insufficient free space"):
        await intake.probe_url({"url": "https://example.invalid/fixture.mp4"})
    request.assert_not_called()


async def test_restore_and_rss_ssrf_validation(monkeypatch):
    entry = ["x", None, (None, None, None, None, (True, "  https://127.0.0.1/  "))]
    monkeypatch.setattr(
        ops, "_decode_backup", lambda *args: {"queue": [(1, entry, {})]}
    )
    form = FormData()
    form.add_field("file", b"{}", filename="a.json")
    async with TestClient(TestServer(server.create_app("token"))) as client:
        response = await dashboard_post(client,
            "/api/backup/restore", data=form, headers={"Authorization": "Bearer token"}
        )
        assert response.status == 400
    monkeypatch.setattr(conf, "RSS_CHAT", "1")
    monkeypatch.setattr(
        _bot,
        "rss_dict",
        {
            "x": {
                "link": "https://8.8.8.8/feed",
                "command": "/l",
                "chat": 1,
                "allow_rss_spam": True,
            }
        },
    )
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="rss"))
    monkeypatch.setattr(
        rss_utils,
        "feedparse",
        lambda _: NS(entries=[{"title": "new", "link": "https://example.org/file"}]),
    )
    resolver = AsyncMock(return_value=[(0, 0, 0, 0, ("127.0.0.1", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    monkeypatch.setattr(rss_utils, "send_rss", AsyncMock())
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    await rss_utils.rss_monitor()
    resolver.assert_awaited_once()
    rss_utils.send_rss.assert_not_awaited()


def test_shared_subtitle_backup_roundtrip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = f"{web_subs.ROOT}/{'a' * 32}.srt"
    web_subs.store(path, b"x" * (3 << 20))
    jobs = {i: {"web_subtitle": path, "subtitle_mode": "softsub"} for i in range(2)}
    warnings = []
    embedded = backup._decode_subtitles(
        backup._export_subtitles([{"meta": m} for m in jobs.values()], warnings)
    )
    assert not backup._collect_subtitle_preview_warnings(jobs, embedded, warnings)
    created = []
    backup._restore_subtitles(jobs, embedded, created, warnings, set())
    assert len(set(created)) == 2 and not warnings
    assert all(Path(p).stat().st_size == 3 << 20 for p in created)


def test_prune_preserves_live_pass_done():
    journal.record_checkpoint((1, 2), "PASS_DONE", completed_passes=[1])
    assert journal.prune_orphaned_checkpoints([(1, 2)]) == 0
    assert journal.prune_orphaned_checkpoints([]) == 1


def test_cleanup_preserves_in_use_temp_assets(tmp_path, monkeypatch):
    from bot.workers.uploaders import coordinator

    monkeypatch.chdir(tmp_path)
    for path in ("temp/sub_stage_live", "temp/tgsplit_live"):
        Path(path).mkdir(parents=True)
    monkeypatch.setitem(
        sub_utils._PENDING_EXTERNAL_SUBS, (1, 2), {"dir": "temp/sub_stage_live"}
    )
    monkeypatch.setitem(
        coordinator._SPLIT_UPLOAD_STATES, (1, 2, 3), {"split_dir": "temp/tgsplit_live"}
    )
    monkeypatch.setattr(
        queue_utils, "_active_temp_paths", {"thumb_live.jpg", "cover_live.jpg"}
    )
    for path in (*queue_utils._active_temp_paths, "thumb_idle.jpg"):
        Path(path).touch()
        os.utime(path, (1, 1))
    import time

    stamp = time.time() - 600
    os.utime("thumb_idle.jpg", (stamp, stamp))
    assert os_utils.cleanup_safe_temp_files(3600)[0] == 0
    assert os_utils.cleanup_safe_temp_files(0)[0] == 1
    assert not Path("thumb_idle.jpg").exists()


def test_symlink_workspace_checkpoint_ownership(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(root, target_is_directory=True)
    (root / "video").write_bytes(b"media")
    journal.record_checkpoint((1, 2), "DOWNLOADED", dl_path=str(root / "video"))
    assert os_utils._owned(link / "video", journal.get_protected_journal_paths())


@pytest.mark.parametrize("git", [False, True])
async def test_cancel_reaps_ffprobe_and_git(monkeypatch, git):
    from bot.utils.frame_selection import extract_video_chapters
    from bot.workers.handlers import stuff

    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    children = []

    async def slow(*args, **kwargs):
        proc = await spawn(
            sys.executable, "-c", "import time; time.sleep(30)", **kwargs
        )
        children.append(proc)
        started.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow)
    monkeypatch.setattr(stuff, "user_is_allowed", lambda _: True)
    task = asyncio.create_task(
        stuff.status(NS(sender_id=1), "", None)
        if git
        else extract_video_chapters(__file__)
    )
    await asyncio.wait_for(started.wait(), 3)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children[0].returncode is not None


@pytest.mark.parametrize("cancel", [False, True])
async def test_clear_failed_jobs_transaction_rollback(monkeypatch, cancel):
    from bot import config_lock
    from bot.workers.auto import transcode
    from bot.workers.handlers.media_tools import _clear_failed_jobs

    def fail():
        assert config_lock.locked()
        if cancel:
            raise asyncio.CancelledError
        return False

    monkeypatch.setattr(transcode, "persist_failed_jobs", fail)
    monkeypatch.setattr(_bot, "failed_jobs", [{"id": 1}])
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await _clear_failed_jobs()
    assert _bot.failed_jobs == [{"id": 1}]
