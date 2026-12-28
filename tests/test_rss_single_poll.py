"""A manual dashboard poll must not race an in-flight scheduled RSS delivery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.utils import rss_utils
from bot.web import intake


@pytest.fixture
def running_feed(monkeypatch):
    old, new = "https://example.com/old.mp4", "https://example.com/new.mp4"
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(_bot, "rss_dict", {"Feed": {
        "link": "https://example.com/rss.xml", "last_feed": old, "last_title": "Old",
        "command": "/l", "chat": [None], "paused": False, "direct": False,
    }})
    monkeypatch.setattr(intake, "_rss_check_task", None)
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="<rss/>"))
    monkeypatch.setattr(rss_utils, "sync_to_async", AsyncMock(return_value=SimpleNamespace(entries=[
        {"title": "New", "link": new}, {"title": "Old", "link": old},
    ])))
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", lambda **kw: "rss")
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **kw: url))
    # Poll ownership and cursor persistence are under test, not wall-clock
    # delivery pacing. Preserve the yield and check the requested delay in
    # each scenario; leave all other asyncio calls and modules untouched.
    delays = []
    real_sleep = asyncio.sleep

    async def fixture_sleep(delay, *args, **kwargs):
        delays.append(delay)
        return await real_sleep(0 if delay == 1 else delay, *args, **kwargs)

    monkeypatch.setattr(
        rss_utils, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": fixture_sleep})
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def deliver(*args):
        started.set()
        await release.wait()
        return object()

    send = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(rss_utils, "send_rss", send)
    return started, release, send, new, delays


async def test_overlapping_monitor_does_not_deliver_same_entry_twice(running_feed):
    started, release, send, new, delays = running_feed
    first = asyncio.create_task(rss_utils.rss_monitor())
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(rss_utils.rss_monitor(), 0.2)
        send.assert_awaited_once()
    finally:
        release.set()
        await first
    assert _bot.rss_dict["Feed"]["last_feed"] == new
    assert delays == [1]


async def test_dashboard_reports_running_scheduled_poll_and_does_not_start_another(running_feed):
    started, release, send, new, delays = running_feed
    first = asyncio.create_task(rss_utils.rss_monitor())
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await intake.rss_snapshot())["running"] is True
        result = await intake.rss_action("check", {})
        assert result["running"] is True and result["started"] is False
        assert intake._rss_check_task is None
        send.assert_awaited_once()
    finally:
        release.set()
        await first
        if intake._rss_check_task is not None:
            await intake._rss_check_task
    assert _bot.rss_dict["Feed"]["last_feed"] == new
    assert delays == [1]


async def test_poll_lock_releases_on_cancellation(running_feed):
    started, release, send, new, delays = running_feed
    first = asyncio.create_task(rss_utils.rss_monitor())
    await asyncio.wait_for(started.wait(), 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await asyncio.wait_for(rss_utils.rss_monitor(), 3)
    assert _bot.rss_dict["Feed"]["last_feed"] == new
    assert delays == [1]
    assert send.await_count == 2


async def test_two_manual_checks_waiting_for_feed_lock_start_once(running_feed):
    from bot import rss_dict_lock
    started, release, send, _, delays = running_feed
    async with rss_dict_lock:
        first = asyncio.create_task(intake.rss_action("check", {}))
        second = asyncio.create_task(intake.rss_action("check", {}))
        await asyncio.sleep(0)
    try:
        results = await asyncio.gather(first, second)
        assert sum(result["started"] for result in results) == 1
        await asyncio.wait_for(started.wait(), 2)
        send.assert_awaited_once()
    finally:
        release.set()
        if intake._rss_check_task is not None:
            await intake._rss_check_task
    assert delays == [1]


async def test_idempotent_dashboard_resume_during_delivery_keeps_cursor(running_feed, monkeypatch):
    from bot.utils import db_utils
    started, release, send, new, delays = running_feed
    monkeypatch.setattr(intake, "_resume_rss_scheduler", lambda: None)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db2", save)
    original = _bot.rss_dict["Feed"]
    poll = asyncio.create_task(rss_utils.rss_monitor())
    try:
        await asyncio.wait_for(started.wait(), 2)
        result = await intake.rss_action("toggle", {"title": "Feed", "paused": False})
        assert result["ok"] and not result["paused"]
    finally:
        release.set()
        await poll
    assert _bot.rss_dict["Feed"]["last_feed"] == new
    assert delays == [1]
    save.assert_not_awaited()
    await rss_utils.rss_monitor()
    send.assert_awaited_once()
    assert original["last_feed"] != new
    assert delays == [1]


async def test_idempotent_pause_keeps_existing_feed_snapshot(running_feed, monkeypatch):
    *_, delays = running_feed
    from bot.utils import db_utils
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(db_utils, "save2db2", save)
    original = _bot.rss_dict["Feed"]
    original["paused"] = True
    result = await intake.rss_action("toggle", {"title": "Feed", "paused": True})
    assert result["ok"] and result["paused"]
    assert _bot.rss_dict["Feed"] is original
    save.assert_not_awaited()
    assert delays == []
