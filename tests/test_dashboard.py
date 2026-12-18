import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import web as dashboard
from bot.config import _bot, conf
from bot.utils import db_utils
from bot.web import api
from bot.web.server import COOKIE, create_app
from bot.workers.auto import transcode
from bot.workers.handlers import settings

SECRET = "only-in-http-headers"
AUTH = {"Authorization": "Bearer " + SECRET}


@pytest.fixture
async def client():
    async with TestClient(TestServer(create_app(SECRET))) as c:
        yield c


async def test_dashboard_login(client):
    assert await (await client.get("/healthz")).json() == {"status": "ok"}
    for path in [
        "/",
        "/app.js",
        "/app.css",
        "/api/overview",
        "/api/queue",
        "/api/settings",
        "/api/presets",
        "/api/quarantine",
        "/api/history",
    ]:
        response = await client.get(path)
        assert response.status == 401
        assert SECRET not in await response.text()
    assert (await client.post("/api/queue/pause", json={})).status == 401
    assert SECRET not in await (await client.get("/login")).text()
    reply = await client.post("/login", json={"token": SECRET})
    cookie = reply.cookies[COOKIE]
    assert (
        cookie["httponly"] and cookie["samesite"] == "Strict" and cookie.value != SECRET
    )
    assert (await client.get("/")).status == 200
    assert (await client.post("/api/queue/pause", json={})).status == 403
    assert (
        await client.post("/logout", headers={"X-Enc-Dashboard": "1"})
    ).status == 200
    assert (await client.get("/")).status == 401


async def test_login_limit(client):
    for _ in range(5):
        assert (await client.post("/login", json={"token": "bad"})).status == 401
    assert (await client.post("/login", json={"token": "bad"})).status == 429


async def test_login_origin_reverse_proxy(client):
    assert (
        await client.post(
            "/login",
            json={"token": SECRET},
            headers={"Origin": "https://evil.example"},
        )
    ).status == 403
    assert (
        await client.post(
            "/login",
            json={"token": SECRET},
            headers={
                "X-Forwarded-Host": "dash.up.railway.app:8443, internal.proxy:8080",
                "Origin": "https://internal.proxy:8080",
            },
        )
    ).status == 403

    form_reply = await client.post(
        "/login",
        data={"token": SECRET},
        headers={
            "Host": "dash.up.railway.app:8080",
            "Origin": "https://dash.up.railway.app",
        },
        allow_redirects=False,
    )
    assert form_reply.status == 303
    assert form_reply.headers["Location"] == "/"
    assert COOKIE in form_reply.cookies

    forwarded_reply = await client.post(
        "/login",
        json={"token": SECRET},
        headers={
            "X-Forwarded-Host": "dash.up.railway.app:8443, internal.proxy:8080",
            "Origin": "https://dash.up.railway.app",
        },
    )
    assert forwarded_reply.status == 200
    assert (
        await client.post(
            "/logout",
            headers={
                "X-Forwarded-Host": "dash.up.railway.app",
                "Origin": "https://evil.example",
                "X-Enc-Dashboard": "1",
            },
        )
    ).status == 403
    assert (
        await client.post(
            "/logout",
            headers={
                "X-Forwarded-Host": "dash.up.railway.app",
                "Origin": "https://dash.up.railway.app",
                "X-Enc-Dashboard": "1",
            },
        )
    ).status == 200


async def test_login_null_origin_allowed_but_api_rejected(client):
    reply = await client.post(
        "/login",
        data={"token": SECRET},
        headers={"Origin": "null"},
        allow_redirects=False,
    )
    assert reply.status == 303
    assert reply.headers["Location"] == "/"
    assert "Set-Cookie" in reply.headers
    assert COOKIE in reply.cookies

    api_reply = await client.post(
        "/api/queue/pause",
        json={},
        headers={"Origin": "null", "X-Enc-Dashboard": "1"},
    )
    assert api_reply.status == 403
    assert not _bot.paused

    logout_reply = await client.post(
        "/logout",
        headers={"Origin": "null", "X-Enc-Dashboard": "1"},
    )
    assert logout_reply.status == 403
    assert (await client.get("/")).status == 200


async def test_unauthenticated_html_root_redirects_to_login(client):
    browser_headers = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9"}
    root_reply = await client.get(
        "/", headers=browser_headers, allow_redirects=False
    )
    assert root_reply.status == 302
    assert root_reply.headers["Location"] == "/login"

    for headers in ({}, browser_headers):
        api_reply = await client.get(
            "/api/overview", headers=headers, allow_redirects=False
        )
        assert api_reply.status == 401
        assert await api_reply.json() == {"error": "Unauthorized"}

    json_root = await client.get(
        "/", headers={"Accept": "application/json"}, allow_redirects=False
    )
    assert json_root.status == 401
    assert await json_root.json() == {"error": "Unauthorized"}

    assert (await client.post("/login", json={"token": SECRET})).status == 200
    authed_root = await client.get(
        "/", headers=browser_headers, allow_redirects=False
    )
    assert authed_root.status == 200


async def test_queue(client, monkeypatch):
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    _bot.queue.update({(1, i): [str(i), (1, None), []] for i in range(3)})

    async def change(action, body=None):
        return (
            await client.post("/api/queue/" + action, headers=AUTH, json=body or {})
        ).status

    snapshot = await (await client.get("/api/queue", headers=AUTH)).json()

    def target(i):
        return {"id": snapshot["items"][i]["id"], "revision": snapshot["revision"]}

    assert await change("remove", target(0)) == 409
    old = target(2)
    assert await change("promote", old) == 200
    assert list(_bot.queue)[1] == (1, 2)
    assert await change("remove", old) == 409
    snapshot = await (await client.get("/api/queue", headers=AUTH)).json()
    assert await change("remove", target(1)) == 200
    assert (1, 2) not in _bot.queue
    assert await change("pause") == 200 and 0 in _bot.paused
    assert await change("drain") == 200 and _bot.draining
    assert await change("resume") == 200 and not _bot.draining and not _bot.paused


async def test_overview_and_history(client, monkeypatch):
    from bot.web.progress import transfer

    monkeypatch.setattr(conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr("bot.web.progress._samples", {})
    transfer("download", "a.mkv", 50, 100, speed=10)
    row = {
        "name": "Blue sky",
        "preset": "fast720",
        "input_bytes": 200,
        "output_bytes": 100,
        "source_chat": 123,
    }
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})

    async def get(path):
        reply = await client.get("/api/" + path, headers=AUTH)
        assert reply.status == 200
        return await reply.json()

    overview = await get("overview")
    assert overview["stages"]["download"]["eta"] == 5
    assert "pct" in overview["memory"] and overview["disk"]["limit_bytes"] > 0
    assert (await get("history?q=sky"))["items"][0]["name"] == "Blue sky"
    assert (await get("history?q=volcano"))["items"] == []
    assert "source_chat" not in (await get("history"))["items"][0]
    assert (await get("presets"))["items"][0]["preset"] == "fast720"


async def test_settings(client):
    async def change(obj, route=""):
        return (
            await client.post("/api/settings" + route, headers=AUTH, json=obj)
        ).status

    response = await client.get("/api/settings", headers=AUTH)
    values = await response.json()
    assert "WEB_DASHBOARD_TOKEN" not in values["values"]
    assert (
        await change({"anomaly_alerts_enabled": True, "prefetch_max_ram_pct": 22})
        == 400
    )
    assert not _bot.anomaly_alerts_enabled
    assert await change({"OWNER": "12"}) == 400
    assert await change({"prefetch_max_ram_pct": 75}) == 200
    assert _bot.prefetch_max_ram_pct == 75
    for profile in values["profiles"]:
        assert await change({"profile": profile}, "/profile") == 200
    assert await change({"profile": "unknown"}, "/profile") == 400
    assert _bot.prefetch_max_ram_pct == 75


@pytest.mark.parametrize("action", ["replay", "clear"])
async def test_quarantine(client, monkeypatch, action):
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    qid = (2, 3)
    job = ["a.mkv", (2, None), ("v", "f", ("tg", "None"), None, (True, None))]
    transcode._record_failed_job(
        qid, "a", "corrupt", job_val=job, err_type="INPUT_INVALID"
    )
    data = await (await client.get("/api/quarantine", headers=AUTH)).json()
    assert "job_entry" not in data["items"][0]
    body = {"id": data["items"][0]["id"], "revision": data["revision"], "confirm": True}
    path = "/api/quarantine/" + action
    assert (await client.post(path, headers=AUTH, json=body)).status == 200
    assert (qid in _bot.queue) == (action == "replay")
    assert (await client.post(path, headers=AUTH, json=body)).status == 409


async def test_lifecycle(monkeypatch):
    assert not conf.WEB_DASHBOARD_ENABLED
    monkeypatch.setattr(conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(conf, "WEB_DASHBOARD_TOKEN", "")
    monkeypatch.setattr(conf, "WEB_DASHBOARD_PORT", 0)
    try:
        await dashboard.start_dashboard()
        runner = dashboard._runner
        await dashboard.start_dashboard()
        assert dashboard._runner is runner
        assert len(dashboard._generated) >= 42
        event = SimpleNamespace(
            sender_id=123456789, chat_id=-100, is_private=False, reply=AsyncMock()
        )
        await settings.settings_cmd(event, "web")
        assert dashboard._generated not in event.reply.await_args.args[0]
        event.chat_id = event.sender_id
        event.is_private = True
        await settings.settings_cmd(event, "web")
        assert dashboard._generated in event.reply.await_args.args[0]
    finally:
        await dashboard.stop_dashboard()
        await dashboard.stop_dashboard()
    assert not runner.sites and dashboard._generated is None
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        sock.listen()
        monkeypatch.setattr(conf, "WEB_DASHBOARD_PORT", sock.getsockname()[1])
        await dashboard.start_dashboard()
        assert dashboard._runner is None
