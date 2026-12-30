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
async def test_direct_range_fallback_requires_full_response(tmp_path, monkeypatch, fallback_status):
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
            # Force the validated range path to abandon an invalid interval.
            yield FakeResp(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-0/1"}, b"", original_size)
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
