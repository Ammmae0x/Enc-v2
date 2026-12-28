"""Stage 3 tests: Direct URL enqueue (SSRF + CSRF + queue schema) and Full RSS Manager."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot, conf
from bot.utils import backup_utils, db_utils, rss_utils
from bot.utils.bot_utils import Qbit_c
from bot.web import api, intake
from bot.web.server import COOKIE, create_app
from bot.workers.handlers import queue as queue_handler
from tests.dashboard_client import dashboard_post

SECRET = "stage3-dashboard-secret-token"
AUTH = {"Authorization": "Bearer " + SECRET}


@pytest.fixture
async def client(monkeypatch):
    import socket

    loop = asyncio.get_running_loop()
    orig_getaddrinfo = loop.getaddrinfo

    async def _fake_getaddrinfo(host, port, *args, **kwargs):
        if str(host).endswith("example.com") or str(host).endswith("example.org"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]
        return await orig_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo)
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
    res = await dashboard_post(client, "/api/queue/enqueue", headers=AUTH, json={"url": bad_url})
    assert res.status == 400
    assert "error" in await res.json()
    assert len(_bot.queue) == 0


async def test_enqueue_direct_url_schema_preset_rename_and_validation(client, monkeypatch):
    save_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(api, "save2db", save_mock)

    # Unauthenticated returns 401
    assert (
        await dashboard_post(client,
            "/api/queue/enqueue", json={"url": "https://cdn.example.com/ep01.mkv"}
        )
    ).status == 401

    # Invalid preset -> 400
    assert (
        await dashboard_post(client,
            "/api/queue/enqueue",
            headers=AUTH,
            json={"url": "https://cdn.example.com/ep01.mkv", "preset": "nonexistent_x"},
        )
    ).status == 400

    # Path traversal in rename -> 400
    for bad_name in ("../escape.mkv", "dir/file.mkv", "dir\\file.mkv", "a..b.mkv"):
        res = await dashboard_post(client,
            "/api/queue/enqueue",
            headers=AUTH,
            json={"url": "https://cdn.example.com/ep01.mkv", "rename": bad_name},
        )
        assert res.status == 400

    # Valid enqueue with preset + rename
    res = await dashboard_post(client,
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
    res2 = await dashboard_post(client,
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
        r = await dashboard_post(client,
            "/api/rss/add", headers=AUTH, json={"title": "BadFeed", "url": bad}
        )
        assert r.status == 400

    # Invalid command or preset rejected
    assert (
        await dashboard_post(client,
            "/api/rss/add",
            headers=AUTH,
            json={"title": "BadCmd", "url": "https://feeds.example.com/rss", "command": "/rm -rf"},
        )
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/rss/add",
            headers=AUTH,
            json={"title": "BadPre", "url": "https://feeds.example.com/rss", "preset": "nope_preset"},
        )
    ).status == 400

    # Add valid feed with preset + include/exclude filters
    add_res = await dashboard_post(client,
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
        await dashboard_post(client,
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
    t1 = await dashboard_post(client, "/api/rss/toggle", headers=AUTH, json={"title": "Anime1080"})
    assert t1.status == 200
    assert (await t1.json())["paused"] is True
    assert _bot.rss_dict["Anime1080"]["paused"] is True

    t2 = await dashboard_post(client, "/api/rss/toggle", headers=AUTH, json={"title": "Anime1080"})
    assert t2.status == 200
    assert (await t2.json())["paused"] is False

    assert (
        await dashboard_post(client, "/api/rss/toggle", headers=AUTH, json={"title": "Missing"})
    ).status == 404

    # Check feeds: requires RSS_CHAT when feeds exist
    monkeypatch.setattr(conf, "RSS_CHAT", 0)
    assert (
        await dashboard_post(client, "/api/rss/check", headers=AUTH, json={})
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

    c1 = await dashboard_post(client, "/api/rss/check", headers=AUTH, json={})
    assert c1.status == 200
    assert (await c1.json())["started"] is True
    await asyncio.wait_for(started_ev.wait(), timeout=2.0)

    # Second concurrent poll must NOT overlap
    c2 = await dashboard_post(client, "/api/rss/check", headers=AUTH, json={})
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
        await dashboard_post(client, "/api/rss/delete", headers=AUTH, json={"title": "Anime1080"})
    ).status == 400
    assert (
        await dashboard_post(client,
            "/api/rss/delete", headers=AUTH, json={"title": "Missing", "confirm": True}
        )
    ).status == 404
    d_res = await dashboard_post(client,
        "/api/rss/delete", headers=AUTH, json={"title": "Anime1080", "confirm": True}
    )
    assert d_res.status == 200
    assert "Anime1080" not in _bot.rss_dict


async def test_stage3_csrf_enforcement(client):
    login_res = await dashboard_post(client,
        "/login",
        data={"token": SECRET},
        headers={},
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
        r_null = await dashboard_post(client,
            path,
            json={},
            headers={"Origin": "null", "X-Enc-Dashboard": "1"},
        )
        assert r_null.status == 403, f"Expected 403 for Origin: null on {path}"
        r_no_hdr = await client.post(path, json={})
        assert r_no_hdr.status == 403, f"Expected 403 for missing header on {path}"


async def test_enqueue_url_rolls_back_on_save2db_failure_and_allows_clean_retry(
    client, monkeypatch
):
    payload = {
        "url": "https://cdn.example.com/media/ep01.mkv",
        "preset": "fast720",
        "rename": "Ep01.mkv",
    }

    # 1. save2db returns False -> 503 and zero ghost job in memory
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=False))
    ver_before = _bot.queue_version
    res_fail = await dashboard_post(client, "/api/queue/enqueue", headers=AUTH, json=payload)
    assert res_fail.status == 503
    assert len(_bot.queue) == 0
    assert len(_bot.queue_meta) == 0
    assert _bot.queue_version > ver_before

    # 2. save2db raises -> 503 and still clean
    monkeypatch.setattr(
        api, "save2db", AsyncMock(side_effect=RuntimeError("sqlite locked"))
    )
    res_err = await dashboard_post(client, "/api/queue/enqueue", headers=AUTH, json=payload)
    assert res_err.status == 503
    assert len(_bot.queue) == 0
    assert len(_bot.queue_meta) == 0

    # 3. Retry once DB recovers -> 200 with exactly 1 job (no duplicate)
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    res_ok = await dashboard_post(client, "/api/queue/enqueue", headers=AUTH, json=payload)
    assert res_ok.status == 200
    assert len(_bot.queue) == 1
    assert len(_bot.queue_meta) == 1


async def test_rss_actions_roll_back_on_save2db_failure(client, monkeypatch):
    monkeypatch.setattr(_bot, "rss_dict", {})
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=False))

    # Add fails -> 503 and feed rolled back out of _bot.rss_dict
    r_add = await dashboard_post(client,
        "/api/rss/add",
        headers=AUTH,
        json={"title": "RollbackFeed", "url": "https://feeds.example.com/rss.xml"},
    )
    assert r_add.status == 503
    assert "RollbackFeed" not in _bot.rss_dict

    # Seed existing feed, then verify toggle & delete roll back on save failure
    orig_entry = {
        "link": "https://feeds.example.com/keep.xml",
        "last_feed": "",
        "last_title": "",
        "chat": [None],
        "command": "/l",
        "direct": True,
        "inf": [],
        "exf": [],
        "paused": False,
    }
    _bot.rss_dict["KeepFeed"] = dict(orig_entry)

    r_toggle = await dashboard_post(client,
        "/api/rss/toggle", headers=AUTH, json={"title": "KeepFeed", "paused": True}
    )
    assert r_toggle.status == 503
    assert _bot.rss_dict["KeepFeed"]["paused"] is False

    r_del = await dashboard_post(client,
        "/api/rss/delete", headers=AUTH, json={"title": "KeepFeed", "confirm": True}
    )
    assert r_del.status == 503
    assert _bot.rss_dict["KeepFeed"] == orig_entry


async def test_restore_backup_payload_rolls_back_on_save2db_failure_and_qimport_surfaces_error(
    tmp_path, monkeypatch
):
    orig_qid = (-100500, 1)
    orig_entry = [
        "existing.mkv",
        (123, None),
        ("", "", ("tg", "None"), None, (True, None)),
    ]
    orig_meta = {"file_unique_id": "UID_EXISTING", "preset": "fast720"}
    orig_batch = [Qbit_c(count=1, flist=["orig.mkv"]), {0: 1}]

    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.queue[orig_qid] = orig_entry
    _bot.queue_meta[orig_qid] = dict(orig_meta)
    _bot.batch_queue[orig_qid] = orig_batch

    inc_payload = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {
                "queue_id": [-100500, 2],
                "queue_id_is_tuple": True,
                "entry": [
                    "imported.mkv",
                    [123, None],
                    ["", "", ["tg", "None"], None, [True, None]],
                ],
                "meta": {"file_unique_id": "UID_IMPORTED"},
            }
        ],
        "batch_queue": [
            {
                "queue_id": [-100500, 2],
                "queue_id_is_tuple": True,
                "name": "Batch2",
                "hash": "abc",
                "count": 1,
                "file_list": ["b2.mkv"],
                "selection": {"0": 1},
            }
        ],
    }

    # Case 1: save2db_queue_and_batches() returns False -> raises RuntimeError + full rollback
    atomic_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", atomic_mock)
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=False))
    ver_before = _bot.queue_version
    with pytest.raises(RuntimeError, match="unable to persist queue and batch queue state"):
        await backup_utils.restore_backup_payload(
            inc_payload,
            mode="replace",
            presets_path=str(tmp_path / "p.json"),
            autorules_path=str(tmp_path / "a.json"),
            settings_path=str(tmp_path / "s.json"),
            persist_db=True,
        )
    assert atomic_mock.await_count == 1
    assert list(_bot.queue.keys()) == [orig_qid]
    assert _bot.queue_meta == {orig_qid: orig_meta}
    assert list(_bot.batch_queue.keys()) == [orig_qid]
    assert _bot.batch_queue[orig_qid][1] == {0: 1}
    assert _bot.queue_version > ver_before

    # Case 2: atomic queue+batches save raises -> raises RuntimeError + full rollback with no compensating write
    atomic_raise = AsyncMock(side_effect=RuntimeError("sqlite commit failed"))
    compensating_save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", atomic_raise)
    monkeypatch.setattr(db_utils, "save2db", compensating_save)
    with pytest.raises(RuntimeError, match="unable to persist queue and batch queue state"):
        await backup_utils.restore_backup_payload(
            inc_payload,
            mode="merge",
            presets_path=str(tmp_path / "p.json"),
            autorules_path=str(tmp_path / "a.json"),
            settings_path=str(tmp_path / "s.json"),
            persist_db=True,
        )
    assert atomic_raise.await_count == 1
    assert compensating_save.await_count == 0
    assert list(_bot.queue.keys()) == [orig_qid]
    assert _bot.queue_meta == {orig_qid: orig_meta}
    assert list(_bot.batch_queue.keys()) == [orig_qid]

    # Case 3: /qimport (both reply-JSON and `last`) surfaces the RuntimeError cleanly
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=False))
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=False))
    monkeypatch.setattr(queue_handler, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(queue_handler, "logger", AsyncMock())
    replies: list[str] = []

    async def capture_reply(_ev, text, **_kw):
        replies.append(str(text))

    monkeypatch.setattr(queue_handler, "reply_message", capture_reply)

    rep_msg = SimpleNamespace(
        id=9, document=None, raw_text=json.dumps(inc_payload), text=json.dumps(inc_payload)
    )
    ev_reply = SimpleNamespace(
        sender_id=1,
        chat_id=-100500,
        id=10,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=rep_msg),
    )
    await queue_handler.qimport_cmd(ev_reply, "merge", client=SimpleNamespace())
    assert replies and "Queue import failed" in replies[-1]
    assert "unable to persist queue and batch queue state" in replies[-1]

    snap_file = tmp_path / "pre_clear_snap.json"
    snap_file.write_text(json.dumps(inc_payload), encoding="utf-8")
    monkeypatch.setattr(
        backup_utils, "get_latest_pre_clear_backup", lambda: (str(snap_file), inc_payload)
    )
    ev_last = SimpleNamespace(sender_id=1, chat_id=-100500, id=11, is_reply=False)
    await queue_handler.qimport_cmd(ev_last, "last merge", client=SimpleNamespace())
    assert "Queue import failed" in replies[-1]
    assert "unable to persist queue and batch queue state" in replies[-1]
    assert list(_bot.queue.keys()) == [orig_qid]


async def test_concurrent_enqueue_waits_for_failing_backup_restore_and_is_not_wiped(
    client, tmp_path, monkeypatch
):
    orig_qid = (-100600, 1)
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.queue[orig_qid] = [
        "original.mkv",
        (123, None),
        ("", "", ("tg", "None"), None, (True, None)),
    ]
    _bot.queue_meta[orig_qid] = {"file_unique_id": "UID_ORIG"}

    inc_payload = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {
                "queue_id": [-100600, 99],
                "queue_id_is_tuple": True,
                "entry": [
                    "imported_fail.mkv",
                    [123, None],
                    ["", "", ["tg", "None"], None, [True, None]],
                ],
                "meta": {"file_unique_id": "UID_FAIL"},
            }
        ],
    }

    backup_entered_save = asyncio.Event()
    release_backup_save = asyncio.Event()

    async def failing_backup_save(*_a, **_kw):
        backup_entered_save.set()
        await release_backup_save.wait()
        return False

    monkeypatch.setattr(db_utils, "save2db", failing_backup_save)
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))

    restore_task = asyncio.create_task(
        backup_utils.restore_backup_payload(
            inc_payload,
            mode="replace",
            presets_path=str(tmp_path / "p.json"),
            autorules_path=str(tmp_path / "a.json"),
            settings_path=str(tmp_path / "s.json"),
            persist_db=True,
        )
    )
    await asyncio.wait_for(backup_entered_save.wait(), timeout=2.0)

    # Launch concurrent Dashboard enqueue while backup restore is uncommitted inside save2db()
    enqueue_task = asyncio.create_task(
        dashboard_post(client,
            "/api/queue/enqueue",
            headers=AUTH,
            json={
                "url": "https://cdn.example.com/live/new_ep.mkv",
                "rename": "Concurrent_New.mkv",
            },
        )
    )
    await asyncio.sleep(0.05)
    assert not enqueue_task.done(), "Concurrent enqueue must wait for queue_lock"

    # Let backup restore fail and roll back under queue_lock, then enqueue proceeds
    release_backup_save.set()
    with pytest.raises(RuntimeError, match="unable to persist queue state"):
        await asyncio.wait_for(restore_task, timeout=2.0)

    enq_res = await asyncio.wait_for(enqueue_task, timeout=2.0)
    assert enq_res.status == 200
    enq_body = await enq_res.json()
    assert enq_body["ok"] is True
    assert enq_body["name"] == "Concurrent_New.mkv"

    # Both original job and concurrently enqueued job survive; failed backup job is absent
    names = [entry[0] for entry in _bot.queue.values()]
    assert orig_qid in _bot.queue
    assert "original.mkv" in names
    assert "Concurrent_New.mkv" in names
    assert "imported_fail.mkv" not in names


async def test_queue_actions_roll_back_and_preserve_batches_on_save_failure(
    client, monkeypatch
):
    q1 = (-100700, 1)
    q2 = (-100700, 2)
    q3 = (-100700, 3)
    batch_obj = Qbit_c(count=2, flist=["ep1.mkv", "ep2.mkv"])

    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    _bot.queue[q1] = ["active.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[q2] = ["Batch.Show", (1, None), ("", "", ("tg", "Batch."), None, (True, None))]
    _bot.queue[q3] = ["third.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[q2] = {"preset": "fast720"}
    _bot.queue_meta[q3] = {"preset": "fast720"}
    _bot.batch_queue[q2] = [batch_obj, {0: 1, 1: None}]

    # 1. Remove batch job when save2db_queue_and_batches() returns False -> 503, single atomic call, zero compensating writes
    save_calls: list[str] = []

    async def fail_atomic_save(*_a, **_kw):
        save_calls.append("atomic")
        return False

    async def fail_queue_save(db="queue", *_a, **_kw):
        save_calls.append(db)
        return False

    monkeypatch.setattr(api, "save2db_queue_and_batches", fail_atomic_save)
    monkeypatch.setattr(api, "save2db", fail_queue_save)
    res_rem = await dashboard_post(client,
        "/api/queue/remove",
        headers=AUTH,
        json={"id": api.identity(q2), "revision": _bot.queue_version},
    )
    assert res_rem.status == 503
    assert save_calls == ["atomic"]
    assert list(_bot.queue.keys()) == [q1, q2, q3]
    assert _bot.queue_meta[q2] == {"preset": "fast720"}
    assert q2 in _bot.batch_queue
    assert _bot.batch_queue[q2][1] == {0: 1, 1: None}

    # 2. Remove batch job when atomic save raises -> 503, full in-memory rollback with zero compensating writes
    save_calls.clear()

    async def raise_atomic_save(*_a, **_kw):
        save_calls.append("atomic_raise")
        raise OSError("disk full")

    monkeypatch.setattr(api, "save2db_queue_and_batches", raise_atomic_save)
    res_rem_b = await dashboard_post(client,
        "/api/queue/remove",
        headers=AUTH,
        json={"id": api.identity(q2), "revision": _bot.queue_version},
    )
    assert res_rem_b.status == 503
    assert save_calls == ["atomic_raise"]
    assert list(_bot.queue.keys()) == [q1, q2, q3]
    assert q2 in _bot.batch_queue
    assert _bot.batch_queue[q2][1] == {0: 1, 1: None}

    # 3. promote, move, preset, and clear_idle also roll back cleanly when save fails
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=False))
    monkeypatch.setattr(api, "save2db_queue_and_batches", AsyncMock(return_value=False))

    assert (
        await dashboard_post(client,
            "/api/queue/promote",
            headers=AUTH,
            json={"id": api.identity(q3), "revision": _bot.queue_version},
        )
    ).status == 503
    assert list(_bot.queue.keys()) == [q1, q2, q3]

    assert (
        await dashboard_post(client,
            "/api/queue/move",
            headers=AUTH,
            json={
                "id": api.identity(q3),
                "direction": "up",
                "revision": _bot.queue_version,
            },
        )
    ).status == 503
    assert list(_bot.queue.keys()) == [q1, q2, q3]

    assert (
        await dashboard_post(client,
            "/api/queue/preset",
            headers=AUTH,
            json={
                "id": api.identity(q3),
                "preset": "",
                "revision": _bot.queue_version,
            },
        )
    ).status == 503
    assert _bot.queue_meta[q3] == {"preset": "fast720"}

    assert (
        await dashboard_post(client,
            "/api/queue/clear_idle",
            headers=AUTH,
            json={"confirm": True, "revision": _bot.queue_version},
        )
    ).status == 503
    assert list(_bot.queue.keys()) == [q1, q2, q3]
    assert q2 in _bot.batch_queue


async def test_real_save2db_does_not_deadlock_when_queue_lock_held(
    tmp_path, monkeypatch
):
    from bot import queue_lock
    from bot.utils import local_db_utils

    monkeypatch.setattr(local_db_utils, "local_qdb", str(tmp_path / "q.db"))
    monkeypatch.setattr(local_db_utils, "local_qdb2", str(tmp_path / "b.db"))
    monkeypatch.setattr(db_utils, "database", None)
    _bot.queue.clear()
    _bot.queue[(-100800, 1)] = [
        "lock_test.mkv",
        (1, None),
        ("", "", ("tg", "None"), None, (True, None)),
    ]

    async with queue_lock:
        async with asyncio.timeout(2.0):
            ok_q = await db_utils.save2db("queue")
            ok_b = await db_utils.save2db("batches")
    assert ok_q is True
    assert ok_b is True
