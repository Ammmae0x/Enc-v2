"""The fresh-frame throttle must not reuse a later frame after encoding restarts."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.web import media


async def test_fresh_preview_reextracts_immediately_if_progress_rewinds(monkeypatch, tmp_path):
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"synthetic")
    clock = SimpleNamespace(now=100.0, sec=6.7)
    encoder = SimpleNamespace(_input_file=str(source), _progress_state=SimpleNamespace(get_processed_seconds=lambda: clock.sec))
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    monkeypatch.setattr(media, "time", SimpleNamespace(monotonic=lambda: clock.now))
    frame = AsyncMock(side_effect=lambda path, seconds: f"jpeg-{seconds}".encode())
    monkeypatch.setattr(media, "frame", frame)
    request = SimpleNamespace(query={"fresh": "1"})
    first = await media.preview(request)
    assert first.headers["X-Frame-Seconds"] == "6"
    clock.now += 0.2
    clock.sec = 1.9
    second = await media.preview(request)
    assert second.headers["X-Frame-Seconds"] == "1"
    assert second.body == b"jpeg-1"
    assert frame.await_count == 2
    clock.now += 0.2
    clock.sec = 2.5
    third = await media.preview(request)
    assert third.headers["X-Frame-Seconds"] == "1", "Normal forward progress still uses the short throttle"
    assert frame.await_count == 2
