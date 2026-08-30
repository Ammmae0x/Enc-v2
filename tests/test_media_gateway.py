"""
Tests for Temporary Media Gateway (server and token store).
"""

import asyncio
import os
import tempfile
import pytest
import aiohttp
from bot.media_gateway import token_store, handle_media, handle_health
from bot.media_gateway.server import MediaGatewayService


@pytest.fixture
def temp_media_file():
    """Create a temporary dummy media file for testing."""
    content = b"0123456789" * 1024  # 10 KB dummy content
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(content)
        filepath = f.name

    yield filepath, content

    if os.path.exists(filepath):
        try:
            os.remove(filepath)
        except Exception:
            pass


@pytest.mark.asyncio
async def test_token_store_lifecycle(temp_media_file):
    filepath, _ = temp_media_file

    # Create token
    entry = await token_store.create_token(
        job_id="job_123",
        filepath=filepath,
        consumers={"turbo", "dood"},
        ttl_seconds=10,
    )
    assert entry.token is not None
    assert entry.is_valid is True
    assert entry.consumers == {"turbo", "dood"}

    # Retrieve token
    retrieved = await token_store.get_token(entry.token)
    assert retrieved is not None
    assert retrieved.job_id == "job_123"
    assert retrieved.filepath == os.path.abspath(filepath)

    # Release one consumer
    all_done = await token_store.release_consumer(entry.token, "turbo")
    assert all_done is False
    assert entry.consumers == {"dood"}

    # Release last consumer
    all_done = await token_store.release_consumer(entry.token, "dood")
    assert all_done is True
    assert entry.consumers == set()

    # Revoke token
    revoked = await token_store.revoke_token(entry.token)
    assert revoked is True
    assert await token_store.get_token(entry.token) is None


@pytest.mark.asyncio
async def test_token_store_expiration(temp_media_file):
    filepath, _ = temp_media_file
    entry = await token_store.create_token(
        job_id="job_exp",
        filepath=filepath,
        ttl_seconds=1,
    )
    assert entry.is_valid is True
    await asyncio.sleep(1.1)
    assert entry.is_valid is False
    assert await token_store.get_token(entry.token) is None


@pytest.mark.asyncio
async def test_media_gateway_full_get(temp_media_file, aiohttp_server):
    filepath, content = temp_media_file
    entry = await token_store.create_token(
        job_id="job_get",
        filepath=filepath,
        consumers={"turbo"},
        ttl_seconds=60,
    )

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    url = f"{server.make_url('/media')}/{entry.token}/sample.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            assert resp.status == 200
            assert resp.headers.get("Accept-Ranges") == "bytes"
            assert resp.headers.get("Content-Type") == "video/mp4"
            assert int(resp.headers.get("Content-Length")) == len(content)
            data = await resp.read()
            assert data == content


@pytest.mark.asyncio
async def test_media_gateway_head(temp_media_file, aiohttp_server):
    filepath, content = temp_media_file
    entry = await token_store.create_token(
        job_id="job_head",
        filepath=filepath,
        consumers={"dood"},
        ttl_seconds=60,
    )

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    url = f"{server.make_url('/media')}/{entry.token}/sample.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.head(url) as resp:
            assert resp.status == 200
            assert resp.headers.get("Accept-Ranges") == "bytes"
            assert int(resp.headers.get("Content-Length")) == len(content)
            data = await resp.read()
            assert len(data) == 0


@pytest.mark.asyncio
async def test_media_gateway_range_request(temp_media_file, aiohttp_server):
    filepath, content = temp_media_file
    entry = await token_store.create_token(
        job_id="job_range",
        filepath=filepath,
        consumers={"turbo"},
        ttl_seconds=60,
    )

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    url = f"{server.make_url('/media')}/{entry.token}/sample.mp4"
    total_len = len(content)

    # 1. Test bytes=0-499
    async with aiohttp.ClientSession() as session:
        headers = {"Range": "bytes=0-499"}
        async with session.get(url, headers=headers) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Range") == f"bytes 0-499/{total_len}"
            assert int(resp.headers.get("Content-Length")) == 500
            data = await resp.read()
            assert data == content[0:500]

    # 2. Test middle range bytes=500-999
    async with aiohttp.ClientSession() as session:
        headers = {"Range": "bytes=500-999"}
        async with session.get(url, headers=headers) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Range") == f"bytes 500-999/{total_len}"
            assert int(resp.headers.get("Content-Length")) == 500
            data = await resp.read()
            assert data == content[500:1000]

    # 3. Test suffix range bytes=-200
    async with aiohttp.ClientSession() as session:
        headers = {"Range": "bytes=-200"}
        async with session.get(url, headers=headers) as resp:
            assert resp.status == 206
            start_exp = total_len - 200
            assert resp.headers.get("Content-Range") == f"bytes {start_exp}-{total_len - 1}/{total_len}"
            assert int(resp.headers.get("Content-Length")) == 200
            data = await resp.read()
            assert data == content[-200:]


@pytest.mark.asyncio
async def test_media_gateway_invalid_range(temp_media_file, aiohttp_server):
    filepath, content = temp_media_file
    entry = await token_store.create_token(
        job_id="job_inv_range",
        filepath=filepath,
        ttl_seconds=60,
    )

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    url = f"{server.make_url('/media')}/{entry.token}/sample.mp4"
    total_len = len(content)

    async with aiohttp.ClientSession() as session:
        headers = {"Range": f"bytes={total_len + 500}-{total_len + 600}"}
        async with session.get(url, headers=headers) as resp:
            assert resp.status == 416
            assert resp.headers.get("Content-Range") == f"bytes */{total_len}"


@pytest.mark.asyncio
async def test_media_gateway_invalid_token(aiohttp_server):
    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    url = f"{server.make_url('/media')}/nonexistent_token_123/video.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            assert resp.status == 404


@pytest.mark.asyncio
async def test_media_gateway_revoked_token(temp_media_file, aiohttp_server):
    filepath, _ = temp_media_file
    entry = await token_store.create_token(
        job_id="job_rev",
        filepath=filepath,
        ttl_seconds=60,
    )
    await token_store.revoke_token(entry.token)

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    url = f"{server.make_url('/media')}/{entry.token}/sample.mp4"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            assert resp.status == 404


@pytest.mark.asyncio
async def test_media_gateway_path_traversal_prevention(temp_media_file, aiohttp_server):
    filepath, content = temp_media_file
    entry = await token_store.create_token(
        job_id="job_path_trav",
        filepath=filepath,
        ttl_seconds=60,
    )

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)

    # Attempt path traversal in the filename part of the URL
    url = f"{server.make_url('/media')}/{entry.token}/../../../../etc/passwd"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            # Token resolves strictly to the approved file, not arbitrary filesystem
            if resp.status == 200:
                data = await resp.read()
                assert data == content  # Delivered the approved file, NOT etc/passwd!


@pytest.mark.asyncio
async def test_media_gateway_concurrent_streaming(temp_media_file, aiohttp_server):
    filepath, content = temp_media_file
    entry = await token_store.create_token(
        job_id="job_conc",
        filepath=filepath,
        consumers={"turbo", "dood"},
        ttl_seconds=60,
    )

    gw = MediaGatewayService()
    server = await aiohttp_server(gw.app)
    url = f"{server.make_url('/media')}/{entry.token}/sample.mp4"

    async def _fetch(offset, size):
        headers = {"Range": f"bytes={offset}-{offset + size - 1}"}
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as resp:
                assert resp.status == 206
                data = await resp.read()
                assert data == content[offset : offset + size]

    # Run 5 concurrent chunk downloads
    tasks = [
        _fetch(0, 1000),
        _fetch(1000, 1000),
        _fetch(2000, 1000),
        _fetch(3000, 1000),
        _fetch(4000, 1000),
    ]
    await asyncio.gather(*tasks)

    # After reads finish, reader count returns to 0
    token_obj = await token_store.get_token(entry.token)
    assert token_obj.active_readers == 0
