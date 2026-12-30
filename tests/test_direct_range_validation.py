import asyncio
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.workers.downloaders import download  # noqa: F401
from bot.workers.downloaders.download_direct import DirectHTTP, _valid_content_range


@pytest.mark.parametrize(
    ("header", "valid"),
    [
        ("bytes 100-199/1000", True),
        ("Bytes 100-199/1000", True),
        ("bytes 0-99/1000", False),
        ("bytes 100-200/1000", False),
        ("bytes 100-199/1001", False),
        ("bytes 100-199/*", False),
        ("bytes */1000", False),
        ("bytes 100-199/1000 trailing", False),
        ("Bytes 000100-00199/001000", True),
        ("bytes ١٠٠-199/1000", False),
        ("bytes " + "9" * 4500 + "-199/1000", False),
        (None, False),
    ],
)
def test_content_range_must_match_requested_interval(header, valid):
    assert _valid_content_range(header, 100, 199, 1000) is valid


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_status", [206, 302, 200])
@pytest.mark.parametrize("encoded_range", [False, True])
async def test_direct_range_fallback_requires_full_response(tmp_path, monkeypatch, fallback_status, encoded_range):
    from bot.config import conf
    from bot.utils import http_pool, transfer_watchdog, ytdlp_utils
    from bot.web import intake
    from bot.workers.downloaders.download import Downloader

    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "downloads"
    folder.mkdir()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))
    monkeypatch.setattr(ytdlp_utils, "effective_range_connections", lambda *a, **kw: 2)
    monkeypatch.setattr(transfer_watchdog, "transfer_limit", lambda _n: 2)
    monkeypatch.setattr(transfer_watchdog, "advance", lambda _n: None)

    original_size = 8 << 20
    body = b"\x00\x00\x00\x18ftypisom" + b"A" * 52
    full_calls = 0

    class FakeResp:
        def __init__(self, status, headers, data, length):
            self.status = status
            self.headers = headers
            self.content_length = length
            self.content = self
            self.data = data

        def raise_for_status(self):
            return None  # 2xx and 3xx do not raise

        def close(self):
            return None

        async def iter_chunked(self, _size):
            if self.data:
                yield self.data

    @asynccontextmanager
    async def fake_get(_url, headers, **_kwargs):
        nonlocal full_calls
        if "Range" in headers:
            assert headers["Accept-Encoding"] == "identity"
            if encoded_range:
                interval = headers["Range"].removeprefix("bytes=")
                yield FakeResp(206, {"Content-Range": f"bytes {interval}/{original_size}", "Content-Encoding": "gzip"}, b"", original_size)
            else:
                yield FakeResp(206, {"Content-Range": "bytes 0-0/1"}, b"", original_size)
        else:
            full_calls += 1
            if full_calls == 1:
                yield FakeResp(200, {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}, b"", original_size)
            else:
                yield FakeResp(fallback_status, {"Content-Type": "video/mp4"}, body, len(body))

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=fake_get)))
    url = "https://example.invalid/neutral.mp4"
    downloader = Downloader(sender=1, uri=url, folder="downloads/")
    if fallback_status != 200:
        with pytest.raises(RuntimeError, match=f"HTTP fallback returned status {fallback_status}"):
            await DirectHTTP._fetch_http(downloader, url, "neutral.mp4", None)
        assert not list(folder.iterdir())
    else:
        result = await DirectHTTP._fetch_http(downloader, url, "neutral.mp4", None)
        assert result.is_complete
        assert result.total_length == len(body)
        assert (folder / "neutral.mp4").read_bytes() == body
    assert full_calls == 2



@pytest.mark.parametrize("ranged", [True, False])
async def test_direct_download_cleans_up_when_open_completes_during_cancellation(tmp_path, monkeypatch, ranged):
    from bot.config import conf
    from bot.utils import http_pool, transfer_watchdog, ytdlp_utils
    from bot.web import intake
    from bot.workers.downloaders import download

    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda url, **kw: url))
    monkeypatch.setattr(ytdlp_utils, "effective_range_connections", lambda *a, **kw: 2)
    monkeypatch.setattr(transfer_watchdog, "transfer_limit", lambda _n: 2)
    opened = asyncio.Event()
    real_file_io = download.file_io
    handles = []

    async def file_io(operation, *args, **kwargs):
        result = await real_file_io(operation, *args, **kwargs)
        if operation.__name__ == "open_part":
            handles.extend(cell.cell_contents for cell in operation.__closure__ or ()
                           if isinstance(cell.cell_contents, int) or hasattr(cell.cell_contents, "closed"))
            opened.set()
            await asyncio.Future()
        return result

    @asynccontextmanager
    async def fake_get(*args, **kwargs):
        yield SimpleNamespace(
            status=200, content_length=8 << 20,
            headers={"Accept-Ranges": "bytes"} if ranged else {},
            raise_for_status=lambda: None, close=lambda: None,
        )

    monkeypatch.setattr(download, "file_io", file_io)
    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=fake_get)))
    url = "https://example.invalid/neutral.mp4"
    downloader = download.Downloader(sender=1, uri=url, folder=str(tmp_path))
    task = asyncio.create_task(DirectHTTP._fetch_http(downloader, url, "neutral.mp4", None))
    await asyncio.wait_for(opened.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(handles) == 1
    if ranged:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(handles[0])
    else:
        assert handles[0].closed
    assert list(tmp_path.iterdir()) == []
