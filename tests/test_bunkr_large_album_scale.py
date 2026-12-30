import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import pytest

from bot.workers.handlers import queue_enqueue_collection as collection
from bot.utils import filehost_extractors as filehosts
from bot.utils import ytdlp_utils
from bot.utils import ytdlp_worker


def test_bunkr_advanced_large_album_pagination():
    ie = filehosts.BunkrAlbumIE()
    ie.set_downloader(SimpleNamespace(params={"playlistend": 7501}))

    def page(url, *args, **kwargs):
        page_number = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
        cards = "".join(
            f'<div class="theItem"><span class="type-Video"></span><a href="/f/V{i}"></a></div>'
            for i in range((page_number - 1) * 100, page_number * 100)
        )
        return f'<h1>Album</h1>{cards}<a href="/a/example?page=75">75</a>'

    ie._download_album_page = page
    result = ie._real_extract("https://bunkr.cr/a/example?advanced=1")
    entries = list(result["entries"])
    assert len(entries) == len({entry["id"] for entry in entries}) == 7500
    assert ytdlp_utils.MAX_PLAYLIST_ITEMS_LIMIT == 50000


def test_bunkr_album_rejects_oversized_page():
    ie = filehosts.BunkrAlbumIE()
    body = BytesIO(b"x" * (4 * 1024 * 1024 + 1))
    ie._request_webpage = lambda *args, **kwargs: body
    with pytest.raises(filehosts.ExtractorError, match="4 MiB"):
        ie._download_album_page("https://bunkr.cr/a/example", "example", note="", headers={})
    assert body.closed


def test_large_worker_result_is_split_into_messages(monkeypatch):
    events = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload, **kw: events.append((kind, payload)))

    class FakeYDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {"_type": "playlist", "entries": [
                {"url": f"https://bunkr.cr/f/V{i}", "id": f"V{i}", "extractor": "Bunkr"}
                for i in range(7500)
            ]}

    ytdlp_worker._run_extract(FakeYDL, {"url": "https://bunkr.cr/a/example", "max_items": 7500})
    batches = [payload["items"] for kind, payload in events if kind == "items"]
    assert len(batches) == 15
    assert sum(map(len, batches)) == 7500
    assert events[-1][0] == "result"


def test_worker_batch_size_is_limited_by_bytes(monkeypatch):
    events = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload, **kw: events.append((kind, payload)))

    class FakeYDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {"_type": "playlist", "entries": [
                {"url": f"https://example.com/{i}?q=" + "x" * 6000, "id": str(i)}
                for i in range(300)
            ]}

    ytdlp_worker._run_extract(FakeYDL, {"url": "https://example.com/list", "max_items": 300})
    batches = [payload["items"] for kind, payload in events if kind == "items"]
    assert len(batches) > 1
    assert sum(map(len, batches)) == 300
    assert all(len(json.dumps(batch).encode()) <= 1024 * 1024 for batch in batches)


@pytest.mark.asyncio
async def test_worker_collection_batches_reach_parent():
    stream = asyncio.StreamReader()
    stream.feed_data((json.dumps({"type": "items", "items": [{"id": "one"}]}) + "\n").encode())
    stream.feed_data((json.dumps({"type": "result", "items": []}) + "\n").encode())
    stream.feed_eof()
    proc = SimpleNamespace(stdout=stream, wait=AsyncMock(return_value=0))
    batches, results = [], []
    assert await ytdlp_utils._authorize(proc, on_progress=batches.append, on_result=results.append) == 0
    assert batches[0]["items"] == [{"id": "one"}]
    assert results[0]["type"] == "result"


@pytest.mark.asyncio
async def test_collection_commits_bounded_batches(monkeypatch):
    commit = AsyncMock(side_effect=lambda items, **kwargs: (len(items), 0, True))
    progress = AsyncMock()
    monkeypatch.setattr(collection, "_enqueue_yt_collection_batch", commit)
    result = await collection._enqueue_yt_collection_items(
        [{} for _ in range(1201)], chat_id=1, user_id=2, base_msg_id=3,
        options={}, on_progress=progress,
    )
    assert result == (1201, 0, True)
    assert [len(call.args[0]) for call in commit.await_args_list] == [500, 500, 201]
    assert progress.await_args_list[-1].args == (1201, 0, 1201, 1201)


@pytest.mark.asyncio
async def test_collection_failure_preserves_committed_batch_count(monkeypatch):
    commit = AsyncMock(side_effect=[(500, 0, True), (0, 0, False)])
    monkeypatch.setattr(collection, "_enqueue_yt_collection_batch", commit)
    result = await collection._enqueue_yt_collection_items(
        [{} for _ in range(1200)], chat_id=1, user_id=2, base_msg_id=3, options={}
    )
    assert result == (500, 0, False)
    assert commit.await_count == 2


@pytest.mark.asyncio
async def test_collection_cancellation_stops_following_batches(monkeypatch):
    commit = AsyncMock(side_effect=lambda items, **kwargs: (len(items), 0, True))
    monkeypatch.setattr(collection, "_enqueue_yt_collection_batch", commit)

    async def cancel_after_first(*args):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await collection._enqueue_yt_collection_items(
            [{} for _ in range(1200)], chat_id=1, user_id=2, base_msg_id=3,
            options={}, on_progress=cancel_after_first,
        )
    assert commit.await_count == 1
