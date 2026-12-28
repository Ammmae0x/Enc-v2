"""RSS delivery chooses downloadable enclosures by relationship, not link order."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.utils import rss_utils
from bot.web import intake

NEW_FILE = "https://example.com/new.mkv"
OLD_FILE = "https://example.com/old.mkv"
OLD_ARTICLE = "https://example.com/posts/old"

ATOM = f"""<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example</title>
  <entry>
    <id>new</id><title>New episode</title>
    <link rel="enclosure" href="{NEW_FILE}"/>
    <link rel="alternate" href="https://example.com/posts/new"/>
    <link rel="self" href="https://example.com/atom/new"/>
  </entry>
  <entry>
    <id>old</id><title>Old episode</title>
    <link rel="enclosure" href="{OLD_FILE}"/>
    <link rel="alternate" href="{OLD_ARTICLE}"/>
  </entry>
</feed>"""


@pytest.fixture
def delivery_pacing(monkeypatch):
    """Track the mocked delivery delay while preserving a scheduling point."""
    real_sleep = asyncio.sleep

    async def yield_delivery(delay, *args, **kwargs):
        return await real_sleep(0 if delay == 1 else delay, *args, **kwargs)

    sleep = AsyncMock(side_effect=yield_delivery)
    monkeypatch.setattr(
        rss_utils, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep})
    )
    return sleep


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_link", [OLD_FILE, OLD_ARTICLE])
async def test_rss_delivers_atom_enclosure_and_keeps_existing_cursor(monkeypatch, saved_link, delivery_pacing):
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(
        _bot,
        "rss_dict",
        {
            "Show": {
                "link": "https://example.com/feed",
                "last_feed": saved_link,
                "last_title": "Old episode",
                "command": "/l",
                "chat": -100123,
                "direct": False,
            }
        },
    )
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value=ATOM))
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", lambda **_kw: "rss")
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(
        intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **_kw: url)
    )
    send = AsyncMock(return_value=object())
    monkeypatch.setattr(rss_utils, "send_rss", send)

    await rss_utils.rss_monitor()

    send.assert_awaited_once_with(f"/l {NEW_FILE}", -100123)
    assert _bot.rss_dict["Show"]["last_feed"] == NEW_FILE
    await rss_utils.rss_monitor()
    assert send.await_count == 1
    delivery_pacing.assert_awaited_once_with(1)


@pytest.mark.parametrize("retryable", [True, False])
async def test_rss_lookup_keeps_cursor_for_transient_failure(monkeypatch, retryable, delivery_pacing):
    import socket

    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(_bot, "rss_dict", {"Show": {
        "link": "https://example.com/feed", "last_feed": OLD_FILE, "last_title": "Old episode",
        "command": "/l", "chat": -100123, "direct": False,
    }})
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value=ATOM))
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", lambda **_: "rss")
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    send = AsyncMock(return_value=object())
    monkeypatch.setattr(rss_utils, "send_rss", send)
    clock = [0]
    monkeypatch.setattr(rss_utils, "_retry_clock", lambda: clock[0], raising=False)
    monkeypatch.setattr(rss_utils, "_lookup_retries", {}, raising=False)
    failure = TimeoutError() if retryable else socket.gaierror(socket.EAI_NONAME, "no host")
    resolve = AsyncMock(side_effect=[failure, [(2, 1, 6, "", ("8.8.8.8", 443))]])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    await rss_utils.rss_monitor()
    send.assert_not_called()
    assert _bot.rss_dict["Show"]["last_feed"] == (OLD_FILE if retryable else NEW_FILE)
    await rss_utils.rss_monitor()
    assert resolve.await_count == 1
    clock[0] = 400
    await rss_utils.rss_monitor()
    assert _bot.rss_dict["Show"]["last_feed"] == NEW_FILE
    assert send.await_count == int(retryable)
    if retryable:
        delivery_pacing.assert_awaited_once_with(1)
    else:
        delivery_pacing.assert_not_awaited()
