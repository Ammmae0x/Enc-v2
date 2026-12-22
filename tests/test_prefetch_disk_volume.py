"""Lookahead disk admission must measure the filesystem storing cache bytes."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_dir_exists", [True, False])
async def test_prefetch_checks_download_filesystem_not_root(tmp_path, monkeypatch, cache_dir_exists):
    monkeypatch.chdir(tmp_path)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    if cache_dir_exists:
        (downloads / ".prefetch").mkdir()

    active, target = (1, 1), (1, 2)
    monkeypatch.setattr(_bot, "queue", {
        active: ["active.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))],
        target: ["next.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))],
    })
    gib = 1024 ** 3
    monkeypatch.setattr(_bot, "queue_meta", {target: {"size_bytes": gib}})
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)
    monkeypatch.setattr(dl_helpers, "prefetch_manager", dl_helpers.PrefetchManager())
    monkeypatch.setattr(dl_helpers, "_cache_task", None)
    monkeypatch.setattr(dl_helpers, "_cache_spawning", False)

    def disk_usage(path):
        location = Path(path).resolve()
        if not location.exists():
            raise FileNotFoundError(path)
        # A separate download volume with 3 GiB free, root with 30 GiB.
        free = 3 * gib if location.is_relative_to(downloads) else 30 * gib
        return SimpleNamespace(free=free, total=100 * gib, used=100 * gib - free)

    monkeypatch.setattr(dl_helpers.shutil, "disk_usage", disk_usage)
    get_message = AsyncMock(return_value=SimpleNamespace(
        empty=False, text=None, video=SimpleNamespace(file_id="synthetic", file_size=gib),
    ))
    monkeypatch.setattr(dl_helpers.tg_gate, "execute", get_message)
    monkeypatch.setattr(dl_helpers, "download2", AsyncMock())

    await dl_helpers.cache_dl(active_queue_id=active)
    get_message.assert_not_awaited()
    dl_helpers.download2.assert_not_awaited()
    assert dl_helpers.prefetch_manager.get_status()["usable_budget_bytes"] == 0


def test_prefetch_falls_back_to_parent_when_new_cache_directory_does_not_exist(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    gib = 1024 ** 3
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)

    def disk_usage(path):
        location = Path(path).resolve()
        if not location.exists():
            raise FileNotFoundError(path)
        assert location == tmp_path
        return SimpleNamespace(free=10 * gib)

    monkeypatch.setattr(dl_helpers.shutil, "disk_usage", disk_usage)
    assert dl_helpers.PrefetchManager.compute_usable_budget_bytes() == 6 * gib


def test_prefetch_uses_deepest_mount_and_fails_closed_on_access_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cache = tmp_path / "downloads" / ".prefetch"
    cache.mkdir(parents=True)
    gib = 1024 ** 3
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 2.0)
    calls = []

    def disk_usage(path):
        location = Path(path).resolve()
        calls.append(location)
        # The cache itself can have a different mounted volume than downloads.
        return SimpleNamespace(free=(8 if location == cache else 30) * gib)

    monkeypatch.setattr(dl_helpers.shutil, "disk_usage", disk_usage)
    assert dl_helpers.PrefetchManager.compute_usable_budget_bytes() == 4 * gib
    assert calls == [cache]

    def inaccessible(path):
        assert Path(path).resolve() == cache
        raise PermissionError(path)

    monkeypatch.setattr(dl_helpers.shutil, "disk_usage", inaccessible)
    assert dl_helpers.PrefetchManager.compute_usable_budget_bytes() == 0
