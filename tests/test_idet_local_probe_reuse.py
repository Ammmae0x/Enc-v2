"""Repeated interlace decisions reuse only completed, identical local file probes."""
import os
from unittest.mock import AsyncMock

import pytest

from bot.utils import media_sampling as ms


PROGRESSIVE = "Multi frame detection: TFF: 0 BFF: 0 Progressive: 150 Undetermined: 0"
INTERLACED = "Multi frame detection: TFF: 120 BFF: 0 Progressive: 10 Undetermined: 0"


@pytest.fixture(autouse=True)
def clean_idet_cache():
    cache = getattr(ms, "_IDET_CACHE", {})
    cache.clear()
    yield
    cache.clear()


async def test_same_unchanged_file_and_window_reuses_completed_negative_result(monkeypatch, tmp_path):
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"fixture")
    run = AsyncMock(return_value=PROGRESSIVE)
    monkeypatch.setattr(ms, "run", run)
    for _ in range(4):
        assert await ms.idet(str(source), 20) is False
    assert run.await_count == 1
    assert await ms.idet(str(source), 20, start_time=1) is False
    assert await ms.idet(str(source), 20, video_map="0:V:1") is False
    assert await ms.idet(str(source), 30) is False
    assert run.await_count == 4


async def test_replacement_does_not_reuse_even_with_same_size_and_mtime(monkeypatch, tmp_path):
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"first")
    before = source.stat()
    run = AsyncMock(side_effect=[PROGRESSIVE, INTERLACED])
    monkeypatch.setattr(ms, "run", run)
    assert await ms.idet(str(source), 20) is False
    replacement = tmp_path / "replacement.mkv"
    replacement.write_bytes(b"other")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(replacement, source)
    assert await ms.idet(str(source), 20) is True
    assert run.await_count == 2


@pytest.mark.parametrize("log", ["", "Multi frame detection: TFF: 0 BFF: 0 Progressive: 10"])
async def test_incomplete_probe_does_not_poison_later_result(monkeypatch, tmp_path, log):
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"fixture")
    run = AsyncMock(side_effect=[log, INTERLACED])
    monkeypatch.setattr(ms, "run", run)
    assert await ms.idet(str(source), 20) is False
    assert await ms.idet(str(source), 20) is True
    assert run.await_count == 2


async def test_file_changed_during_probe_is_not_cached(monkeypatch, tmp_path):
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"fixture")
    calls = 0

    async def run(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            source.write_bytes(b"modified while running")
            return PROGRESSIVE
        return INTERLACED

    monkeypatch.setattr(ms, "run", run)
    assert await ms.idet(str(source), 20) is False
    assert await ms.idet(str(source), 20) is True
    assert calls == 2


async def test_idet_cache_bounds_and_propagates_probe_failure(monkeypatch, tmp_path):
    run = AsyncMock(return_value=PROGRESSIVE)
    monkeypatch.setattr(ms, "run", run)
    source = tmp_path / "clip.mkv"
    source.write_bytes(b"fixture")
    for s in range(40):
        assert await ms.idet(str(source), 20, start_time=s) is False
    assert len(ms._IDET_CACHE) <= 32
    await ms.idet(str(source), 20)
    assert run.await_count == 41
    run.side_effect = [RuntimeError("failed"), INTERLACED]
    with pytest.raises(RuntimeError, match="failed"):
        await ms.idet(str(source), 20, start_time=100)
    assert await ms.idet(str(source), 20, start_time=100) is True
