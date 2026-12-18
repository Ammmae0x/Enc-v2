"""Stage 3 tests: Direct URL enqueue (SSRF + CSRF + queue schema) and Full RSS Manager."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot, conf
from bot.utils import db_utils, rss_utils
from bot.web import api, intake
from bot.web.server import COOKIE, create_app

SECRET = "stage3-dashboard-secret-token"
AUTH = {"Authorization": "Bearer " + SECRET}


@pytest.fixture
async def client():
    async with TestClient(TestServer(create_app(SECRET))) as c:
        yield c


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "not-a-url",
        "file:///etc/passwd",
        "ftp://cdn.example.com/movie.mkv",
        "javascript:alert(1)",
        "http://localhost/video.mkv",
        "http://sub.localhost:8080/video.mkv",
        "http://127.0.0.1/video.mkv",
        "http://127.1/video.mkv",
        "http://2130706433/video.mkv",
        "http://[::1]/video.mkv",
        "http://[::ffff:127.0.0.1]/video.mkv",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/video.mkv",
        "http://172.16.0.10/video.mkv",
        "http://192.168.1.25/video.mkv",
        "http://100.64.0.1/video.mkv",
        "http://0.0.0.0/video.mkv",
        "http://redis:6379/dump.rdb",
        "http://printer.local/file.mkv",
        "http://metadata.google.internal/computeMetadata/v1/",
    ],
)
async def test_enqueue_rejects_ssrf_and_invalid_urls(client, monkeypatch, bad_url):
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    res = await client.post("/api/queue/enqueue", headers=AUTH, json={"url": bad_url})
    assert res.status == 400
    assert "error" in await res.json()
    assert len(_bot.queue) == 0


async def test_enqueue_direct_url_schema_preset_rename_and_validation(client, monkeypatch):
    save_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(api, "save2db", save_mock)

    # Unauthenticated returns 401
    assert (
        await client.post(
            "/api/queue/enqueue", json={"url": "https://cdn.example.com/ep01.mkv"}
        )
    ).status == 401

    # Invalid preset -> 400
    assert (
        await client.post(
            "/api/queue/enqueue",
            headers=AUTH,
            json={"url": "https://cdn.example.com/ep01.mkv", "preset": "nonexistent_x"},
        )
    ).status == 400

    # Path traversal in rename -> 400
    for bad_name in ("../escape.mkv", "dir/file.mkv", "dir\\file.mkv", "a..b.mkv"):
        res = await client.post(
            "/api/queue/enqueue",
            headers=AUTH,
            json={"url": "https://cdn.example.com/ep01.mkv", "rename": bad_name},
        )
        assert res.status == 400

    # Valid enqueue with preset + rename
    res = await client.post(
        "/api/queue/enqueue",
        headers=AUTH,
        json={
            "url": "https://cdn.example.com/media/raw_clip.mp4",
            "preset": "fast720",
            "rename": "Episode_01.mkv",
        },
    )
    assert res.status == 200
    body = await res.json()
    assert body["ok"] is True
    assert body["name"] == "Episode_01.mkv"
    assert body["preset"] == "fast720"
    assert body["revision"] == _bot.queue_version
    assert save_mock.await_count == 1

    # Verify exact direct-URL tuple structure expected by transcode.py / queue_enqueue.py
    assert len(_bot.queue) == 1
    qid, entry = next(iter(_bot.queue.items()))
    assert isinstance(qid, tuple) and str(qid[1]).startswith("web_")
    name, u_msg, v_f = entry
    assert name == "Episode_01.mkv"
    assert u_msg[1] is None
    _v, _f, dl_mode, force_name, au = v_f
    assert dl_mode == ("aria2", "None")
    assert force_name == "Episode_01.mkv"
    assert au == (True, "https://cdn.example.com/media/raw_clip.mp4")
    assert _bot.queue_meta[qid]["preset"] == "fast720"
    assert _bot.queue_meta[qid]["source"] == "web"

    # Enqueue a second URL without rename -> filename derived from URL path
    res2 = await client.post(
        "/api/queue/enqueue",
        headers=AUTH,
        json={"url": "https://cdn.example.com/shows/My%20Video.mp4"},
    )
    assert res2.status == 200
    body2 = await res2.json()
    assert body2["name"] == "My Video.mp4"
    qsnap = await (await client.get("/api/queue", headers=AUTH)).json()
    assert len(qsnap["items"]) == 2
    assert qsnap["revision"] == body2["revision"]


async def test_rss_manager_crud_toggle_ssrf_and_check(client, monkeypatch):
    save_rss = AsyncMock(return_value=True)
    monkeypatch.setattr(_bot, "rss_dict", {})
    monkeypatch.setattr(db_utils, "save2db2", save_rss)
    monkeypatch.setattr(intake, "_rss_check_task", None)

    assert (await client.get("/api/rss")).status == 401
    empty = await (await client.get("/api/rss", headers=AUTH)).json()
    assert empty["total"] == 0 and empty["items"] == []
    assert "fast720" in empty["presets"]

    # SSRF URL rejected on /api/rss/add
    for bad in ("http://127.0.0.1/rss.xml", "http://169.254.169.254/feed", "file:///etc/hosts"):
        r = await client.post(
            "/api/rss/add", headers=AUTH, json={"title": "BadFeed", "url": bad}
        )
        assert r.status == 400

    # Invalid command or preset rejected
    assert (
        await client.post(
            "/api/rss/add",
            headers=AUTH,
            json={"title": "BadCmd", "url": "https://feeds.example.com/rss", "command": "/rm -rf"},
        )
    ).status == 400
    assert (
        await client.post(
            "/api/rss/add",
            headers=AUTH,
            json={"title": "BadPre", "url": "https://feeds.example.com/rss", "preset": "nope_preset"},
        )
    ).status == 400

    # Add valid feed with preset + include/exclude filters
    add_res = await client.post(
        "/api/rss/add",
        headers=AUTH,
        json={
            "title": "Anime1080",
            "url": "https://feeds.example.com/anime.xml",
            "preset": "fast720",
            "inf": "1080p | HEVC or x265",
            "exf": "CAM | TS",
        },
    )
    assert add_res.status == 200
    add_body = await add_res.json()
    assert add_body["ok"] is True
    assert add_body["feed"]["command"] == "/l -pre fast720"
    assert add_body["feed"]["preset"] == "fast720"
    assert add_body["feed"]["paused"] is False
    assert _bot.rss_dict["Anime1080"]["inf"] == [["1080p"], ["HEVC", "x265"]]
    assert _bot.rss_dict["Anime1080"]["exf"] == [["CAM"], ["TS"]]
    assert save_rss.await_count == 1
    assert save_rss.await_args.args[1] == "rss"

    # Duplicate title -> 409
    assert (
        await client.post(
            "/api/rss/add",
            headers=AUTH,
            json={"title": "Anime1080", "url": "https://feeds.example.com/other.xml"},
        )
    ).status == 409

    # GET /api/rss lists the feed cleanly
    listed = await (await client.get("/api/rss", headers=AUTH)).json()
    assert listed["total"] == 1
    assert listed["items"][0]["title"] == "Anime1080"
    assert listed["items"][0]["inf"] == "1080p | HEVC or x265"

    # Toggle pause/resume
    t1 = await client.post("/api/rss/toggle", headers=AUTH, json={"title": "Anime1080"})
    assert t1.status == 200
    assert (await t1.json())["paused"] is True
    assert _bot.rss_dict["Anime1080"]["paused"] is True

    t2 = await client.post("/api/rss/toggle", headers=AUTH, json={"title": "Anime1080"})
    assert t2.status == 200
    assert (await t2.json())["paused"] is False

    assert (
        await client.post("/api/rss/toggle", headers=AUTH, json={"title": "Missing"})
    ).status == 404

    # Check feeds: requires RSS_CHAT when feeds exist
    monkeypatch.setattr(conf, "RSS_CHAT", 0)
    assert (
        await client.post("/api/rss/check", headers=AUTH, json={})
    ).status == 400

    # Configure RSS_CHAT and verify non-overlapping background poll
    monkeypatch.setattr(conf, "RSS_CHAT", -1001234567890)
    gate = asyncio.Event()
    started_ev = asyncio.Event()
    call_count = 0

    async def fake_rss_monitor():
        nonlocal call_count
        call_count += 1
        started_ev.set()
        await gate.wait()

    monkeypatch.setattr(rss_utils, "rss_monitor", fake_rss_monitor)

    c1 = await client.post("/api/rss/check", headers=AUTH, json={})
    assert c1.status == 200
    assert (await c1.json())["started"] is True
    await asyncio.wait_for(started_ev.wait(), timeout=2.0)

    # Second concurrent poll must NOT overlap
    c2 = await client.post("/api/rss/check", headers=AUTH, json={})
    assert c2.status == 200
    c2_body = await c2.json()
    assert c2_body["started"] is False and c2_body["running"] is True
    assert call_count == 1

    # Release and wait for background task cleanup
    gate.set()
    task = intake._rss_check_task
    if task is not None:
        await asyncio.wait_for(task, timeout=2.0)
    assert intake._rss_check_task is None

    # Delete requires confirm=True
    assert (
        await client.post("/api/rss/delete", headers=AUTH, json={"title": "Anime1080"})
    ).status == 400
    assert (
        await client.post(
            "/api/rss/delete", headers=AUTH, json={"title": "Missing", "confirm": True}
        )
    ).status == 404
    d_res = await client.post(
        "/api/rss/delete", headers=AUTH, json={"title": "Anime1080", "confirm": True}
    )
    assert d_res.status == 200
    assert "Anime1080" not in _bot.rss_dict


async def test_stage3_csrf_enforcement(client):
    login_res = await client.post(
        "/login",
        data={"token": SECRET},
        headers={"Origin": "null"},
        allow_redirects=False,
    )
    assert login_res.status == 303 and COOKIE in login_res.cookies

    for path in (
        "/api/queue/enqueue",
        "/api/rss/add",
        "/api/rss/delete",
        "/api/rss/toggle",
        "/api/rss/check",
    ):
        r_null = await client.post(
            path,
            json={},
            headers={"Origin": "null", "X-Enc-Dashboard": "1"},
        )
        assert r_null.status == 403, f"Expected 403 for Origin: null on {path}"
        r_no_hdr = await client.post(path, json={})
        assert r_no_hdr.status == 403, f"Expected 403 for missing header on {path}"
