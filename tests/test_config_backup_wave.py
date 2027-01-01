"""Configuration transfer, owner-only HTTP access, and operational audit bounds."""

import json
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import autorule_utils, config_backup, db_utils, operations_audit
from bot.web import rbac
from bot.web.server import create_app
from bot.workers.handlers import settings


@pytest.fixture
def transfer_state(monkeypatch):
    monkeypatch.setattr(_bot, "auto_edge_trim", False)
    monkeypatch.setattr(_bot, "smart_fps_cap", False)
    monkeypatch.setattr(_bot, "workflow_profiles", {"film": {"filename_template": "{title}"}})
    monkeypatch.setattr(_bot, "filename_template", "{title}")
    monkeypatch.setattr(_bot, "caption_template", "Title {title}")
    monkeypatch.setattr(_bot, "rss_dict", {
        "Portable": {
            "link": "https://feeds.example.org/media.xml", "command": "/l", "chat": [-100102],
            "inf": [["episode"]], "exf": [], "direct": True, "paused": True,
            "last_feed": "https://example.org/private?token=past-fixture-token",
            "cookie": "hidden-fixture-cookie",
        },
        "Private": {"link": "https://feeds.example.org/rss?token=hidden-fixture-token"},
    })
    autorule_utils.add_autorule("vcodec:hevc -> skip=compact")
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(operations_audit, "_ROWS", deque(maxlen=200))


async def test_backup_export_keeps_portable_configuration_and_strips_credentials(transfer_state, monkeypatch):
    monkeypatch.setenv("SESSION_STRING", "local-session-fixture")
    monkeypatch.setattr(_bot, "caption_template", "local-session-fixture")
    data, count = await config_backup.export_config()
    assert count >= 2
    assert data["version"] == 1
    assert data["intel_settings"]["hd_video_cover"] is True
    assert data["intel_settings"]["hd_photo_mode"] == "hd"
    assert data["workflow_profiles"] == {"film": {"filename_template": "{title}"}}
    assert data["templates"] == {"filename_template": "{title}"}
    assert data["autorules"][0]["actions"] == {"skip": "compact"}
    assert list(data["rss_rules"]) == ["Portable"]
    text = json.dumps(data)
    assert all(word not in text for word in ("last_feed", "hidden-fixture", "local-session-fixture", "cookie", "BOT_TOKEN", "API_HASH", "MONGO_URI", "WEB_DASHBOARD_TOKEN"))
    assert config_backup.validate(data) == data


async def test_restore_exact_diff_revision_and_commit(transfer_state):
    data, _ = await config_backup.export_config()
    data["intel_settings"]["smart_fps_cap"] = True
    data["workflow_profiles"]["new"] = {"filename_template": "{title}"}
    data["rss_rules"]["Portable"]["inf"] = [["new"]]
    result = await config_backup.restore_config(data)
    assert not result["applied"]
    assert ["intel_settings", "smart_fps_cap"] in result["diff"]["changed"]
    assert ["workflow_profiles", "new"] in result["diff"]["added"]
    assert ["templates", "caption_template"] in result["diff"]["unchanged"]
    assert ["rss_rules", "Portable", "inf"] in result["diff"]["changed"]
    assert not _bot.smart_fps_cap and "new" not in _bot.workflow_profiles
    db_utils.save2db2.assert_not_awaited()
    settings.update_runtime_setting("auto_edge_trim", True, persist=False)
    with pytest.raises(config_backup.BackupConflict):
        await config_backup.restore_config(data, result["review"])
    result = await config_backup.restore_config(data)
    applied = await config_backup.restore_config(data, result["review"])
    assert applied["applied"] and _bot.smart_fps_cap
    assert _bot.workflow_profiles["new"]["filename_template"] == "{title}"
    assert _bot.rss_dict["Portable"]["inf"] == [["new"]]
    assert _bot.rss_dict["Portable"]["last_feed"].endswith("past-fixture-token")
    assert "Private" in _bot.rss_dict
    db_utils.save2db2.assert_awaited_once()
    assert operations_audit.snapshot()[0]["action"] == "config_imported"


async def test_restore_rolls_back_settings_on_rss_failure(transfer_state):
    data, _ = await config_backup.export_config()
    data["intel_settings"]["smart_fps_cap"] = True
    data["rss_rules"]["Portable"]["paused"] = False
    result = await config_backup.restore_config(data)
    db_utils.save2db2.return_value = False
    with pytest.raises(RuntimeError):
        await config_backup.restore_config(data, result["review"])
    assert _bot.smart_fps_cap is False and _bot.rss_dict["Portable"]["paused"] is True
    assert not Path(settings.SETTINGS_FILE).exists()
    assert not operations_audit.snapshot()


async def test_restore_keeps_excluded_private_autorules(transfer_state, monkeypatch):
    monkeypatch.setenv("SESSION_STRING", "private-autorule-fixture")
    autorule_utils.add_autorule("re:private-autorule-fixture -> skip=copy")
    data, excluded = await config_backup.export_config()
    assert excluded >= 2 and len(data["autorules"]) == 1
    data["autorules"] = []
    result = await config_backup.restore_config(data)
    assert result["diff"]["removed"] == [["autorules", "1"]]
    assert (await config_backup.restore_config(data, result["review"]))["applied"]
    rules = autorule_utils.load_autorules()
    assert len(rules) == 1
    assert rules[0]["matchers"]["re"] == ["private-autorule-fixture"]


@pytest.mark.parametrize("section,key,value", [
    ("intel_settings", "BOT_TOKEN", "value"),
    ("intel_settings", "smart_fps_cap", "true"),
    ("workflow_profiles", "new", {"API_HASH": "value"}),
    ("templates", "caption_template", "Authorization: Bearer sample-secret"),
    ("templates", "filename_template", "mongodb://host/private"),
])
async def test_restore_rejects_invalid_and_credential_bearing_data(transfer_state, section, key, value):
    data, _ = await config_backup.export_config()
    data[section][key] = value
    with pytest.raises(ValueError):
        await config_backup.restore_config(data)
    db_utils.save2db2.assert_not_awaited()


async def test_owner_only_config_endpoints(transfer_state, monkeypatch):
    app = create_app("dashboard-master")
    monkeypatch.setattr(rbac, "is_enabled", lambda: True)
    monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
    monkeypatch.setattr(rbac, "verify_key", lambda raw: {"role": raw, "id": "redacted-test"} if raw in ("admin", "owner", "viewer") else None)
    async with TestClient(TestServer(app)) as client:
        origin = str(client.make_url("/")).rstrip("/")
        def headers(key):
            return {"Authorization": f"Bearer {key}", "Origin": origin, "X-Enc-Dashboard": "1"}
        for role in ("admin", "viewer"):
            response = await client.get("/api/settings/backup", headers=headers(role))
            assert response.status == 403
            response = await client.post("/api/settings/restore", headers=headers(role), json={})
            assert response.status == 403
        assert (await client.get("/api/settings/backup")).status == 401
        response = await client.get("/api/settings/backup", headers=headers("dashboard-master"))
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        backup = await response.json()
        response = await client.post("/api/settings/restore", headers=headers("owner"), json={"backup": backup})
        assert response.status == 200
        assert not (await response.json())["applied"]
        response = await client.post("/api/settings/restore", headers=headers("owner"), json={"backup": backup, "review": None})
        assert response.status == 400


def test_operations_audit_bounds_and_redaction(monkeypatch):
    monkeypatch.setattr(operations_audit, "_ROWS", deque(maxlen=200))
    operations_audit.record("auto_recovery")
    with operations_audit.actor_scope("Bearer example-actor-secret", "owner"):
        for count in range(210):
            operations_audit.record("bulk_queue_edit", count=count)
        operations_audit.record("arbitrary-secret-action")
    rows = operations_audit.snapshot()
    assert len(rows) == 200 and rows[0]["count"] == 209 and rows[-1]["count"] == 10
    assert rows[0]["role"] == "owner" and len(rows[0]["actor"]) == 16
    assert "secret" not in json.dumps(rows)
    rows[0]["summary"] = "Overwritten"
    assert operations_audit.snapshot()[0]["summary"] == "Bulk queue edit committed"


def test_dockerfile_installs_tini_and_launches_existing_command():
    runtime = Path("Dockerfile").read_text().split("FROM fedora:42\n", 1)[1]
    assert "        tini \\\n" in runtime
    assert 'ENTRYPOINT ["/usr/bin/tini", "--"]\nCMD ["bash", "run.sh"]' in runtime


async def test_restore_retains_excluded_rss_and_workflow_collisions(transfer_state, monkeypatch):
    private_feed = {
        **_bot.rss_dict["Portable"],
        "link": "https://feeds.example.org/private?access=private-fixture",
        "last_title": "Existing cursor",
    }
    _bot.rss_dict["Private"] = private_feed
    monkeypatch.setenv("SESSION_STRING", "local-session-fixture")
    _bot.workflow_profiles["private"] = {"filename_template": "local-session-fixture"}
    proposal, _ = await config_backup.export_config()
    assert "Private" not in proposal["rss_rules"] and "private" not in proposal["workflow_profiles"]
    proposal["rss_rules"]["Private"] = proposal["rss_rules"]["Portable"].copy()
    proposal["workflow_profiles"]["private"] = {"filename_template": "{title}"}
    review = await config_backup.restore_config(proposal)
    assert ["rss_rules", "Private"] in review["diff"]["unchanged"]
    assert ["workflow_profiles", "private"] in review["diff"]["unchanged"]
    assert not review["diff"]["added"]
    assert "local-session-fixture" not in json.dumps(review)
    applied = await config_backup.restore_config(proposal, review["review"])
    assert applied["applied"]
    assert _bot.rss_dict["Private"] == private_feed
    assert _bot.workflow_profiles["private"] == {"filename_template": "local-session-fixture"}
    db_utils.save2db2.assert_not_awaited()
