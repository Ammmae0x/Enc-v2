"""A restored queue size hint must not override Telegram's current file size."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["video", "document"])
@pytest.mark.parametrize("resolved_size,expected_download", [(16, True), (100, False), (None, True)])
async def test_prefetch_revalidates_disk_budget_using_resolved_media_size(
    tmp_path, monkeypatch, kind, resolved_size, expected_download,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    active, target = (1, 1), (1, 2)

    def entry(name):
        return [name, (1, None), ("v1", None, ("tg", "None"), None, (False, None))]

    monkeypatch.setattr(_bot, "queue", {active: entry("active.mkv"), target: entry("target.mkv")})
    monkeypatch.setattr(_bot, "queue_meta", {target: {"size_bytes": 8}})
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(dl_helpers.einfo, "queue_id", active)
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(dl_helpers, "_cache_spawning", False)
    checked_sizes = []

    def budget(size, **kwargs):
        checked_sizes.append(size)
        return size <= 32

    monkeypatch.setattr(manager, "has_disk_budget", budget)
    media = SimpleNamespace(file_id="synthetic", file_size=resolved_size)
    message = SimpleNamespace(empty=False, text=None, video=None, document=None)
    setattr(message, kind, media)
    lookup = AsyncMock(return_value=message)
    download = AsyncMock()
    monkeypatch.setattr(dl_helpers.tg_gate, "execute", lookup)
    monkeypatch.setattr(dl_helpers, "download2", download)

    await dl_helpers.cache_dl(active_queue_id=active)
    lookup.assert_awaited_once()
    assert checked_sizes == [8, resolved_size if resolved_size else 8]
    if expected_download:
        download.assert_awaited_once()
        assert download.await_args.kwargs["target_qid"] == target
        assert download.await_args.kwargs["expected_bytes"] == (resolved_size or 0)
    else:
        download.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_file_size_rechecks_disk_after_lookup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    active, target = (1, 1), (1, 2)
    monkeypatch.setattr(_bot, "queue", {
        active: ["active.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))],
        target: ["target.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))],
    })
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(dl_helpers.einfo, "queue_id", active)
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(dl_helpers, "_cache_spawning", False)
    checked_sizes = []

    def budget(size, **kwargs):
        checked_sizes.append(size)
        return len(checked_sizes) == 1

    monkeypatch.setattr(manager, "has_disk_budget", budget)
    media = SimpleNamespace(file_id="synthetic", file_size=None)
    monkeypatch.setattr(dl_helpers.tg_gate, "execute", AsyncMock(return_value=SimpleNamespace(
        empty=False, text=None, video=media, document=None,
    )))
    download = AsyncMock()
    monkeypatch.setattr(dl_helpers, "download2", download)
    await dl_helpers.cache_dl(active_queue_id=active)
    assert checked_sizes == [0, 0]
    download.assert_not_awaited()
