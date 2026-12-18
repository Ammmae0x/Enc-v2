import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.startup import after
from bot.utils import history_utils, queue_utils
from bot.utils import quarantine_utils as store
from bot.utils import queue_intel as qi
from bot.workers.auto import transcode
from bot.workers.handlers import manage, media_tools


def test_duplicate():
    queue = {1: ["Title_1.mkv"]}
    meta = {1: {"size_bytes": 10000, "media_seconds": 123}}
    assert qi.duplicate("Title 1.mp4", 125, 10100, queue, meta, [])
    assert not qi.duplicate("Title 1.mp4", 126, 10100, queue, meta, [])
    assert not qi.duplicate("Title 1.mp4", 125, 10101, queue, meta, [])
    assert not qi.duplicate("Title 1.mp4", 0, 0, queue, meta, [])


@pytest.mark.parametrize("label", ["Part 001", "Pt 1", "S01E01", "EP 01"])
def test_series(label):
    assert qi.series("Show." + label + ".mkv")[-1] == 1


def test_fairness(monkeypatch):
    monkeypatch.setattr(_bot, "quick_wins_first", True)
    monkeypatch.setattr(_bot, "quick_streak", 0)
    for i in range(6):
        _bot.queue[i] = [str(i)]
        _bot.queue_meta[i] = {"size_bytes": (3000 if i == 0 else 100) * 1024**2}
    for _ in range(3):
        assert transcode.get_next_processable_job(_bot.queue)[0] != 0
        qid, _ = transcode.get_next_processable_job(_bot.queue, claim=True)
        assert qid != 0
        _bot.queue.pop(qid)
    assert transcode.get_next_processable_job(_bot.queue, claim=True)[0] == 0
    assert _bot.quick_streak == 0


def test_split_and_series(monkeypatch):
    monkeypatch.setattr(_bot, "day_night_size_split", True)
    monkeypatch.setattr(_bot, "series_grouping_enabled", True)
    monkeypatch.setattr(qi, "night", lambda _: False)
    items = [(2, ["Show Pt 2.mkv"]), (3, ["Other.mkv"]), (1, ["Show Pt 1.mkv"])]
    _bot.queue_meta.update({i: {"size_bytes": 2**31} for i, _ in items})
    assert qi.choose(items, _bot)[0] == 1
    _bot.queue_meta[3]["size_bytes"] = 1024
    assert qi.choose(items, _bot)[0] == 3
    monkeypatch.setattr(qi, "night", lambda _: True)
    assert qi.choose(items, _bot)[0] == 1


async def test_quarantine(tmp_path, monkeypatch):
    from bot.utils import db_utils

    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(store, "STORE", tmp_path / ".quarantine.json")
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(transcode, "FAILED_JOBS_FILE", str(tmp_path / "failed.json"))
    qid = (12, 34)
    job = ["a.mkv", (12, None), ("v", "f", ("tg", "None"), None, (True, None))]
    token = store.key(qid)
    transcode._record_failed_job(
        qid, "a", "timeout", job_val=job, err_type="TRANSIENT_NET"
    )
    assert not _bot.quarantine
    for n in range(3):
        transcode._record_failed_job(
            qid, "a", "corrupt", job_val=job, err_type="INPUT_INVALID"
        )
        _bot.quarantine = {}
        store.load()
        assert _bot.quarantine[token]["count"] == n + 1
        assert _bot.quarantine[token]["held"] == (n == 2)
    assert not _bot.failed_jobs
    assert token in await store.command(["quarantine"])
    assert "Requeued 1" in await store.command(["replay", token])
    assert qid in _bot.queue
    await store.command(["replay", "all"])
    assert len(_bot.queue) == 1
    store.success(qid)
    store.load()
    assert not _bot.quarantine


async def test_drain(monkeypatch):
    event = SimpleNamespace(sender_id=42, reply=AsyncMock())
    monkeypatch.setattr(manage, "user_is_owner", lambda x: True)
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "drain_owner", None)
    monkeypatch.setattr(after.tele, "send_message", AsyncMock())
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: True)
    await manage.pause(event, "drain", None)
    assert transcode.get_next_processable_job({1: ["a"]}) == (None, None)
    assert not await after.finish_drain()
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: False)
    assert await after.finish_drain()
    assert not await after.finish_drain()
    after.tele.send_message.assert_awaited_once()
    assert "maintenance" in _bot.paused
    await manage.pause(event, "cancel", None)
    assert not _bot.paused
    await manage.pause(event, "drain", None)
    await manage.pause(event, "off", None)
    assert not _bot.draining


async def test_history_health_plan(monkeypatch):
    data = transcode.job_lineage(
        {"title": "A Show", "source_chat": -100123, "source_msg": 12},
        SimpleNamespace(message=SimpleNamespace(id=34)),
        -100456,
    )
    data.update(
        name="video.mkv",
        category="anime",
        preset="slow",
        timestamp=time.time(),
        media_seconds=60,
        encode_seconds=30,
        input_bytes=2e9,
        output_bytes=1e9,
        saved_pct=50,
    )
    monkeypatch.setattr(_bot, "encode_history", {"records": [data]})
    assert "https://t.me/c/123/12" in history_utils.search_history(
        "SHOW AniMe", True, 42
    )
    assert "https://" not in history_utils.search_history("slow", False, 42)
    assert "2.00×" in qi.hud([data]) and "50.0%" in qi.hud([data])
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "reply_message", reply)
    event = SimpleNamespace(sender_id=42)
    _bot.queue.update({i: ["v"] for i in range(55)})
    _bot.queue_meta.update(
        {i: {"size_bytes": 1e9, "media_seconds": 60} for i in _bot.queue}
    )
    await media_tools.qplan_cmd(event, "")
    assert (
        "50 jobs" in reply.await_args.args[1] and "25.00 GB" in reply.await_args.args[1]
    )
    await media_tools.qplan_cmd(event, "all")
    assert "55 jobs" in reply.await_args.args[1] and len(_bot.queue) == 55
    assert "fallback" in qi.forecast([{}], [])


async def test_ab_command(monkeypatch):
    from bot.utils import media_sampling

    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: False)
    reply = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr(media_tools, "reply_message", reply)
    event = SimpleNamespace(
        sender_id=42,
        chat_id=42,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=SimpleNamespace(id=12)),
    )
    client = SimpleNamespace(
        get_messages=AsyncMock(return_value=SimpleNamespace(video=True))
    )
    monkeypatch.setattr(
        media_tools,
        "downloader",
        lambda **kwargs: SimpleNamespace(
            start=AsyncMock(return_value=True), path="src"
        ),
    )
    mock = AsyncMock(return_value="SSIM table")
    monkeypatch.setattr(media_sampling, "compare_presets", mock)
    await media_tools.abtest_cmd(event, "anime10 fast720", client)
    assert "SSIM" in reply.await_args.args[1]
    assert not mock.await_args.args[2].exists()


async def test_quarantine_backup_and_failed_replay(monkeypatch, tmp_path):
    from bot.utils import backup_utils, db_utils

    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    monkeypatch.setattr(store, "STORE", tmp_path / "quarantine.json")
    monkeypatch.setattr(transcode, "FAILED_JOBS_FILE", str(tmp_path / "failed.json"))
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=False))
    qid = (1, 9)
    entry = ["episode.mp4", (1, None), ("v", "f", ("tg", "None"), None, (True, None))]
    transcode._record_failed_job(
        qid, "episode", "no space left", job_val=entry, err_type="OUTPUT_INVALID"
    )
    assert not _bot.quarantine
    transcode._record_failed_job(
        qid, "episode", "Missing audio", job_val=entry, err_type="OUTPUT_INVALID"
    )
    bundle = backup_utils.build_backup_payload()
    valid, _, data = backup_utils.validate_backup_payload(bundle)
    assert valid and data["quarantine"] == _bot.quarantine
    assert "retained" in await store.command(["replay", "all"])
    assert _bot.quarantine[store.key(qid)]["held"]
    assert transcode.get_next_processable_job(_bot.queue) == (None, None)
    db_utils.save2db.return_value = True
    assert "Requeued 1" in await store.command(["replay", "all"])
    assert transcode.get_next_processable_job(_bot.queue)[0] == qid


@pytest.mark.parametrize("command", ["restart", "update"])
async def test_restart_cleanup_timeout(monkeypatch, command):
    event = SimpleNamespace(
        sender_id=1,
        chat_id=1,
        reply=AsyncMock(return_value=SimpleNamespace(id=4, chat_id=1)),
    )
    monkeypatch.setattr(manage, "user_is_owner", lambda uid: True)
    monkeypatch.setattr(manage, "edit_message", AsyncMock(return_value=None))
    monkeypatch.setattr(manage, "enquoter", AsyncMock())
    monkeypatch.setattr(manage, "clean_all_qb", AsyncMock(side_effect=TimeoutError))
    monkeypatch.setattr(manage, "re_x", AsyncMock())
    monkeypatch.setattr(manage, "updater", AsyncMock())
    if command == "restart":
        await manage.restart(event, None, None)
        manage.re_x.assert_awaited_once_with("restart", "1:4")
    else:
        await manage.update2(None, event)
        manage.updater.assert_awaited_once()
    manage.clean_all_qb.assert_awaited_once()
