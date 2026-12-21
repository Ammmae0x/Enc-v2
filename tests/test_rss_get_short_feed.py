"""The command should show all available entries when a feed is shorter than requested."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.workers.handlers import manage


@pytest.mark.parametrize(("count", "available"), [(5, 2), (5, 0), (1, 2)])
async def test_rss_get_reports_available_entries(monkeypatch, count, available):
    monkeypatch.setattr(_bot, "rss_dict", {"test": {"link": "https://example.org/feed"}})
    monkeypatch.setattr(manage, "user_is_owner", lambda _: True)
    items = [
        f"<item><title>Release {i}</title><link>https://example.org/item/{i}</link></item>"
        for i in range(1, available + 1)
    ]
    feed = f'<rss version="2.0"><channel>{"".join(items)}</channel></rss>'
    monkeypatch.setattr(manage, "get_html", AsyncMock(return_value=feed))
    monkeypatch.setattr(manage.asyncio, "sleep", AsyncMock())
    edit = AsyncMock()
    body = AsyncMock()
    event = SimpleNamespace(
        sender_id=1, reply=AsyncMock(return_value=SimpleNamespace(reply=body, edit=edit)),
    )

    async def call(fn, *args, **kwargs):
        return await fn(*args, **kwargs)

    monkeypatch.setattr(manage, "avoid_flood", call)
    await manage.rss_get(event, f"test {count}", None)

    shown = min(count, available)
    response = edit.await_args.args[0]
    if not shown:
        assert response == "No items found in <b>test</b>.", response
        body.assert_not_awaited()
    else:
        assert f"<b>{shown}</b> item(s)" in response
        assert "Release 1" in body.await_args.args[0]
        assert ("Release 2" in body.await_args.args[0]) == (shown == 2)
