"""Restart-safe, atomic Telegram Mini App replay protection."""

import asyncio
import hashlib
import json
import time
from urllib.parse import parse_qsl, urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.web import auth, server, telegram_webapp
from tests.dashboard_client import dashboard_post
from tests.test_milestone1_foundation import _sign_init_data


@pytest.mark.asyncio
async def test_telegram_consumption_survives_restart_and_equivalent_encoding(monkeypatch):
    monkeypatch.setattr(conf, "OWNER", "999")
    monkeypatch.setattr(conf, "BOT_TOKEN", "123456:fixture-signing-token")
    monkeypatch.setattr(telegram_webapp, "is_enabled", lambda: True)
    date = int(time.time()) - 1
    consumed = _sign_init_data(conf.BOT_TOKEN, {"id": 999}, auth_date=date)
    equivalent = urlencode(list(reversed(parse_qsl(consumed))))
    assert equivalent != consumed
    fresh = _sign_init_data(conf.BOT_TOKEN, {"id": 999, "first_name": "Owner"}, auth_date=date)
    signature = telegram_webapp.verify_init_data(consumed, conf.BOT_TOKEN, owner_raw="999")["_signature"]
    raw_digest = hashlib.sha256(consumed.encode()).hexdigest()
    route = "/api/auth/telegram"
    async with TestClient(TestServer(server.create_app("fixture-dashboard"))) as client:
        response = await dashboard_post(client, route, json={"init_data": consumed})
        assert response.status == 200
        state = client.app[auth.KEY]
        persisted = await asyncio.to_thread(state.db.read, "web_sessions", {})
        markers = persisted[auth._TELEGRAM_REPLAY_KEY]
        assert len(markers) == 2 and all(len(marker) == 64 for marker in markers)
        encoded = json.dumps(persisted)
        assert consumed not in encoded and signature not in encoded and raw_digest not in encoded
        assert all(time.time() < until < time.time() + 362 for until in markers.values())
        assert (await dashboard_post(client, route, json={"init_data": equivalent})).status == 401

    async with TestClient(TestServer(server.create_app("fixture-dashboard"))) as client:
        state = client.app[auth.KEY]
        assert state.telegram_logins == markers
        assert (await dashboard_post(client, route, json={"init_data": consumed})).status == 401
        assert (await dashboard_post(client, route, json={"init_data": equivalent})).status == 401
        assert (await dashboard_post(client, route, json={"init_data": fresh})).status == 200


@pytest.mark.asyncio
async def test_failed_session_commit_does_not_consume_marker(monkeypatch):
    async with TestClient(TestServer(server.create_app("fixture-dashboard"))) as client:
        state = client.app[auth.KEY]
        marker = ("fixture-digest", "fixture-signature", int(time.time()))
        write = state.write
        existing = dict(state.sessions)
        previous_markers = dict(state.telegram_logins)
        monkeypatch.setattr(state, "write", lambda _: False)
        with pytest.raises(web.HTTPServiceUnavailable):
            await state.create("", False, "loopback", "", telegram=marker)
        assert state.sessions == existing and state.telegram_logins == previous_markers
        monkeypatch.setattr(state, "write", write)
        sid, _ = await state.create("", False, "loopback", "", telegram=marker)
        assert state.valid(auth.digest(sid))
        assert len(state.telegram_logins) == len(previous_markers) + 2


def test_live_replay_markers_reject_invalid_or_expired_records():
    now = 1000
    live, expired, invalid = "a" * 64, "b" * 64, "c" * 64
    values = {live: now + 1, expired: now, invalid: float("inf"), "not-a-digest": now + 3}
    assert auth._live_telegram_markers(values, now) == {live: now + 1}
    assert auth._live_telegram_markers(None, now) == {}
