"""History can play the saved encoded file and its recorded Telegram source."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web import api, media, ops, server


@pytest.fixture
def history_row(monkeypatch):
    row = {"output_chat": -1001, "output_msg": 81, "source_chat": "-1002", "source_msg": "26",
           "name": "encoded.mkv", "timestamp": 10, "input_bytes": 10, "output_bytes": 7}
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    monkeypatch.setattr(media, "slots", asyncio.BoundedSemaphore(2))
    return row


async def test_original_and_encoded_are_distinct_recorded_media(history_row, monkeypatch):
    encoded = NS(file_size=7, file_name="encoded.mkv", mime_type="video/x-matroska", data=b"ENCODED")
    alternate = NS(file_size=6, file_name="source-compatible.mp4", mime_type="video/mp4", codec="avc1",
                   width=640, height=360, data=b"ALT123")
    original = NS(file_size=10, file_name="source.mp4", mime_type="video/mp4", data=b"ORIGINAL00",
                  alternative_videos=[alternate])

    async def lookup(_fn, chat, msg, **kwargs):
        return NS(video={(-1001, 81): encoded, (-1002, 26): original}[(chat, msg)])

    execute = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(media.tg_gate, "execute", execute)
    monkeypatch.setattr(media, "CHUNK", 4)

    async def stream(item, offset=0, limit=1):
        for i in range(offset, offset + limit):
            yield item.data[i*4:(i+1)*4]

    monkeypatch.setattr(media.pyro, "stream_media", stream)
    async with TestClient(TestServer(server.create_app("test-only")),
                          headers={"Authorization": "Bearer test-only"}) as client:
        url = "/api/media/stream/" + media.history_id(history_row)
        response = await client.get(url)
        assert await response.read() == encoded.data
        response = await client.get(url + "?source=original", headers={"Range": "bytes=2-5"})
        assert response.status == 206 and response.content_type == "video/mp4"
        assert response.headers["Content-Range"] == "bytes 2-5/10"
        assert await response.read() == b"IGIN"
        response = await client.head(url + "?source=original")
        assert response.content_length == 10
        response = await client.get(url + "?source=original&download=1")
        assert "source.mp4" in response.headers["Content-Disposition"]
        assert await response.read() == original.data
        response = await client.get(url + "?source=original&compatible=1")
        assert await response.read() == alternate.data
    assert [c.args[1:3] for c in execute.await_args_list] == [(-1001,81),(-1002,26),(-1002,26),(-1002,26),(-1002,26)]


@pytest.mark.parametrize("chat,msg", [(None, None), ("-1002", None), (True, 3), ("-1002", "invalid"), ("https://example.invalid", 3)])
async def test_unavailable_original_reference_does_not_fetch(history_row, monkeypatch, chat, msg):
    history_row.update(source_chat=chat, source_msg=msg)
    execute = AsyncMock()
    monkeypatch.setattr(media.tg_gate, "execute", execute)
    async with TestClient(TestServer(server.create_app("test-only")),
                          headers={"Authorization": "Bearer test-only"}) as client:
        result = await client.head("/api/media/stream/" + media.history_id(history_row) + "?source=original")
        assert result.status == 404
    execute.assert_not_awaited()


def test_history_exposes_source_reference_presence_without_raw_locator(history_row):
    item = ops.history_snapshot({}, api.HISTORY_KEYS)["items"][0]
    assert item["has_original_source"] is True
    assert "source_chat" not in item and "source_msg" not in item
    history_row["source_msg"] = None
    assert ops.history_snapshot({}, api.HISTORY_KEYS)["items"][0]["has_original_source"] is False
