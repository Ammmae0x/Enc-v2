"""Source access diagnostics: no credentials, scope escalation, or media requests."""

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.utils.ytdlp_utils import source_access_status
from bot.web import rbac
from bot.web.server import create_app

SECRET = "synthetic-owner-secret"
AUTH = {"Authorization": "Bearer " + SECRET}
ROUTE = "/api/settings/source-access"


@pytest.fixture
async def client():
    async with TestClient(TestServer(create_app(SECRET))) as c:
        yield c


def test_source_status_uses_only_readability(monkeypatch, tmp_path):
    monkeypatch.delenv("YTDLP_COOKIES_FILE", raising=False)
    monkeypatch.setattr(conf, "YTDLP_COOKIES_FILE", "", raising=False)
    assert source_access_status() == {
        "legacy_cookie_file": "not_configured",
        "web_login_supported": False,
        "authorized_mode_enabled": False,
        "public_sources_only": True,
    }
    missing = tmp_path / "private-cookie-filename"
    monkeypatch.setenv("YTDLP_COOKIES_FILE", str(missing))
    assert source_access_status()["legacy_cookie_file"] == "unavailable"
    missing.write_text("synthetic cookie payload, do not return")
    assert source_access_status()["legacy_cookie_file"] == "readable"
    assert missing.read_text() == "synthetic cookie payload, do not return"
    monkeypatch.setenv("YTDLP_COOKIES_FILE", str(tmp_path))
    assert source_access_status()["legacy_cookie_file"] == "unavailable"
    monkeypatch.setenv("YTDLP_AUTHORIZED_SOURCE_METHODS", "exact_origin_cookie@https://media.example")
    assert source_access_status()["authorized_mode_enabled"] is True
    assert source_access_status()["public_sources_only"] is False


async def test_owner_source_access_never_reveals_paths_or_values(
    client, monkeypatch, tmp_path
):
    fake_file = tmp_path / "sensitive-filename"
    fake_file.write_text("synthetic-account-cookie-value")
    monkeypatch.setenv("YTDLP_COOKIES_FILE", str(fake_file))
    assert (await client.get(ROUTE)).status == 401
    reply = await client.get(ROUTE, headers=AUTH)
    assert reply.status == 200
    assert reply.headers["Cache-Control"] == "no-store"
    body = await reply.text()
    assert "sensitive-filename" not in body
    assert "synthetic-account-cookie-value" not in body
    assert str(tmp_path) not in body
    assert await reply.json() == {
        "legacy_cookie_file": "readable",
        "web_login_supported": False,
        "authorized_mode_enabled": False,
        "public_sources_only": True,
    }


@pytest.mark.parametrize("role", ["admin", "operator", "viewer", "ingest"])
async def test_scoped_nonowners_cannot_read_source_access(client, monkeypatch, role):
    monkeypatch.setattr(rbac, "is_enabled", lambda: True)
    monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
    monkeypatch.setattr(
        rbac,
        "verify_key",
        lambda _key: {"id": "synthetic-scope", "role": role},
    )
    assert rbac.required_permission("GET", ROUTE) == "owner"
    assert (await client.get(ROUTE, headers={"Authorization": "Bearer scoped"})).status == 403


def test_source_access_owner_permission_mapping():
    assert rbac.required_permission("GET", ROUTE) == "owner"
    assert rbac.required_permission("HEAD", ROUTE) == "owner"
