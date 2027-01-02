"""Regression tests for RBAC key-management privilege escalation and review-token scoping."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import db_utils
from bot.web import ops, rbac, server
from tests.dashboard_client import dashboard_post

MASTER_SECRET = "ui-diag-master-secret"


def test_rbac_key_mutations_require_owner():
    assert rbac.required_permission("POST", "/api/keys/create") == "owner"
    assert rbac.required_permission("POST", "/api/keys/revoke") == "owner"
    for role in ("viewer", "ingest", "operator", "admin"):
        assert rbac.role_allows(role, rbac.required_permission("POST", "/api/keys/create")) is False
        assert rbac.role_allows(role, rbac.required_permission("POST", "/api/keys/revoke")) is False
    assert rbac.role_allows("owner", rbac.required_permission("POST", "/api/keys/create")) is True
    assert rbac.role_allows("owner", rbac.required_permission("POST", "/api/keys/revoke")) is True


@pytest.mark.asyncio
async def test_admin_cannot_create_or_revoke_keys_while_owner_can(monkeypatch):
    rbac.reset_memory()
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        owner_key = rbac.create_key("real-owner", role="owner", ttl_days=7)
        admin_key = rbac.create_key("scoped-admin", role="admin", ttl_days=7)
        viewer_key = rbac.create_key("scoped-viewer", role="viewer", ttl_days=7)
        try:
            async with TestClient(TestServer(server.create_app(MASTER_SECRET))) as client:
                admin_hdrs = {"Authorization": f"Bearer {admin_key['token']}"}
                owner_hdrs = {"Authorization": f"Bearer {owner_key['token']}"}

                # Admin can still inspect key metadata (without hashes)
                list_resp = await client.get("/api/keys", headers=admin_hdrs)
                assert list_resp.status == 200
                list_data = await list_resp.json()
                assert all("token_hash" not in row for row in list_data["items"])

                # Admin cannot mint owner or viewer keys
                for target_role in ("owner", "admin", "viewer"):
                    resp = await dashboard_post(
                        client,
                        "/api/keys/create",
                        headers=admin_hdrs,
                        json={"label": f"esc-{target_role}", "role": target_role},
                    )
                    assert resp.status == 403

                # Admin cannot revoke owner or viewer keys
                assert (
                    await dashboard_post(
                        client,
                        "/api/keys/revoke",
                        headers=admin_hdrs,
                        json={"id": owner_key["id"]},
                    )
                ).status == 403
                assert rbac.is_key_active(owner_key["id"]) is True
                assert (
                    await dashboard_post(
                        client,
                        "/api/keys/revoke",
                        headers=admin_hdrs,
                        json={"id": viewer_key["id"]},
                    )
                ).status == 403
                assert rbac.is_key_active(viewer_key["id"]) is True

                # Negative control: owner key can create and revoke scoped keys
                created_resp = await dashboard_post(
                    client,
                    "/api/keys/create",
                    headers=owner_hdrs,
                    json={"label": "ok-viewer", "role": "viewer", "ttl_days": 1},
                )
                assert created_resp.status == 200
                created_id = (await created_resp.json())["key"]["id"]
                assert rbac.is_key_active(created_id) is True

                revoked_resp = await dashboard_post(
                    client,
                    "/api/keys/revoke",
                    headers=owner_hdrs,
                    json={"id": created_id},
                )
                assert revoked_resp.status == 200
                assert rbac.is_key_active(created_id) is False
        finally:
            rbac.reset_memory()


@pytest.mark.asyncio
async def test_bulk_remove_preview_token_is_scoped_to_principal(monkeypatch):
    ops._delete_reviews.clear()
    rbac.reset_memory()
    monkeypatch.setattr(_bot, "rbac_enabled", True, raising=False)
    monkeypatch.setattr(_bot, "paused", [0])
    monkeypatch.setattr(_bot, "queue", {(1, "a"): ["alpha.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, None))]})
    monkeypatch.setattr(_bot, "queue_meta", {(1, "a"): {"priority": 1}})
    monkeypatch.setattr(_bot, "queue_version", 7)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True))
    with patch("bot.utils.local_db_utils._commit", return_value=True):
        op_a = rbac.create_key("op-a", role="operator", ttl_days=7)
        op_b = rbac.create_key("op-b", role="operator", ttl_days=7)
        try:
            async with TestClient(TestServer(server.create_app(MASTER_SECRET))) as client:
                hdr_a = {"Authorization": f"Bearer {op_a['token']}"}
                hdr_b = {"Authorization": f"Bearer {op_b['token']}"}

                preview_resp = await dashboard_post(
                    client,
                    "/api/queue/bulk_remove",
                    headers=hdr_a,
                    json={"dry_run": True, "contains": "alpha"},
                )
                assert preview_resp.status == 200
                preview = await preview_resp.json()
                token = preview["preview_token"]

                # Different operator cannot redeem op_a's token (and must not burn it!)
                steal_resp = await dashboard_post(
                    client,
                    "/api/queue/bulk_remove",
                    headers=hdr_b,
                    json={
                        "dry_run": False,
                        "contains": "alpha",
                        "preview_token": token,
                        "revision": preview["revision"],
                    },
                )
                assert steal_resp.status == 409
                assert (1, "a") in _bot.queue

                # Original operator can still redeem their own token
                ok_resp = await dashboard_post(
                    client,
                    "/api/queue/bulk_remove",
                    headers=hdr_a,
                    json={
                        "dry_run": False,
                        "contains": "alpha",
                        "preview_token": token,
                        "revision": preview["revision"],
                    },
                )
                assert ok_resp.status == 200
                assert (await ok_resp.json())["removed"] == 1
                assert (1, "a") not in _bot.queue
        finally:
            ops._delete_reviews.clear()
            rbac.reset_memory()
