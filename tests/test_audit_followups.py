"""Regression tests for Python 3.13 save2db2 ordering, stale queue/batch snapshot races, and RSS cursor/dedup fixes."""

from __future__ import annotations

import asyncio
import pickle
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot import batch_lock, queue_lock
from bot.config import _bot, conf
from bot.utils import db_utils, local_db_utils, rss_utils, sqlite_state
from bot.workers.handlers import queue as queue_handler


@pytest.mark.asyncio
async def test_save2db2_out_of_order_deepcopy_keeps_latest_seq(monkeypatch):
    """Even when t3's deepcopy thread finishes before t2's, v3 must win and coalesce to 2 writes."""
    monkeypatch.setattr(db_utils, "database", "mongodb://fake")
    monkeypatch.setattr(db_utils, "_db_write_locks", {})
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    monkeypatch.setattr(db_utils, "_pending_write_data", {})
    monkeypatch.setattr(db_utils, "_pending_copy_tasks", {})

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    v2_copy_gate = threading.Event()
    v3_copy_done = threading.Event()
    written_snaps: list[dict] = []

    orig_deepcopy = db_utils.copy.deepcopy

    def _ordered_deepcopy(obj, *args, **kwargs):
        if isinstance(obj, dict) and obj.get("version") == 2:
            # Delay t2's worker thread until t3's worker thread completes!
            v2_copy_gate.wait(timeout=2.0)
        res = orig_deepcopy(obj, *args, **kwargs)
        if isinstance(obj, dict) and obj.get("version") == 3:
            v3_copy_done.set()
            v2_copy_gate.set()
        return res

    async def _fake_sync_to_async(fn, *args, **kwargs):
        payload = pickle.loads(args[1]["$set"]["settings"])
        if len(written_snaps) == 0:
            first_started.set()
            await release_first.wait()
        written_snaps.append(payload)

    monkeypatch.setattr(db_utils.copy, "deepcopy", _ordered_deepcopy)
    monkeypatch.setattr(db_utils, "filterdb", SimpleNamespace(update_one=MagicMock()))
    monkeypatch.setattr(db_utils, "sync_to_async", _fake_sync_to_async)

    snap_v1 = {"version": 1, "quiet_mode": False}
    snap_v2 = {"version": 2, "quiet_mode": True}
    snap_v3 = {"version": 3, "quiet_mode": False, "ffmpeg_nice": 5}

    t1 = asyncio.create_task(db_utils.save2db2(snap_v1, "settings"))
    await asyncio.wait_for(first_started.wait(), timeout=2.0)

    t2 = asyncio.create_task(db_utils.save2db2(snap_v2, "settings"))
    await asyncio.sleep(0)
    t3 = asyncio.create_task(db_utils.save2db2(snap_v3, "settings"))
    await asyncio.sleep(0)

    release_first.set()
    await asyncio.gather(t1, t2, t3)

    assert v3_copy_done.is_set()
    assert len(written_snaps) == 2
    assert written_snaps[0] == snap_v1
    assert written_snaps[-1] == snap_v3
    assert not db_utils._pending_copy_tasks
    assert not db_utils._pending_write_data


@pytest.mark.asyncio
async def test_save2db_and_combined_stale_snapshot_cannot_overwrite_cancel_sqlite(tmp_path, monkeypatch):
    """Task A captures pre-cancel snapshot then pauses before DB write lock; Task B cancels & commits to SQLite."""
    db_path = tmp_path / "state.sqlite3"
    orig_state = local_db_utils._state
    orig_closed = local_db_utils._sqlite_closed
    state = sqlite_state.State(str(db_path), local_db_utils.snapshot_paths())
    monkeypatch.setattr(local_db_utils, "_state", state)
    monkeypatch.setattr(local_db_utils, "_sqlite_closed", False)
    monkeypatch.setattr(db_utils, "database", "")
    monkeypatch.setattr(db_utils, "_db_write_locks", {})
    monkeypatch.setattr(db_utils, "_db_write_seq", {})
    monkeypatch.setattr(db_utils, "_db_written_seq", {})
    monkeypatch.setattr(db_utils, "_pending_write_data", {})
    monkeypatch.setattr(db_utils, "_pending_copy_tasks", {})

    # Direct monotonic publish guard check
    db_utils._publish_pending_write("save2db:queue", 5, ({"v": 5}, {}))
    db_utils._publish_pending_write("save2db:queue", 4, ({"v": 4}, {}))
    assert db_utils._pending_write_data["save2db:queue"][0] == 5
    db_utils._pending_write_data.clear()

    def _job(name: str):
        return [name, (123, None), ("", "", ("tg", "None"), None, (False, None))]

    monkeypatch.setattr(_bot, "queue", {(1, 1): _job("job1.mkv"), (1, 2): _job("job2.mkv")})
    monkeypatch.setattr(_bot, "queue_meta", {(1, 1): {"p": 1}, (1, 2): {"p": 2}})
    monkeypatch.setattr(_bot, "batch_queue", {(1, 1): ["b1"], (1, 2): ["b2"]})

    try:
        # --- Part 1: save2db("queue") ---
        paused_a = asyncio.Event()
        resume_a = asyncio.Event()
        orig_get_lock = db_utils._get_db_write_lock
        task_a_holder = {}

        class _PausingLock:
            def __init__(self, inner):
                self._inner = inner

            async def __aenter__(self):
                if asyncio.current_task() is task_a_holder.get("task") and not paused_a.is_set():
                    paused_a.set()
                    await resume_a.wait()
                return await self._inner.__aenter__()

            async def __aexit__(self, *exc):
                return await self._inner.__aexit__(*exc)

        monkeypatch.setattr(db_utils, "_get_db_write_lock", lambda s: _PausingLock(orig_get_lock(s)))

        task_a = asyncio.create_task(db_utils.save2db("queue"))
        task_a_holder["task"] = task_a
        await asyncio.wait_for(paused_a.wait(), timeout=2.0)

        # Dashboard cancel removes (1, 1) and commits to SQLite while Task A is paused
        async with queue_lock:
            _bot.queue.pop((1, 1), None)
            _bot.queue_meta.pop((1, 1), None)
            assert await db_utils.save2db("queue") is True

        # Resume stale Task A — it must NOT resurrect (1, 1) in SQLite
        resume_a.set()
        assert await task_a is True

        loaded_q = state.read("queue")
        loaded_m = state.read("queue_meta")
        assert (1, 1) not in loaded_q
        assert (1, 2) in loaded_q
        assert (1, 1) not in loaded_m

        # --- Part 2: save2db_queue_and_batches() ---
        _bot.queue[(1, 3)] = _job("job3.mkv")
        _bot.batch_queue[(1, 3)] = ["b3"]
        paused_c = asyncio.Event()
        resume_c = asyncio.Event()
        task_c_holder = {}

        class _PausingLockCombined:
            def __init__(self, inner, store):
                self._inner = inner
                self._store = store

            async def __aenter__(self):
                if (
                    self._store == "queue"
                    and asyncio.current_task() is task_c_holder.get("task")
                    and not paused_c.is_set()
                ):
                    paused_c.set()
                    await resume_c.wait()
                return await self._inner.__aenter__()

            async def __aexit__(self, *exc):
                return await self._inner.__aexit__(*exc)

        monkeypatch.setattr(
            db_utils, "_get_db_write_lock", lambda s: _PausingLockCombined(orig_get_lock(s), s)
        )

        task_c = asyncio.create_task(db_utils.save2db_queue_and_batches())
        task_c_holder["task"] = task_c
        await asyncio.wait_for(paused_c.wait(), timeout=2.0)

        async with queue_lock, batch_lock:
            _bot.queue.pop((1, 3), None)
            _bot.batch_queue.pop((1, 3), None)
            assert await db_utils.save2db_queue_and_batches() is True

        resume_c.set()
        assert await task_c is True

        loaded_q2 = state.read("queue")
        loaded_b2 = state.read("batches")
        assert (1, 3) not in loaded_q2
        assert (1, 3) not in loaded_b2
    finally:
        state.close()
        monkeypatch.setattr(local_db_utils, "_state", orig_state)
        monkeypatch.setattr(local_db_utils, "_sqlite_closed", orig_closed)


@pytest.mark.asyncio
async def test_rss_monitor_retains_cursor_and_retries_on_enqueue_failure(monkeypatch):
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(rss_utils, "scheduler", MagicMock())
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", MagicMock(return_value="tok"))
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(rss_utils, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr(
        "bot.web.intake.resolve_and_validate_public_http_url",
        AsyncMock(side_effect=lambda u, **_: u),
    )

    feed_state = {
        "show": {
            "link": "https://feeds.example.com/rss.xml",
            "paused": False,
            "direct": True,
            "command": "/l",
            "chat": -100123,
            "last_feed": "https://feeds.example.com/old",
            "last_title": "Old",
        }
    }
    monkeypatch.setattr(_bot, "rss_dict", feed_state)
    fake_rss = SimpleNamespace(
        entries=[
            {"title": "Ep 3", "link": "https://feeds.example.com/3"},
            {"title": "Ep 2", "link": "https://feeds.example.com/2"},
            {"title": "Old", "link": "https://feeds.example.com/old"},
        ]
    )
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="<rss/>"))
    monkeypatch.setattr(rss_utils, "feedparse", lambda _html: fake_rss)
    monkeypatch.setattr(
        rss_utils, "send_rss", AsyncMock(side_effect=lambda msg, ch: SimpleNamespace(text=msg))
    )
    save_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(rss_utils, "save2db2", save_mock)

    # 1) enleech raises -> neither entry nor last_link cursor advances
    attempts = []

    async def _raise_once(event, args, client, direct):
        attempts.append(args)
        raise RuntimeError("enqueue exploded")

    monkeypatch.setattr(rss_utils, "enleech", _raise_once)
    await rss_utils.rss_monitor()
    assert attempts == ["https://feeds.example.com/2"]
    assert _bot.rss_dict["show"]["last_feed"] == "https://feeds.example.com/old"
    save_mock.assert_not_awaited()

    # 2) enleech returns False (direct failure) -> cursor still does NOT advance
    attempts.clear()

    async def _fail_false(event, args, client, direct):
        attempts.append(args)
        return False

    monkeypatch.setattr(rss_utils, "enleech", _fail_false)
    await rss_utils.rss_monitor()
    assert attempts == ["https://feeds.example.com/2"]
    assert _bot.rss_dict["show"]["last_feed"] == "https://feeds.example.com/old"
    save_mock.assert_not_awaited()

    # 3) Next poll succeeds -> retries /2 and processes /3, advancing cursor to /3
    attempts.clear()

    async def _succeed(event, args, client, direct):
        attempts.append(args)
        return None

    monkeypatch.setattr(rss_utils, "enleech", _succeed)
    await rss_utils.rss_monitor()
    assert attempts == ["https://feeds.example.com/2", "https://feeds.example.com/3"]
    assert _bot.rss_dict["show"]["last_feed"] == "https://feeds.example.com/3"
    assert save_mock.await_count >= 1


@pytest.mark.asyncio
async def test_enleech_direct_returns_false_on_error(monkeypatch):
    ev = SimpleNamespace(
        chat_id=-1001,
        sender_id=123,
        id=99,
        is_reply=False,
        reply_to=None,
        client=MagicMock(),
        reply=AsyncMock(return_value=SimpleNamespace(id=100)),
    )
    monkeypatch.setattr(_bot, "sas", True)
    monkeypatch.setattr(
        queue_handler,
        "get_leech_name",
        AsyncMock(return_value=SimpleNamespace(name="", error="tracker timeout")),
    )
    res = await queue_handler.enleech(ev, "https://example.com/bad.mkv", ev.client, direct=True)
    assert res is False
    ev.reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_rss_monitor_dedups_by_link_first_and_handles_empty_titles(monkeypatch):
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(rss_utils, "scheduler", MagicMock())
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", MagicMock(return_value="tok"))
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(rss_utils, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    monkeypatch.setattr(
        "bot.web.intake.resolve_and_validate_public_http_url",
        AsyncMock(side_effect=lambda u, **_: u),
    )
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    sent = []
    monkeypatch.setattr(
        rss_utils,
        "send_rss",
        AsyncMock(side_effect=lambda msg, ch: sent.append(msg) or SimpleNamespace(text=msg)),
    )
    monkeypatch.setattr(rss_utils, "enleech", AsyncMock(return_value=None))

    # Same title, different URL -> MUST be processed and stop at matching URL
    monkeypatch.setattr(
        _bot,
        "rss_dict",
        {
            "same_title_feed": {
                "link": "https://feeds.example.com/rss.xml",
                "paused": False,
                "direct": True,
                "command": "/l",
                "chat": -100123,
                "last_feed": "https://feeds.example.com/1",
                "last_title": "Shared Title",
            }
        },
    )
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="<rss/>"))
    monkeypatch.setattr(
        rss_utils,
        "feedparse",
        lambda _h: SimpleNamespace(
            entries=[
                {"title": "Shared Title", "link": "https://feeds.example.com/2"},
                {"title": "Shared Title", "link": "https://feeds.example.com/1"},
            ]
        ),
    )
    await rss_utils.rss_monitor()
    assert sent == ["/l https://feeds.example.com/2"]
    assert _bot.rss_dict["same_title_feed"]["last_feed"] == "https://feeds.example.com/2"

    # Empty titles on both cursor and new link -> MUST NOT be skipped
    sent.clear()
    _bot.rss_dict["same_title_feed"]["last_feed"] = ""
    _bot.rss_dict["same_title_feed"]["last_title"] = ""
    _bot.rss_dict["same_title_feed"]["allow_rss_spam"] = True
    monkeypatch.setattr(
        rss_utils,
        "feedparse",
        lambda _h: SimpleNamespace(
            entries=[{"title": "", "link": "https://feeds.example.com/3"}]
        ),
    )
    await rss_utils.rss_monitor()
    assert sent == ["/l https://feeds.example.com/3"]

    # Missing link identity falls back to non-empty title match
    assert rss_utils._matches_rss_cursor("", "Episode 1", "", "Episode 1") is True
    assert rss_utils._matches_rss_cursor("", "", "", "") is False
    assert (
        rss_utils._matches_rss_cursor(
            "https://feeds.example.com/1", "Old", "https://feeds.example.com/1", "New"
        )
        is True
    )
