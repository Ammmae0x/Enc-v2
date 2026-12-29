"""Queue lifecycle, delivery and authenticated dashboard regression cases."""

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot, conf
from bot.utils import backup_utils, batch_utils, queue_query, rss_utils, web_subs
from bot.web import api, media, server
from bot.workers.auto import transcode
from bot.workers.handlers import media_tools, queue
from tests.dashboard_client import dashboard_post


def entry(name):
    return [
        name,
        (1, None),
        ("", "", ("aria2", "None"), None, (True, "https://8.8.8.8/x")),
    ]


@pytest.fixture
def handlers(monkeypatch):
    monkeypatch.setattr(queue, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue, "user_is_owner", lambda _: True)
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(
        queue, "save2db_queue_and_batches", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(queue, "listqueue", AsyncMock())
    monkeypatch.setattr(queue, "logger", AsyncMock())
    monkeypatch.setattr(queue, "track_background_task", lambda task, **kw: task.close())


@pytest.mark.parametrize("torrent", [True, False])
async def test_repeated_reply_enqueue_unique_qids(monkeypatch, handlers, torrent):
    monkeypatch.setattr(_bot, "sqs", True)
    monkeypatch.setattr(_bot, "sas", True)
    files = ["a.mkv", "b.mkv"]
    monkeypatch.setattr(
        queue,
        "get_torrent",
        AsyncMock(side_effect=lambda _: NS(count=2, file_list=files, error=None)),
    )
    monkeypatch.setattr(
        queue,
        "get_leech_name",
        AsyncMock(side_effect=[NS(name=name, error=None) for name in files]),
    )
    reply = NS(
        id=42, text="https://8.8.8.8/file", file=None, reply=AsyncMock(), client=None
    )
    for i in range(2):
        reply_msg = (
            reply
            if torrent
            else NS(
                id=42,
                text=f"https://8.8.8.8/file{i}",
                file=None,
                reply=AsyncMock(),
                client=None,
            )
        )
        event = NS(
            id=50 + i,
            sender_id=1,
            chat_id=1,
            is_reply=True,
            reply_to=None,
            reply_to_msg_id=42,
            reply=AsyncMock(),
            get_reply_message=AsyncMock(return_value=reply_msg),
        )
        if torrent:
            await queue.enleech2(event, f"-s {i}", None)
        else:
            await queue.enleech(event, "", None)
    queue.logger.assert_not_awaited()
    assert list(_bot.queue) == [(1, 42), (1, "42_51")]
    assert [v[0] for v in _bot.queue.values()] == files


async def test_retry_and_early_retire_subtitle_cleanup(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    qid = (1, 1)
    path = "temp/web_subs/" + "a" * 32 + ".srt"
    meta = {"web_subtitle": path, "subtitle_mode": "softsub", "priority": 1}
    monkeypatch.setattr(media_tools, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(
        transcode, "save2db_queue_and_batches", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(transcode, "persist_failed_jobs", lambda: None)
    monkeypatch.setattr(
        _bot, "failed_jobs", [dict(queue_id=qid, job_entry=entry("x"), queue_meta=meta)]
    )
    assert (await media_tools._requeue_failed_jobs())[0] == 1
    assert _bot.queue_meta[qid] == dict(meta, subtitle_missing=True)
    await asyncio.to_thread(web_subs.store, path, b"sub")
    _bot.queue_meta[qid] = meta
    await transcode.retire_job(NS(queue_id=qid, _qmeta_job=None))
    assert not await asyncio.to_thread(Path(path).exists)


async def test_qundo_preserves_priority_lanes(handlers):
    _bot.queue.update({k: entry(str(k)) for k in (1, 2, 3)})
    _bot.queue_meta[3] = {"priority": 0}
    queue_query.save_queue_undo_snapshot(
        _bot.queue, _bot.queue_meta, "priority", action="pri", matched_keys=[3]
    )
    _bot.queue_meta[3] = {"priority": 1}
    _bot.queue.update({4: entry("high"), 5: entry("normal")})
    _bot.queue_meta[4] = {"priority": 2}
    await queue.qundo_cmd(NS(sender_id=1), "")
    assert list(_bot.queue) == [1, 4, 2, 5, 3]


async def test_active_batch_and_orphan_restore(monkeypatch):
    first, second = (1, 1), (1, 2)
    batches = {
        k: [NS(file_list=[name]), {0: 1}] for k, name in ((first, "a"), (second, "b"))
    }
    _bot.queue[second] = entry("b")
    _bot.batch_queue.update(batches)
    monkeypatch.setattr(queue.einfo, "queue_id", second)
    assert await batch_utils.get_batch_list(parse=False) == ["b"]
    _bot.batch_queue.clear()
    raw = await asyncio.to_thread(
        backup_utils.build_backup_payload, queue={}, batch_queue=batches
    )
    bundle = {k: raw[k] for k in ("schema", "version", "batch_queue")}
    await backup_utils.restore_backup_payload(bundle, persist_db=False)
    assert set(_bot.batch_queue) == {second}


@pytest.fixture
async def client():
    async with TestClient(
        TestServer(server.create_app("secret")),
        headers={"Authorization": "Bearer secret"},
    ) as c:
        yield c


async def test_queue_sort_requires_current_revision(client, handlers):
    _bot.queue.update({i: entry(str(i)) for i in (1, 3, 2)})
    for data in ({}, {"revision": _bot.queue_version - 1}):
        res = await dashboard_post(client, "/api/queue/sort", json={"mode": "name", **data})
        assert res.status == 409
        assert list(_bot.queue) == [1, 3, 2]
    queue.save2db_queue_and_batches.assert_not_awaited()
    assert (
        await dashboard_post(client,
            "/api/queue/sort", json={"mode": "name", "revision": _bot.queue_version}
        )
    ).status == 200


async def test_manual_preset_survives_autorules(client, monkeypatch, handlers):
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}})
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr("bot.utils.preset_utils.get_preset", lambda _: {"name": "fast"})
    qid = (1, 2)
    _bot.queue.update({(1, 1): entry("a"), qid: entry("b")})
    _bot.queue_meta[qid] = {"explicit_fields": ["spoiler"]}
    res = await dashboard_post(client,
        "/api/queue/preset",
        json={
            "id": api.identity(qid),
            "preset": "fast",
            "revision": _bot.queue_version,
        },
    )
    assert res.status == 200
    assert set(_bot.queue_meta[qid]["explicit_fields"]) == {"spoiler", "preset"}
    await queue.ladder_cmd(
        NS(id=3, sender_id=1, chat_id=1),
        "720,480 -pre fast https://8.8.8.8/c.mkv",
        None,
    )
    assert "preset" in _bot.queue_meta[(1, 3)]["explicit_fields"]


async def test_rss_failed_enqueue_preserves_cursor(monkeypatch):
    monkeypatch.setattr(conf, "RSS_CHAT", "1")
    rows = [
        dict(title=k, link="https://8.8.8.8/" + k) for k in ("newest", "failed", "old")
    ]
    feed = dict(
        link="https://8.8.8.8/feed",
        command="/l",
        chat=1,
        last_feed=rows[-1]["link"],
        last_title="old",
    )
    monkeypatch.setattr(_bot, "rss_dict", {"x": feed.copy()})
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="feed"))
    monkeypatch.setattr(rss_utils, "feedparse", lambda _: NS(entries=rows))
    monkeypatch.setattr(rss_utils, "send_rss", AsyncMock(return_value=None))
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    await rss_utils.rss_monitor()
    rss_utils.send_rss.assert_awaited_once()
    rss_utils.save2db2.assert_not_awaited()
    assert _bot.rss_dict["x"] == feed


async def test_preview_fingerprint(client, tmp_path, monkeypatch):
    path = tmp_path / "src"
    encoder = NS(
        _input_file=str(path), _progress_state=NS(get_processed_seconds=lambda: 1)
    )
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "frame", AsyncMock(side_effect=[b"v1", b"v2"]))
    monkeypatch.setattr(media, "preview_cache", None)
    for payload in (b"v1", b"v2-longer"):
        await asyncio.to_thread(path.write_bytes, payload)
        res = await client.get("/api/encode/preview?fresh=1")
        assert await res.read() == payload[:2]


@pytest.mark.parametrize("case", ["decode", "flip", "stale"])
def test_dashboard_races(case):
    subprocess.run(
        ["node", str(Path(__file__).with_name("dashboard_races.cjs")), case],
        check=True,
        timeout=10,
    )
