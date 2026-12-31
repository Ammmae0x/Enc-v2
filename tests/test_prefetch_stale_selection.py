"""A metadata lookup must not launch caching for a stale queue selection."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils.queue_utils import bump_queue_version
from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "reordered", "appended", "new_active", "draining", "unchanged"])
async def test_prefetch_rechecks_queue_after_message_resolution(tmp_path, monkeypatch, change):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    active, target, other = (1, 1), (1, 2), (1, 3)

    def entry(name):
        return [name, (1, None), ("v1", None, ("tg", "None"), None, (False, None))]

    monkeypatch.setattr(_bot, "queue", {
        active: entry("active.mkv"), target: entry("target.mkv"), other: entry("other.mkv"),
    })
    monkeypatch.setattr(_bot, "queue_meta", {target: {"size_bytes": 1024}})
    monkeypatch.setattr(_bot, "queue_version", 1)
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(dl_helpers.einfo, "queue_id", active)
    monkeypatch.setattr(dl_helpers, "prefetch_manager", dl_helpers.PrefetchManager())
    monkeypatch.setattr(dl_helpers.prefetch_manager, "has_disk_budget", lambda *a, **kw: True)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(dl_helpers, "_cache_spawning", False)
    monkeypatch.setattr(dl_helpers, "download2", AsyncMock())
    selector = Mock(wraps=dl_helpers._next_prefetch_target)
    monkeypatch.setattr(dl_helpers, "_next_prefetch_target", selector)

    fetching = asyncio.Event()
    release = asyncio.Event()

    async def get_message(*args, **kwargs):
        fetching.set()
        await release.wait()
        return SimpleNamespace(empty=False, text=None, video=SimpleNamespace(file_id="synthetic", file_size=1024))

    monkeypatch.setattr(dl_helpers.tg_gate, "execute", get_message)
    task = asyncio.create_task(dl_helpers.cache_dl(active_queue_id=active))
    try:
        await asyncio.wait_for(fetching.wait(), 5)
        if change == "removed":
            _bot.queue.pop(target)
            bump_queue_version()
        elif change == "reordered":
            job = _bot.queue.pop(target)
            _bot.queue[target] = job
            bump_queue_version()
        elif change == "appended":
            _bot.queue[(1, 4)] = entry("tail.mkv")
            bump_queue_version()
        elif change == "new_active":
            dl_helpers.einfo.queue_id = target
        elif change == "draining":
            _bot.draining = True
    finally:
        release.set()
        await asyncio.wait_for(task, 5)
    if change in ("unchanged", "appended"):
        assert dl_helpers.download2.await_count == 1
        assert dl_helpers.download2.await_args.kwargs["target_qid"] == target
    else:
        dl_helpers.download2.assert_not_awaited()
    if change == "unchanged":
        assert selector.call_count == 1
    assert not dl_helpers._cache_spawning
