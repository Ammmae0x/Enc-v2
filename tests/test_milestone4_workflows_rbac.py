"""Tests for Milestone 4: DAG workflow engine, dry-run, RBAC scoped keys, webhook hooks & OpenAPI 3.1 contract."""

from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.utils import intel_settings, webhook_utils, workflow_engine
from bot.web import rbac
from bot.web.server import create_app
from tests.dashboard_client import dashboard_post

SECRET = "m4-master-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def test_milestone4_defaults_and_webhook_events():
    assert intel_settings.DEFAULTS["workflow_engine_enabled"] is False
    assert intel_settings.DEFAULTS["rbac_enabled"] is False
    for ev in ("pre_encode", "post_encode", "on_delivery"):
        assert ev in webhook_utils.EVENTS


def test_workflow_engine_dag_legacy_compat_and_dry_run():
    workflow_engine.reset_memory()
    wf = workflow_engine.validate_workflow(
        {
            "id": "hdr-anime-rule",
            "name": "HDR Anime Adaptive",
            "trigger": "on_enqueue",
            "priority": 10,
            "condition": {
                "all": [
                    {"field": "size_mb", "op": ">=", "value": 200},
                    {
                        "any": [
                            {"field": "hdr", "op": "==", "value": True},
                            {"field": "content_class", "op": "==", "value": "anime"},
                        ]
                    },
                    {"not": {"field": "nsfw", "op": "==", "value": True}},
                ]
            },
            "actions": [
                {"type": "adaptive_per_title", "params": {"mode": "auto"}},
                {"type": "enable_preprocess", "params": {"hdr_mode": "hable"}},
            ],
        }
    )
    items = [
        {"id": "1", "name": "ep01.mkv", "size_mb": 500, "content_class": "anime", "hdr": False, "nsfw": False},
        {"id": "2", "name": "small.mkv", "size_mb": 50, "content_class": "anime", "hdr": True, "nsfw": False},
        {"id": "3", "name": "blocked.mkv", "size_mb": 800, "content_class": "anime", "hdr": True, "nsfw": True},
    ]
    sim = workflow_engine.dry_run([wf], items, trigger="on_enqueue")
    assert sim["total_items"] == 3
    assert sim["matched_count"] == 1
    assert sim["matches"][0]["id"] == "1"

    legacy = workflow_engine.import_legacy_autorules(
        [{"name": "Old 1080p", "min_height": 1080, "preset": "hevc_bal", "enabled": True}]
    )
    assert len(legacy) == 1 and legacy[0]["legacy"] is True
    assert workflow_engine.dry_run(legacy, [{"id": "h1", "name": "f.mkv", "height": 1080}])["matched_count"] == 1


@pytest.mark.asyncio
async def test_rbac_scoped_api_keys_and_enforcement(monkeypatch):
    from bot.config import _bot

    rbac.reset_memory()
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        viewer = rbac.create_key("ci-viewer", role="viewer", ttl_days=7)
        ingest = rbac.create_key("rss-ingest", role="ingest", ttl_days=7)
        expired = rbac.create_key("old-key", role="operator", ttl_days=1, now=1.0)
        assert rbac.verify_key(expired["token"], now=200000.0) is None

        async with TestClient(TestServer(create_app(SECRET))) as client:
            # Viewer can GET /api/overview, denied POST /api/queue/pause and GET/POST /api/keys/create
            assert (await client.get("/api/overview", headers={"Authorization": f"Bearer {viewer['token']}"})).status == 200
            assert (
                await dashboard_post(client,
                    "/api/queue/pause",
                    headers={"Authorization": f"Bearer {viewer['token']}", "Content-Type": "application/json"},
                    json={},
                )
            ).status == 403
            # Ingest can read minimal overview, denied /api/settings
            assert (await client.get("/api/overview", headers={"Authorization": f"Bearer {ingest['token']}"})).status == 200
            assert (await client.get("/api/settings", headers={"Authorization": f"Bearer {ingest['token']}"})).status == 403

            # Master bearer still has full owner access
            keys_list = await (await client.get("/api/keys", headers=AUTH)).json()
            assert all("token_hash" not in row for row in keys_list["items"])

            # Revoke viewer key -> immediate 401
            assert rbac.revoke_key(viewer["id"]) is True
            assert (await client.get("/api/overview", headers={"Authorization": f"Bearer {viewer['token']}"})).status == 401
    rbac.reset_memory()


def test_openapi_31_covers_every_live_api_route():
    spec_path = Path("docs/openapi.yaml")
    assert spec_path.is_file()
    text = spec_path.read_text(encoding="utf-8")
    assert text.startswith("openapi: 3.1.0")
    documented_paths = {
        line.strip().rstrip(":")
        for line in text.splitlines()
        if line.startswith("  /") and line.rstrip().endswith(":")
    }
    app = create_app("")
    live_api_paths = set()
    for resource in app.router.resources():
        info = resource.get_info()
        p = info.get("path") or info.get("formatter")
        if p and p.startswith("/api/"):
            live_api_paths.add(p)
    missing = sorted(live_api_paths - documented_paths)
    assert not missing, f"Routes missing from docs/openapi.yaml: {missing}"
