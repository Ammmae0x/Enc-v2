"""A feed changed during a fetch should not run the old delivery plan."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.utils import db_utils, rss_utils
from bot.web import intake


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "during_fetch"), [("toggle", True), ("delete", True), ("toggle", False)]
)
async def test_rss_monitor_drops_unsent_work_when_feed_changes(monkeypatch, action, during_fetch):
    old_url = "https://example.com/old.mkv"
    new_url = "https://example.com/new.mkv"
    newest_url = "https://example.com/newest.mkv"
    monkeypatch.setattr(conf, "RSS_CHAT", "-100123")
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    monkeypatch.setattr(
        _bot,
        "rss_dict",
        {
            "Show": {
                "link": "https://example.com/rss.xml",
                "last_feed": old_url,
                "last_title": "Old",
                "command": "/l",
                "chat": -100123,
                "direct": False,
                "paused": False,
            }
        },
    )

    async def change_feed():
        result = await intake.rss_action(
            action, {"title": "Show", "paused": True, "confirm": True}
        )
        assert result["ok"]

    async def fetch(_url):
        if during_fetch:
            await change_feed()
        return "<rss/>"

    async def deliver(_message, _chat):
        if not during_fetch:
            await change_feed()
        return object()

    async def parse(_parser, _html):
        return SimpleNamespace(
            entries=[
                {"title": "Newest", "link": newest_url},
                {"title": "New", "link": new_url},
                {"title": "Old", "link": old_url},
            ]
        )

    monkeypatch.setattr(rss_utils, "get_html", fetch)
    monkeypatch.setattr(rss_utils, "sync_to_async", parse)
    monkeypatch.setattr(rss_utils, "acquire_pause_lease", lambda **kw: "rss")
    monkeypatch.setattr(rss_utils, "release_pause_lease", AsyncMock())
    monkeypatch.setattr(rss_utils, "pause_rss_job", lambda: None)
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(rss_utils, "save2db2", AsyncMock(return_value=True))
    monkeypatch.setattr(
        intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **kw: url)
    )
    send = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(rss_utils, "send_rss", send)

    await rss_utils.rss_monitor()

    if during_fetch:
        send.assert_not_awaited()
        rss_utils.save2db2.assert_not_awaited()
    else:
        send.assert_awaited_once_with(f"/l {new_url}", -100123)
        rss_utils.save2db2.assert_awaited_once()
    if action == "toggle":
        assert _bot.rss_dict["Show"]["paused"] is True
        assert _bot.rss_dict["Show"]["last_feed"] == (old_url if during_fetch else new_url)
    else:
        assert "Show" not in _bot.rss_dict
