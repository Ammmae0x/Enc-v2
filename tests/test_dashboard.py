import gzip
import json
import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import web as dashboard
from bot.config import _bot, conf
from bot.utils import db_utils, log_utils, os_utils, preset_utils
from bot.web import api
from bot.web.server import COOKIE, create_app
from bot.workers.auto import transcode
from bot.workers.handlers import settings
from tests.dashboard_client import dashboard_post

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
        "/api/history/export",
    ]:
        response = await client.get(path)
        assert response.status == 401
        assert SECRET not in await response.text()
    assert (await dashboard_post(client, "/api/queue/pause", json={})).status == 401
    assert SECRET not in await (await client.get("/login")).text()
    reply = await dashboard_post(client, "/login", json={"token": SECRET})
    cookie = reply.cookies[COOKIE]
    assert (
        cookie["httponly"] and cookie["samesite"] == "Strict" and cookie.value != SECRET
    )
    assert (await client.get("/")).status == 200
    assert (await client.post("/api/queue/pause", json={})).status == 403
    assert (
        await dashboard_post(client, "/logout", headers={"X-Enc-Dashboard": "1"})
    ).status == 200
    assert (await client.get("/")).status == 401


async def test_login_limit(client):
    for _ in range(5):
        assert (await dashboard_post(client, "/login", json={"token": "bad"})).status == 401
    assert (await dashboard_post(client, "/login", json={"token": "bad"})).status == 429


async def test_login_origin_reverse_proxy(client, monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    assert (
        await dashboard_post(client,
            "/login",
            json={"token": SECRET},
            headers={"Origin": "https://evil.example"},
        )
    ).status == 403
    assert (
        await dashboard_post(client,
            "/login",
            json={"token": SECRET},
            headers={
                "X-Forwarded-Host": "dash.up.railway.app, internal.proxy:8080",
                "Origin": "https://internal.proxy:8080",
            },
        )
    ).status == 403

    form_reply = await dashboard_post(client,
        "/login",
        data={"token": SECRET},
        headers={
            "Host": "dash.up.railway.app",
            "Origin": "https://dash.up.railway.app",
        },
        allow_redirects=False,
    )
    assert form_reply.status == 303
    assert form_reply.headers["Location"] == "/"
    assert COOKIE in form_reply.cookies

    forwarded_reply = await dashboard_post(client,
        "/login",
        json={"token": SECRET},
        headers={
            "X-Forwarded-Host": "dash.up.railway.app, internal.proxy:8080",
            "Origin": "https://dash.up.railway.app",
        },
    )
    assert forwarded_reply.status == 200
    assert (
        await dashboard_post(client,
            "/logout",
            headers={
                "X-Forwarded-Host": "dash.up.railway.app",
                "Origin": "https://evil.example",
                "X-Enc-Dashboard": "1",
            },
        )
    ).status == 403
    assert (
        await dashboard_post(client,
            "/logout",
            headers={
                "X-Forwarded-Host": "dash.up.railway.app",
                "Origin": "https://dash.up.railway.app",
                "X-Enc-Dashboard": "1",
            },
        )
    ).status == 200


async def test_same_origin_login_and_null_api_rejected(client):
    reply = await dashboard_post(client,
        "/login",
        data={"token": SECRET},
        headers={},
        allow_redirects=False,
    )
    assert reply.status == 303
    assert reply.headers["Location"] == "/"
    assert "Set-Cookie" in reply.headers
    assert COOKIE in reply.cookies

    api_reply = await dashboard_post(client,
        "/api/queue/pause",
        json={},
        headers={"Origin": "null", "X-Enc-Dashboard": "1"},
    )
    assert api_reply.status == 403
    assert not _bot.paused

    logout_reply = await dashboard_post(client,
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

    assert (await dashboard_post(client, "/login", json={"token": SECRET})).status == 200
    authed_root = await client.get(
        "/", headers=browser_headers, allow_redirects=False
    )
    assert authed_root.status == 200


async def test_queue(client, monkeypatch):
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    _bot.queue.update({(1, i): [str(i), (1, None), []] for i in range(3)})

    async def change(action, body=None):
        return (
            await dashboard_post(client, "/api/queue/" + action, headers=AUTH, json=body or {})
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


async def test_queue_distinguishes_protection_from_worker_stage(client, monkeypatch):
    qids = [(1, i) for i in range(5)]
    _bot.queue.update({qid: [str(i), (1, None), []] for i, qid in enumerate(qids)})
    monkeypatch.setattr(api.einfo, "queue_id", qids[1])
    running = SimpleNamespace(job=SimpleNamespace(queue_id=qids[1]), stage="download")
    monkeypatch.setattr(api.job_control, "active", running)
    monkeypatch.setattr(api.upload_pipeline, "_active_ctx", SimpleNamespace(queue_id=qids[2]))
    monkeypatch.setattr(api.upload_pipeline, "_in_flight_qids", {qids[2], qids[3]})

    async def states():
        result = await (await client.get("/api/queue", headers=AUTH)).json()
        return [(item["active"], item["stage"]) for item in result["items"]]

    assert await states() == [
        (True, "reserved"), (True, "download"), (True, "delivery"),
        (True, "delivery_pending"), (False, "queued"),
    ]
    running.stage = "encode"
    assert (await states())[1] == (True, "encode")
    monkeypatch.setattr(api.job_control, "active", None)
    assert (await states())[1] == (True, "reserved")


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
            await dashboard_post(client, "/api/settings" + route, headers=AUTH, json=obj)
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
    assert (await dashboard_post(client, path, headers=AUTH, json=body)).status == 200
    assert (qid in _bot.queue) == (action == "replay")
    assert (await dashboard_post(client, path, headers=AUTH, json=body)).status == 409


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
        assert "token" not in dashboard.owner_status().lower()
        event = SimpleNamespace(
            sender_id=123456789, chat_id=-100, is_private=False, reply=AsyncMock()
        )
        await settings.settings_cmd(event, "web")
        assert "/web" not in event.reply.await_args.args[0]
        event.chat_id = event.sender_id
        event.is_private = True
        await settings.settings_cmd(event, "web")
        assert "/web" in event.reply.await_args.args[0]
    finally:
        await dashboard.stop_dashboard()
        await dashboard.stop_dashboard()
    assert not runner.sites and dashboard._runner is None
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        sock.listen()
        monkeypatch.setattr(conf, "WEB_DASHBOARD_PORT", sock.getsockname()[1])
        await dashboard.start_dashboard()
        assert dashboard._runner is None


async def test_queue_move_preset_and_clear_idle(client, monkeypatch):
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    _bot.queue.update({(1, i): [f"ep{i}.mkv", (1, None), []] for i in range(4)})

    async def qsnap():
        return await (await client.get("/api/queue", headers=AUTH)).json()

    snap = await qsnap()
    assert snap["items"][0]["active"] is True
    assert snap["items"][0]["position"] == 1
    assert "fast720" in snap["presets"]

    # Protected slot 0 cannot move or change preset
    assert (
        await dashboard_post(client,
            "/api/queue/move",
            headers=AUTH,
            json={"id": snap["items"][0]["id"], "direction": "down", "revision": snap["revision"]},
        )
    ).status == 409
    # Slot 1 cannot move up above protected slot 0
    assert (
        await dashboard_post(client,
            "/api/queue/move",
            headers=AUTH,
            json={"id": snap["items"][1]["id"], "direction": "up", "revision": snap["revision"]},
        )
    ).status == 409
    # Invalid direction returns 400
    assert (
        await dashboard_post(client,
            "/api/queue/move",
            headers=AUTH,
            json={"id": snap["items"][1]["id"], "direction": "sideways", "revision": snap["revision"]},
        )
    ).status == 400

    # Move slot 1 down -> swaps (1, 1) and (1, 2)
    assert (
        await dashboard_post(client,
            "/api/queue/move",
            headers=AUTH,
            json={"id": snap["items"][1]["id"], "direction": "down", "revision": snap["revision"]},
        )
    ).status == 200
    assert list(_bot.queue) == [(1, 0), (1, 2), (1, 1), (1, 3)]

    # Stale revision fails with 409
    assert (
        await dashboard_post(client,
            "/api/queue/preset",
            headers=AUTH,
            json={"id": snap["items"][1]["id"], "preset": "fast720", "revision": snap["revision"]},
        )
    ).status == 409

    # Assign and clear preset on idle item
    snap = await qsnap()
    target_id = snap["items"][1]["id"]
    assert (
        await dashboard_post(client,
            "/api/queue/preset",
            headers=AUTH,
            json={"id": target_id, "preset": "nonexistent_preset", "revision": snap["revision"]},
        )
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/queue/preset",
            headers=AUTH,
            json={"id": target_id, "preset": "fast720", "revision": snap["revision"]},
        )
    ).status == 200
    assert _bot.queue_meta[(1, 2)]["preset"] == "fast720"

    snap = await qsnap()
    assert (
        await dashboard_post(client,
            "/api/queue/preset",
            headers=AUTH,
            json={"id": target_id, "preset": "", "revision": snap["revision"]},
        )
    ).status == 200
    assert "preset" not in (_bot.queue_meta.get((1, 2)) or {})

    # Clear idle queue requires confirm and valid revision, preserves active slot 0
    snap = await qsnap()
    assert (
        await dashboard_post(client,
            "/api/queue/clear_idle",
            headers=AUTH,
            json={"revision": snap["revision"]},
        )
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/queue/clear_idle",
            headers=AUTH,
            json={"revision": snap["revision"] - 1, "confirm": True},
        )
    ).status == 409
    res = await dashboard_post(client,
        "/api/queue/clear_idle",
        headers=AUTH,
        json={"revision": snap["revision"], "confirm": True},
    )
    assert res.status == 200
    assert (await res.json())["removed"] == 3
    assert list(_bot.queue) == [(1, 0)]


async def test_autorules_endpoints(client):
    assert (await client.get("/api/autorules")).status == 401
    empty = await (await client.get("/api/autorules", headers=AUTH)).json()
    assert empty["total"] == 0 and empty["items"] == []

    bad = await dashboard_post(client,
        "/api/autorules/add",
        headers=AUTH,
        json={"spec": "invalid rule with no arrow"},
    )
    assert bad.status == 400
    assert "error" in await bad.json()

    r1 = await dashboard_post(client,
        "/api/autorules/add",
        headers=AUTH,
        json={"spec": "re:1080p -> preset=fast720"},
    )
    assert r1.status == 200
    assert (await r1.json())["needs_probe"] is False

    r2 = await dashboard_post(client,
        "/api/autorules/add",
        headers=AUTH,
        json={"spec": "category=anime -> preset=hevc720_railway"},
    )
    assert r2.status == 200
    assert (await r2.json())["needs_probe"] is True

    listing = await (await client.get("/api/autorules", headers=AUTH)).json()
    assert listing["total"] == 2
    assert listing["items"][0]["index"] == 1
    assert listing["items"][1]["needs_probe"] is True

    assert (
        await dashboard_post(client, "/api/autorules/delete", headers=AUTH, json={"index": 1})
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/autorules/delete",
            headers=AUTH,
            json={"index": 99, "confirm": True},
        )
    ).status == 404
    assert (
        await dashboard_post(client,
            "/api/autorules/delete",
            headers=AUTH,
            json={"index": 1, "revision": listing["revision"], "confirm": True},
        )
    ).status == 200
    assert (
        await dashboard_post(client,
            "/api/autorules/delete", headers=AUTH,
            json={"index": 1, "revision": listing["revision"], "confirm": True},
        )
    ).status == 409
    after = await (await client.get("/api/autorules", headers=AUTH)).json()
    assert after["total"] == 1 and "anime" in after["items"][0]["summary"]


async def test_presets_studio_endpoints(client, monkeypatch, tmp_path):
    monkeypatch.setattr(preset_utils, "ffmpeg_file", str(tmp_path / "ffmpeg.txt"))
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))

    snap = await (await client.get("/api/presets", headers=AUTH)).json()
    assert "active" in snap and "catalog" in snap
    assert any(p["name"] == "fast720" for p in snap["catalog"])

    # Activate built-in preset
    act = await dashboard_post(client,
        "/api/presets/activate", headers=AUTH, json={"name": "fast720"}
    )
    assert act.status == 200
    assert (tmp_path / "ffmpeg.txt").is_file()
    assert (
        await dashboard_post(client,
            "/api/presets/activate", headers=AUTH, json={"name": "does_not_exist"}
        )
    ).status == 404

    # Save preset fails when FFmpeg dry-run validation rejects template
    monkeypatch.setattr(
        preset_utils,
        "validate_ffmpeg_template",
        AsyncMock(return_value=(False, 0.1, "Unknown encoder 'badcodec'")),
    )
    bad_save = await dashboard_post(client,
        "/api/presets/save",
        headers=AUTH,
        json={"name": "my_custom", "command": 'ffmpeg -i "{}" -c:v badcodec "{}"'},
    )
    assert bad_save.status == 400
    assert "badcodec" in (await bad_save.json())["error"]

    # Save preset succeeds when validator passes
    monkeypatch.setattr(
        preset_utils,
        "validate_ffmpeg_template",
        AsyncMock(return_value=(True, 0.2, "Validated in 0.20s")),
    )
    ok_save = await dashboard_post(client,
        "/api/presets/save",
        headers=AUTH,
        json={
            "name": "my_custom",
            "command": 'ffmpeg -i "{}" -c:v libx265 -crf 26 "{}" -y',
            "description": "Custom HEVC",
        },
    )
    assert ok_save.status == 200
    updated = await (await client.get("/api/presets", headers=AUTH)).json()
    assert "my_custom" in updated["presets"]

    # Delete requires confirm=True
    assert (
        await dashboard_post(client,
            "/api/presets/delete", headers=AUTH, json={"name": "my_custom"}
        )
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/presets/delete",
            headers=AUTH,
            json={"name": "my_custom", "confirm": True},
        )
    ).status == 200
    assert (
        await dashboard_post(client,
            "/api/presets/delete",
            headers=AUTH,
            json={"name": "my_custom", "confirm": True},
        )
    ).status == 404


@pytest.mark.parametrize("after_midnight", [False, True])
async def test_history_filters_sorting_and_analytics(client, monkeypatch, after_midnight):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from bot.web import ops

    cairo = ZoneInfo("Africa/Cairo")
    fixed = (datetime(2026, 12, 22, 0, 1, 30, tzinfo=cairo) if after_midnight
             else datetime(2026, 12, 22, 12, tzinfo=cairo))

    class HistoryClock(datetime):
        @classmethod
        def now(cls, tz):
            return fixed.astimezone(tz)

    monkeypatch.setattr(ops, "datetime", HistoryClock)
    monkeypatch.setattr(ops, "get_display_tz", lambda: cairo)
    now = fixed.timestamp()
    records = [
        {
            "name": "Anime EP01.mkv",
            "preset": "hevc720_railway",
            "codec": "libx265",
            "category": "anime",
            "input_bytes": 1_000_000_000,
            "output_bytes": 400_000_000,
            "saved_pct": 60.0,
            "ssim": 0.96,
            "timestamp": now - 120,
            "remuxed": False,
            "fallback": False,
        },
        {
            "name": "Movie 1080p.mkv",
            "preset": "fast720",
            "codec": "libx264",
            "category": "movie",
            "input_bytes": 3_000_000_000,
            "output_bytes": 2_100_000_000,
            "saved_pct": 30.0,
            "ssim": 0.99,
            "timestamp": now - 60,
            "remuxed": True,
            "fallback": True,
        },
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": records})

    all_data = await (await client.get("/api/history", headers=AUTH)).json()
    assert all_data["total"] == 2
    assert len(all_data["daily"]) == 14
    assert all_data["daily"][-1]["jobs"] == (1 if after_midnight else 2)
    assert all_data["daily"][-1]["saved_gb"] == pytest.approx(0.9 if after_midnight else 1.5)
    assert all_data["daily"][-2]["jobs"] == (1 if after_midnight else 0)
    assert all_data["daily"][-2]["saved_gb"] == pytest.approx(0.6 if after_midnight else 0.0)
    assert all_data["summary"]["total_jobs"] == 2
    assert all_data["summary"]["remux_count"] == 1
    assert all_data["summary"]["fallback_count"] == 1
    assert all_data["summary"]["avg_ssim"] == pytest.approx(0.975, abs=0.001)
    assert set(all_data["facets"]["presets"]) == {"fast720", "hevc720_railway"}
    assert set(all_data["facets"]["codecs"]) == {"libx264", "libx265"}
    assert set(all_data["facets"]["categories"]) == {"anime", "movie"}

    filtered = await (
        await client.get(
            "/api/history?preset=hevc720_railway&codec=libx265&category=anime",
            headers=AUTH,
        )
    ).json()
    assert filtered["total"] == 1
    assert filtered["items"][0]["name"] == "Anime EP01.mkv"

    by_saved = await (
        await client.get("/api/history?sort=saved_pct", headers=AUTH)
    ).json()
    assert by_saved["items"][0]["name"] == "Anime EP01.mkv"

    by_size = await (await client.get("/api/history?sort=size", headers=AUTH)).json()
    assert by_size["items"][0]["name"] == "Movie 1080p.mkv"

    by_ssim = await (await client.get("/api/history?sort=ssim", headers=AUTH)).json()
    assert by_ssim["items"][0]["name"] == "Movie 1080p.mkv"


async def test_quarantine_bulk_actions(client, monkeypatch):
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    for idx in (10, 11):
        job = [f"bad{idx}.mkv", (2, None), ("v", "f", ("tg", "None"), None, (True, None))]
        transcode._record_failed_job(
            (2, idx), f"bad{idx}", "invalid data found when processing input", job_val=job, err_type="INPUT_INVALID"
        )
    q = await (await client.get("/api/quarantine", headers=AUTH)).json()
    assert len(q["items"]) == 2
    assert q["items"][0]["error_group"] == "Corrupt"
    assert "invalid data" in q["items"][0]["error_message"]
    assert "job_entry" not in q["items"][0]

    assert (
        await dashboard_post(client,
            "/api/quarantine/replay_all", headers=AUTH, json={"revision": q["revision"]}
        )
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/quarantine/replay_all",
            headers=AUTH,
            json={"revision": "stale", "confirm": True},
        )
    ).status == 409
    assert (
        await dashboard_post(client,
            "/api/quarantine/replay_all",
            headers=AUTH,
            json={"revision": q["revision"], "confirm": True},
        )
    ).status == 200
    assert (2, 10) in _bot.queue and (2, 11) in _bot.queue

    # Re-quarantine one job and test clear_all
    job = ["bad12.mkv", (2, None), ("v", "f", ("tg", "None"), None, (True, None))]
    transcode._record_failed_job(
        (2, 12), "bad12", "corrupt moov atom", job_val=job, err_type="INPUT_INVALID"
    )
    q2 = await (await client.get("/api/quarantine", headers=AUTH)).json()
    assert (
        await dashboard_post(client,
            "/api/quarantine/clear_all",
            headers=AUTH,
            json={"revision": q2["revision"], "confirm": True},
        )
    ).status == 200
    q3 = await (await client.get("/api/quarantine", headers=AUTH)).json()
    assert q3["items"] == []


async def test_ops_logs_cleanup_and_backup_download(client, monkeypatch):
    assert (await client.get("/api/ops")).status == 401
    assert (await client.get("/api/backup/download")).status == 401

    log_utils.clear_error_ring()
    logging.getLogger("test.dashboard.ops").warning("Synthetic warning for ring test")

    ops_snap = await (await client.get("/api/ops", headers=AUTH)).json()
    assert ops_snap["error_count"] >= 1
    assert any("Synthetic warning" in e["message"] for e in ops_snap["errors"])
    assert ops_snap["uptime_seconds"] >= 0

    assert (
        await dashboard_post(client, "/api/ops/clear_errors", headers=AUTH, json={})
    ).status == 200
    after_clear = await (await client.get("/api/ops", headers=AUTH)).json()
    assert after_clear["error_count"] == 0 and after_clear["errors"] == []

    monkeypatch.setattr(
        os_utils, "clean_inactive_workspace_dirs", lambda **kw: (2, 2 * 1048576)
    )
    monkeypatch.setattr(
        os_utils, "cleanup_safe_temp_files", lambda age=3600.0: (1, 1048576)
    )
    clean_res = await dashboard_post(client, "/api/ops/cleanup", headers=AUTH, json={})
    assert clean_res.status == 200
    clean_body = await clean_res.json()
    assert clean_body["files_removed"] == 3
    assert clean_body["reclaimed_mb"] == pytest.approx(3.0, abs=0.01)

    dl = await client.get("/api/backup/download", headers=AUTH)
    assert dl.status == 200
    assert dl.content_type == "application/gzip"
    disp = dl.headers.get("Content-Disposition", "")
    assert disp.startswith('attachment; filename="enc-v2-backup-')
    assert disp.endswith('.json.gz"')
    raw_bytes = await dl.read()
    parsed = json.loads(gzip.decompress(raw_bytes).decode("utf-8"))
    assert parsed["schema"] == "enc_v2_backup"
    assert "queue" in parsed and "settings" in parsed


async def test_csrf_origin_null_rejected_on_new_post_routes(client):
    login_res = await dashboard_post(client,
        "/login",
        data={"token": SECRET},
        headers={},
        allow_redirects=False,
    )
    assert login_res.status == 303 and COOKIE in login_res.cookies

    for path in (
        "/api/queue/move",
        "/api/queue/preset",
        "/api/queue/clear_idle",
        "/api/presets/activate",
        "/api/presets/save",
        "/api/presets/delete",
        "/api/autorules/add",
        "/api/autorules/delete",
        "/api/quarantine/replay_all",
        "/api/quarantine/clear_all",
        "/api/ops/clear_errors",
        "/api/ops/cleanup",
    ):
        r_null = await dashboard_post(client,
            path,
            json={},
            headers={"Origin": "null", "X-Enc-Dashboard": "1"},
        )
        assert r_null.status == 403, f"Expected 403 for Origin: null on {path}"
        r_no_hdr = await client.post(path, json={})
        assert r_no_hdr.status == 403, f"Expected 403 for missing X-Enc-Dashboard on {path}"


async def test_public_login_assets_and_strict_csp(client):
    for asset in ("/login", "/login.css", "/login.js"):
        res = await client.get(asset)
        assert res.status == 200
        csp = res.headers.get("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    reply = await dashboard_post(client,
        "/login",
        data={"token": SECRET},
        headers={"Accept": "application/json"},
    )
    assert reply.status == 200
    assert await reply.json() == {"ok": True}
    assert COOKIE in reply.cookies


