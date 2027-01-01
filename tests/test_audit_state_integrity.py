import asyncio
import ast
import os
import time
from collections import OrderedDict
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.utils import batch_digest, os_utils, queue_utils
from bot.web import auth, server, telegram_webapp
from bot.workers.auto import transcode_delivery
from tests.dashboard_client import dashboard_post
from tests.test_milestone1_foundation import _sign_init_data


async def test_reclaim_keeps_lease_acquired_after_scan_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifact = Path("temp/fixture.mkv")
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_bytes(b"fixture")
    old = time.time() - 90_000
    os.utime(artifact, (old, old))
    scan_ready, resume_scan = Event(), Event()
    snapshot = queue_utils.get_protected_runtime_paths

    def pause_after_snapshot():
        protected = snapshot()
        scan_ready.set()
        assert resume_scan.wait(5)
        return protected

    monkeypatch.setattr(queue_utils, "get_protected_runtime_paths", pause_after_snapshot)
    cleanup = asyncio.create_task(asyncio.to_thread(os_utils.cleanup_safe_temp_files, 86400, max_entries=256))
    try:
        assert await asyncio.to_thread(scan_ready.wait, 5)
        release_first = queue_utils.protect_temp_path(artifact)
        release_second = queue_utils.protect_temp_path(artifact.absolute())
        release_first()
        resume_scan.set()
        try:
            assert await cleanup == (0, 0)
            assert artifact.read_bytes() == b"fixture"
        finally:
            release_second()
    finally:
        resume_scan.set()
        await cleanup
    monkeypatch.setattr(queue_utils, "get_protected_runtime_paths", snapshot)
    assert os_utils.cleanup_safe_temp_files(86400, max_entries=256) == (1, 7)


def test_reclaim_rejects_replaced_file(tmp_path):
    path = tmp_path / "original"
    path.write_bytes(b"first")
    observed = path.stat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"other")
    replacement.replace(path)
    with queue_utils.claim_unleased_path(path, observed) as allowed:
        assert not allowed


async def test_telegram_consumption_survives_restart_without_revocation(monkeypatch):
    monkeypatch.setattr(conf, "OWNER", "999")
    monkeypatch.setattr(conf, "BOT_TOKEN", "123456:fixture-signing-token")
    monkeypatch.setattr(telegram_webapp, "is_enabled", lambda: True)
    date = int(time.time()) - 1
    consumed = _sign_init_data(conf.BOT_TOKEN, {"id": 999}, auth_date=date)
    fresh = _sign_init_data(conf.BOT_TOKEN, {"id": 999, "first_name": "Owner"}, auth_date=date)
    route = "/api/auth/telegram"
    async with TestClient(TestServer(server.create_app("fixture-dashboard"))) as client:
        response = await dashboard_post(client, route, json={"init_data": consumed})
        assert response.status == 200
        state = client.app[auth.KEY]
        persisted = await asyncio.to_thread(state.db.read, "web_sessions", {})
        markers = persisted[auth._TELEGRAM_REPLAY_KEY]
        assert len(markers) == 2 and all(len(marker) == 64 for marker in markers)
        assert consumed not in str(persisted)
        assert all(time.time() < until < time.time() + 361 for until in markers.values())

    async with TestClient(TestServer(server.create_app("fixture-dashboard"))) as client:
        state = client.app[auth.KEY]
        assert state.revoked_before == 0 and state.telegram_logins == markers
        assert (await dashboard_post(client, route, json={"init_data": consumed})).status == 401
        assert (await dashboard_post(client, route, json={"init_data": fresh})).status == 200


async def test_failed_session_commit_leaves_no_consumed_marker(monkeypatch):
    async with TestClient(TestServer(server.create_app("fixture-dashboard"))) as client:
        state = client.app[auth.KEY]
        marker = ("fixture-digest", "fixture-signature", int(time.time()))
        write = state.write
        monkeypatch.setattr(state, "write", lambda _: False)
        with pytest.raises(web.HTTPServiceUnavailable):
            await state.create("", False, "loopback", "", telegram=marker)
        assert not state.telegram_logins and not state.sessions
        monkeypatch.setattr(state, "write", write)
        sid, _ = await state.create("", False, "loopback", "", telegram=marker)
        assert state.valid(auth.digest(sid)) and len(state.telegram_logins) == 2


async def test_retry_expiry_stays_bounded_without_scheduled_timers(monkeypatch):
    monkeypatch.setattr(batch_digest, "_RUNS", OrderedDict())
    monkeypatch.setattr(batch_digest, "_RETRIES", OrderedDict())
    monkeypatch.setattr(batch_digest, "get_runtime_flag", lambda _: True)
    clock = 100.0
    monkeypatch.setattr(batch_digest, "time", type("Clock", (), {"monotonic": staticmethod(lambda: clock)}))
    monkeypatch.setattr(transcode_delivery, "_send_final_recap", AsyncMock(return_value=True))
    loop = asyncio.get_running_loop()

    def unexpected_timer(*args, **kwargs):
        pytest.fail("retry recap allocated a timer")

    with monkeypatch.context() as patch:
        patch.setattr(loop, "call_later", unexpected_timer)
        for job in range(batch_digest._RUN_LIMIT + 10):
            batch_digest.record((job, 1), batch=False, ok=False, name="fixture", input_bytes=0, output_bytes=0)
            assert await batch_digest.send(job)
    assert len(batch_digest._RETRIES) == batch_digest._RUN_LIMIT
    token = next(iter(batch_digest._RETRIES))
    assert batch_digest.retry_payload(token)[0]
    clock += batch_digest._RETRY_TTL
    assert batch_digest.retry_payload(token) == (None, None)
    assert not batch_digest._RETRIES


def test_bot_has_no_builtin_dynamic_code_calls():
    root = Path(__file__).resolve().parents[1] / "bot"
    violations = []
    for file in root.rglob("*.py"):
        for item in ast.walk(ast.parse(file.read_bytes())):
            if not isinstance(item, ast.Call):
                continue
            target = item.func
            if (
                isinstance(target, ast.Name) and target.id in {"__import__", "eval", "exec"}
                or isinstance(target, ast.Attribute) and target.attr in {"__import__", "eval", "exec"}
                and isinstance(target.value, ast.Name) and target.value.id in {"builtins", "__builtins__"}
            ):
                violations.append((file.relative_to(root), item.lineno))
    assert not violations
