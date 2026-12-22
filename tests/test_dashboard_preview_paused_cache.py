"""Avoid redundant FFmpeg preview work while an unchanged local job is paused."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.web import media


async def test_paused_preview_reuses_unchanged_frame_but_manual_refresh_still_works(tmp_path, monkeypatch):
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"synthetic")
    clock = SimpleNamespace(now=100.0)
    encoder = SimpleNamespace(_input_file=str(source), _is_paused=True, _progress_state=SimpleNamespace(get_processed_seconds=lambda: 3.9))
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    monkeypatch.setattr(media, "time", SimpleNamespace(monotonic=lambda: clock.now))
    frame = AsyncMock(side_effect=lambda path, seconds: f"jpeg-{seconds}-{clock.now}".encode())
    monkeypatch.setattr(media, "frame", frame)
    auto = SimpleNamespace(query={})
    first = await media.preview(auto)
    clock.now += 10
    second = await media.preview(auto)
    assert first.body == second.body
    assert frame.await_count == 1, "No repeated FFmpeg extraction for a paused, unchanged picture"
    manual = await media.preview(SimpleNamespace(query={"fresh": "1"}))
    assert manual.body != first.body
    assert frame.await_count == 2
    # An actual file change defeats the paused optimization.
    source.write_bytes(b"changed-content")
    clock.now += 1
    changed = await media.preview(auto)
    assert changed.body != manual.body
    assert frame.await_count == 3
    # On resume, the normal TTL still applies even at the same second.
    encoder._is_paused = False
    clock.now += 10
    resumed = await media.preview(auto)
    assert resumed.body != changed.body
    assert frame.await_count == 4
