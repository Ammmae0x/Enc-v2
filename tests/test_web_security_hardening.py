"""Mutation boundary tests use an unmodified aiohttp client."""

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.web import rbac, server
from bot.web.security import Budgets


@pytest.fixture
async def client():
    async with TestClient(TestServer(server.create_app("test-key"))) as c:
        yield c


def headers(c):
    return {"Origin": str(c.make_url("/").origin()), "X-Enc-Dashboard": "1"}


async def test_write_boundary(client):
    valid = headers(client)
    for extra in (
        {},
        {"Origin": "null"},
        {"Origin": "https://evil.test"},
        {"Origin": valid["Origin"] + ":8"},
        {"Referer": "https://evil.test/"},
    ):
        h = {**valid, **extra} if extra else {}
        for path in ("/login", "/api/queue/bulk"):
            response = await client.post(
                path, headers={**h, "Authorization": "Bearer test-key"}, json={}
            )
            assert response.status == 403
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["Referrer-Policy"] == "no-referrer"
            assert "unsafe-inline" not in response.headers["Content-Security-Policy"]
            assert "X-Frame-Options" in response.headers
    assert (
        await client.post("/login", headers={"Origin": valid["Origin"]}, json={})
    ).status == 403
    assert (
        await client.post(
            "/login",
            headers={"Referer": valid["Origin"] + "/login", "X-Enc-Dashboard": "1"},
            json={"token": "test-key"},
        )
    ).status == 200


async def test_limits(client):
    for i in range(6):
        r = await client.post(
            "/login/otp", headers=headers(client), json={"code": "invalid"}
        )
        assert r.status == (401 if i < 5 else 429)
    assert int(r.headers["Retry-After"]) > 0
    b = Budgets()
    for i in range(2048):
        b.check("ip", i)
    assert len(b.rows) == 1024


async def test_audit_and_role(client, monkeypatch):
    monkeypatch.setattr(rbac, "is_enabled", lambda: True)
    monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
    monkeypatch.setattr(
        rbac, "verify_key", lambda token: dict(id="test", role="operator")
    )
    path = "/api/ops/host_health/reset"
    body = {"host": "private.example.org", "url": "https://secret.example"}
    for token, expected in (("limited", 403), ("test-key", 200)):
        h = {**headers(client), "Authorization": "Bearer " + token}
        assert (await client.post(path, json=body, headers=h)).status == expected
    rows = (await (await client.get("/api/ops", headers=h)).json())["audit"]
    assert rows[0]["action"] == path and rows[0]["target"] != "-"
    assert not any(v in str(rows) for v in ("example", "test-key", "limited"))
    for route in client.server.app.router.routes():
        if (
            route.method == "POST"
            and route.resource.canonical not in server.PUBLIC_PATHS
        ):
            assert rbac.role_allows(
                "owner", rbac.required_permission("POST", route.resource.canonical)
            )


def test_dom():
    for p in Path(server.__file__).parent.rglob("*.js"):
        assert "innerHTML" not in p.read_text()


async def test_mutation_and_otp_limits(client, monkeypatch):
    from unittest.mock import AsyncMock

    send = AsyncMock(return_value="challenge")
    monkeypatch.setattr(server.Auth, "send", send)
    h = headers(client)
    assert (await client.post("/login/request_code", headers=h)).status == 200
    r = await client.post("/login/request_code", headers=h)
    assert r.status == 429 and int(r.headers["Retry-After"]) >= 1
    send.assert_awaited_once()
    h["Authorization"] = "Bearer test-key"
    for _ in range(12):
        assert (await client.post("/api/queue/bulk", headers=h, json={})).status == 400
    r = await client.post("/api/queue/bulk", headers=h, json={})
    assert r.status == 429 and int(r.headers["Retry-After"]) > 0
    assert (await client.get("/api/overview", headers=h)).status == 200


async def test_poll_post(client):
    state = client.server.app[server.KEY]
    key, challenge, _, _ = state.issue()
    state.pending[key]["approved"] = True
    r = await client.post(
        "/login/poll", headers=headers(client), json={"challenge_id": challenge}
    )
    assert r.status == 200 and server.COOKIE in r.cookies
    assert key not in state.pending
