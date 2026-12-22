"""A returned download path is not a complete cache hit if its size differs."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize(("expected_size", "payload", "should_cache"), [
    (10, b"short", False),
    (10, b"0123456789", True),
    (None, b"unknown", True),
    (5, b"too-long", False),
])
async def test_prefetch_only_publishes_complete_known_size(
    tmp_path, monkeypatch, expected_size, payload, should_cache,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    active, target = (1, 1), (1, 2)

    def entry(name):
        return [name, (1, None), ("v1", None, ("tg", "None"), None, (False, None))]

    monkeypatch.setattr(_bot, "queue", {active: entry("active.mkv"), target: entry("target.mkv")})
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(conf, "CACHE_DL", False)
    monkeypatch.setattr(dl_helpers.einfo, "queue_id", active)
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(manager, "has_disk_budget", lambda *a, **kw: True)
    for name in ("_cache_task", "_cache_dl_path", "_cache_stage_path", "_cache_target_qid",
                 "_cache_run_token", "_cache_progress_slot", "_self_cached_qid"):
        monkeypatch.setattr(dl_helpers, name, None)
    monkeypatch.setattr(dl_helpers, "_cache_spawning", False)
    monkeypatch.setattr(dl_helpers, "_prefetch_heartbeats", {})
    media = SimpleNamespace(file_id="synthetic", file_size=expected_size)
    monkeypatch.setattr(dl_helpers.tg_gate, "execute", AsyncMock(
        return_value=SimpleNamespace(empty=False, text=None, video=media, document=None)
    ))
    monkeypatch.setattr(dl_helpers, "_wait_prefetch_memory", AsyncMock(return_value=True))

    @asynccontextmanager
    async def slot(**kwargs):
        yield

    async def fake_download(*, file_name, **kwargs):
        Path(file_name).write_bytes(payload)
        return file_name

    monkeypatch.setattr(dl_helpers.tg_gate, "media_download_slot", slot)
    monkeypatch.setattr(dl_helpers.pyro, "download_media", fake_download)
    await dl_helpers.cache_dl(active_queue_id=active)
    task = dl_helpers._cache_task
    assert task is not None
    await asyncio.wait_for(task, timeout=3)

    assert manager.has_ready(target) is should_cache
    if should_cache:
        assert Path(manager.ready[target]["ready_path"]).read_bytes() == payload
    else:
        assert not list((tmp_path / "downloads" / ".prefetch").glob("*.ready"))
        assert not list((tmp_path / "downloads" / ".prefetch").glob("*.part"))
        assert not _bot.cached
