"""RSS delivery chooses downloadable enclosures by relationship, not link order."""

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


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_link", [OLD_FILE, OLD_ARTICLE])
async def test_rss_delivers_atom_enclosure_and_keeps_existing_cursor(monkeypatch, saved_link):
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
