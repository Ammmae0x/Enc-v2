"""History media is bounded while queued, and duplicate thumbs share work."""
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from bot.config import _bot
from bot.web import media, server


@pytest.fixture
async def history_client(monkeypatch):
    row = {"output_chat": -100, "output_msg": 81, "name": "clip.mkv"}
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    monkeypatch.setattr(media, "thumbs", OrderedDict())
    monkeypatch.setattr(media, "slots", asyncio.BoundedSemaphore(2))
    monkeypatch.setattr(media, "MEDIA_SLOT_TIMEOUT", 0.05, raising=False)
    monkeypatch.setattr(media, "MEDIA_HEAD_SLOT_TIMEOUT", 0.05, raising=False)
    async with TestClient(TestServer(server.create_app("test-only")),
                          headers={"Authorization": "Bearer test-only"}) as client:
        yield client, media.history_id(row)


def media_item():
    picture = NS(file_id="thumb", file_size=100, width=16, height=24)
    return NS(video=NS(file_size=1024, mime_type="video/mp4", file_name="clip.mp4",
                       thumbs=[picture]))


def jpeg():
    output = BytesIO()
    Image.new("RGB", (16, 24), "red").save(output, format="JPEG")
    return output.getvalue()


async def test_busy_head_and_thumbnail_return_with_bounded_admission(history_client, monkeypatch):
    client, key = history_client
    execute = AsyncMock(return_value=media_item())
    monkeypatch.setattr(media.tg_gate, "execute", execute)
    async with media.slots, media.slots:
        async with asyncio.timeout(0.5):
            response = await client.head("/api/media/stream/" + key)
        assert response.status == 503
        assert response.headers.get("Retry-After") == "2"
        async with asyncio.timeout(0.5):
            response = await client.get("/api/media/thumb/" + key)
        assert response.status == 503
        execute.assert_not_awaited()
        media._cache_thumbnail(key, jpeg(), "image/jpeg")
        response = await client.get("/api/media/thumb/" + key)
        assert response.status == 200 and await response.read() == jpeg()
    assert media.slots._value == 2


async def test_busy_telegram_gate_releases_already_acquired_web_slot(history_client, monkeypatch):
    _, key = history_client
    exited = asyncio.Event()

    @asynccontextmanager
    async def busy_gate():
        try:
            await asyncio.Event().wait()
            yield
        finally:
            exited.set()

    monkeypatch.setattr(media.tg_gate, "media_download_slot", busy_gate)
    execute = AsyncMock()
    monkeypatch.setattr(media.tg_gate, "execute", execute)
    request = NS(match_info={"kind": "stream", "history_id": key}, method="HEAD")
    with pytest.raises(web.HTTPServiceUnavailable):
        await asyncio.wait_for(media.telegram(request), 0.5)
    assert exited.is_set()
    assert media.slots._value == 2
    execute.assert_not_awaited()


async def test_concurrent_duplicate_thumbnails_share_one_telegram_fetch(history_client, monkeypatch):
    client, key = history_client
    monkeypatch.setattr(media, "MEDIA_SLOT_TIMEOUT", 1.0, raising=False)
    started, release = asyncio.Event(), asyncio.Event()
    async def get_item(*args, **kwargs):
        started.set()
        await release.wait()
        return media_item()
    execute = AsyncMock(side_effect=get_item)
    monkeypatch.setattr(media.tg_gate, "execute", execute)
    downloads = []
    async def stream(picture, **kwargs):
        downloads.append(picture.file_id)
        yield jpeg()
    monkeypatch.setattr(media.pyro, "stream_media", stream)
    path = "/api/media/thumb/" + key
    first = asyncio.create_task(client.get(path))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(client.get(path))
    await asyncio.sleep(0.05)
    release.set()
    responses = await asyncio.gather(first, second)
    for response in responses:
        assert response.status == 200
        assert await response.read() == jpeg()
    assert execute.await_count == 1
    assert downloads == ["thumb"]
    assert media.slots._value == 2
    assert not media._thumb_locks


@pytest.mark.parametrize("cancel", [False, True])
async def test_duplicate_timeout_or_cancel_never_releases_owners_lock(history_client, monkeypatch, cancel):
    _, key = history_client
    if cancel:
        monkeypatch.setattr(media, "MEDIA_SLOT_TIMEOUT", 1.0)
    started, release = asyncio.Event(), asyncio.Event()

    async def get_item(*args, **kwargs):
        started.set()
        await release.wait()
        return media_item()

    execute = AsyncMock(side_effect=get_item)
    monkeypatch.setattr(media.tg_gate, "execute", execute)

    async def stream(picture, **kwargs):
        yield jpeg()

    monkeypatch.setattr(media.pyro, "stream_media", stream)
    request = NS(match_info={"history_id": key, "kind": "thumb"}, method="GET")
    first = asyncio.create_task(media.telegram(request))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(media.telegram(request))
    await asyncio.sleep(0)
    assert media._thumb_locks[key].users == 2
    if cancel:
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
    else:
        with pytest.raises(web.HTTPServiceUnavailable):
            await asyncio.wait_for(second, 0.5)
    assert media._thumb_locks[key].users == 1
    assert not first.done()
    assert execute.await_count == 1
    release.set()
    response = await asyncio.wait_for(first, 1)
    assert response.body == jpeg()
    assert not media._thumb_locks
    assert media.slots._value == 2


async def test_failed_thumbnail_fetch_does_not_cache_or_leak_key_lock(history_client, monkeypatch):
    client, key = history_client
    execute = AsyncMock(side_effect=[NS(video=None, document=None), media_item()])
    monkeypatch.setattr(media.tg_gate, "execute", execute)

    async def stream(picture, **kwargs):
        yield jpeg()

    monkeypatch.setattr(media.pyro, "stream_media", stream)
    path = "/api/media/thumb/" + key
    response = await client.get(path)
    assert response.status == 404 and not media._thumb_locks and key not in media.thumbs
    response = await client.get(path)
    assert response.status == 200 and await response.read() == jpeg()
    assert execute.await_count == 2 and not media._thumb_locks


async def test_cancelled_thumbnail_keeps_slots_until_decode_finishes(history_client, monkeypatch):
    import threading

    _, key = history_client
    execute = AsyncMock(return_value=media_item())
    monkeypatch.setattr(media.tg_gate, "execute", execute)

    async def stream(picture, **kwargs):
        yield jpeg()

    monkeypatch.setattr(media.pyro, "stream_media", stream)
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def blocked_decode(data):
        loop.call_soon_threadsafe(started.set)
        try:
            if not release.wait(3):
                raise TimeoutError("synthetic decode did not resume")
            return "image/jpeg"
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(media, "_image_mime", blocked_decode)
    request = NS(match_info={"history_id": key, "kind": "thumb"}, method="GET")
    task = asyncio.create_task(media.telegram(request))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done(), "Pillow decode still owns the admission slots"
        assert media.slots._value == 1
        assert media._thumb_locks[key].lock.locked()
        with pytest.raises(web.HTTPServiceUnavailable):
            await asyncio.wait_for(media.telegram(request), 0.3)
        assert execute.await_count == 1
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), 1)

    assert media.slots._value == 2
    assert key not in media._thumb_locks
    assert key not in media.thumbs


async def test_reopened_watch_releases_disconnected_range_slots(monkeypatch):
    """Production AppRunner leaves handlers running after disconnect by default."""
    from aiohttp import ClientSession, TCPConnector

    row = {"output_chat": -100, "output_msg": 81, "name": "synthetic.webm"}
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    monkeypatch.setattr(media, "slots", asyncio.BoundedSemaphore(2))
    monkeypatch.setattr(media, "MEDIA_HEAD_SLOT_TIMEOUT", 0.5)
    monkeypatch.setattr(media, "STREAM_TIMEOUT", 10)
    started = asyncio.Event()
    released = asyncio.Event()
    stopped = asyncio.Event()
    count = 0
    closed_count = 0

    @asynccontextmanager
    async def gate():
        yield

    async def stream(item, **kwargs):
        nonlocal count, closed_count
        count += 1
        if count == 2:
            started.set()
        try:
            yield b"x" * 16
            await stopped.wait()
            yield b"x" * 1008
        finally:
            closed_count += 1
            if closed_count == 2:
                released.set()

    monkeypatch.setattr(media.tg_gate, "media_download_slot", gate)
    monkeypatch.setattr(media.tg_gate, "execute", AsyncMock(return_value=media_item()))
    monkeypatch.setattr(media.pyro, "stream_media", stream)

    runner = web.AppRunner(server.create_app("test-only"), access_log=None, shutdown_timeout=1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    host, port = runner.addresses[0]
    url = f"http://{host}:{port}/api/media/stream/{media.history_id(row)}"
    try:
        async with ClientSession(connector=TCPConnector(force_close=True),
                                 headers={"Authorization": "Bearer test-only"}) as client:
            stale = await asyncio.gather(*[
                client.get(url, headers={"Range": "bytes=0-1023"}) for _ in range(2)
            ])
            await asyncio.wait_for(started.wait(), 2)
            for response in stale:
                assert response.status == 206
                assert await response.content.readexactly(16) == b"x" * 16
                response.close()
            # A subsequent browser request should work while both old streams
            # are waiting, without waiting for the Telegram chunk timeout.
            async with client.head(url) as head:
                assert head.status == 200
            await asyncio.wait_for(released.wait(), 1)
            assert media.slots._value == 2
    finally:
        stopped.set()
        await runner.cleanup()
