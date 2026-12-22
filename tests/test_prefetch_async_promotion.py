"""Cross-volume cache promotion must remain responsive and ownership-safe."""
import asyncio
import errno
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.utils import msg_utils
from bot.workers.downloaders import dl_helpers


QID = (-1001, 59)


def _setup(tmp_path, monkeypatch):
    manager = dl_helpers.PrefetchManager()
    # These tiny promotion/ownership fixtures must not depend on the host
    # retaining a production-sized free-space reserve. Dedicated low-space
    # tests below override this allowance and exercise the actual guard.
    monkeypatch.setattr(dl_helpers.conf, "DISK_MIN_FREE_GB", 2)
    monkeypatch.setattr(dl_helpers.shutil, "disk_usage",
                        lambda _: SimpleNamespace(free=16 * 1024 ** 3))
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    ready = tmp_path / "owned.ready"
    target = tmp_path / "target.mkv"
    ready.write_bytes(b"verified cached input")
    target.write_bytes(b"previous target")
    manager.register_ready(QID, str(ready), str(target), ready.stat().st_size)
    replace = dl_helpers.os.replace

    def cross_device(src, dst):
        if Path(src) == ready:
            raise OSError(errno.EXDEV, "different mount")
        return replace(src, dst)

    monkeypatch.setattr(dl_helpers.os, "replace", cross_device)
    return manager, ready, target


def _pause_copy(monkeypatch):
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    copy = dl_helpers.shutil.copy2

    def pause_after_copy(src, dst, *args, **kwargs):
        result = copy(src, dst, *args, **kwargs)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2), "copy blocked the event loop"
        return result

    monkeypatch.setattr(dl_helpers.shutil, "copy2", pause_after_copy)
    return started, release


@pytest.mark.asyncio
async def test_cross_device_get_cached_does_not_block_event_loop(tmp_path, monkeypatch):
    manager, ready, target = _setup(tmp_path, monkeypatch)
    started, release = _pause_copy(monkeypatch)
    task = asyncio.create_task(msg_utils.get_cached(str(target), None, 1, None, None, queue_id=QID))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert not task.done(), "the copy ran synchronously and blocked the waiter"
        assert target.read_bytes() == b"previous target"
        assert manager.has_ready(QID)
        release.set()
        assert await asyncio.wait_for(task, timeout=3)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert target.read_bytes() == b"verified cached input"
    assert not ready.exists()
    assert set(tmp_path.iterdir()) == {target}


@pytest.mark.asyncio
async def test_cancelled_cross_device_copy_never_publishes_partial_input(tmp_path, monkeypatch):
    manager, ready, target = _setup(tmp_path, monkeypatch)
    started, release = _pause_copy(monkeypatch)
    task = asyncio.create_task(manager.claim_ready_async(QID, str(target)))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "caller cancellation raced a still-writing worker"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert target.read_bytes() == b"previous target"
    assert ready.read_bytes() == b"verified cached input"
    assert manager.has_ready(QID)
    assert set(tmp_path.iterdir()) == {ready, target}


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["discard", "replacement", "target_changed"])
async def test_cross_device_copy_does_not_publish_after_ownership_changes(tmp_path, monkeypatch, interruption):
    manager, ready, target = _setup(tmp_path, monkeypatch)
    started, release = _pause_copy(monkeypatch)
    task = asyncio.create_task(manager.claim_ready_async(QID, str(target)))
    replacement = tmp_path / "replacement.ready"
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        if interruption == "discard":
            manager.discard(QID)
        elif interruption == "replacement":
            replacement.write_bytes(b"new current cache")
            manager.register_ready(QID, str(replacement), str(target), replacement.stat().st_size)
        else:
            target.write_bytes(b"another writer's target")
        release.set()
        try:
            promoted = await asyncio.wait_for(task, timeout=3)
        except OSError:
            promoted = None
        assert promoted is None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert target.read_bytes() == (
        b"another writer's target" if interruption == "target_changed" else b"previous target"
    )
    if interruption == "replacement":
        assert manager.ready[QID]["ready_path"] == str(replacement)
    elif interruption == "target_changed":
        assert manager.ready[QID]["ready_path"] == str(ready)
    else:
        assert not manager.has_ready(QID)
    assert not list(tmp_path.glob(".prefetch-promote-*.part"))


@pytest.mark.asyncio
async def test_capacity_eviction_does_not_discard_foreground_promotion(tmp_path, monkeypatch):
    manager, ready, target = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(manager, "max_items", lambda: 1)
    started, release = _pause_copy(monkeypatch)
    task = asyncio.create_task(manager.claim_ready_async(QID, str(target)))
    newcomer = tmp_path / "other.ready"
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        newcomer.write_bytes(b"future job")
        manager.register_ready((-1001, 60), str(newcomer), str(tmp_path / "future.mkv"),
                               newcomer.stat().st_size)
        assert manager.has_ready(QID)
        assert not manager.has_ready((-1001, 60))
        assert not newcomer.exists()
        release.set()
        assert await asyncio.wait_for(task, timeout=3) == str(target)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert target.read_bytes() == b"verified cached input"
    assert not ready.exists()


@pytest.mark.asyncio
async def test_cancellation_during_final_revalidation_does_not_publish(tmp_path, monkeypatch):
    manager, ready, target = _setup(tmp_path, monkeypatch)
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    original = manager._target_identity
    calls = 0

    def delayed_identity(path):
        nonlocal calls
        calls += 1
        if calls == 3:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(2)
        return original(path)

    monkeypatch.setattr(manager, "_target_identity", delayed_identity)
    task = asyncio.create_task(manager.claim_ready_async(QID, str(target)))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert target.read_bytes() == b"previous target"
    assert ready.read_bytes() == b"verified cached input"
    assert manager.has_ready(QID)
    assert set(tmp_path.iterdir()) == {target, ready}


@pytest.mark.asyncio
async def test_async_claim_runs_rename_and_copy_in_worker(tmp_path, monkeypatch):
    manager, ready, target = _setup(tmp_path, monkeypatch)
    owner_thread = threading.get_ident()
    actual_replace = dl_helpers.os.replace
    actual_copy = dl_helpers.shutil.copy2
    calls = []

    def replace(*args, **kwargs):
        calls.append(("replace", threading.get_ident()))
        return actual_replace(*args, **kwargs)

    def copy(*args, **kwargs):
        calls.append(("copy", threading.get_ident()))
        return actual_copy(*args, **kwargs)

    monkeypatch.setattr(dl_helpers.os, "replace", replace)
    monkeypatch.setattr(dl_helpers.shutil, "copy2", copy)
    assert await manager.claim_ready_async(QID, str(target)) == str(target)
    assert [name for name, _ in calls] == ["replace", "copy", "replace"]
    assert all(thread != owner_thread for _, thread in calls)
    assert target.read_bytes() == b"verified cached input"
    assert not ready.exists()


@pytest.mark.parametrize("low_space", [False, True])
def test_unowned_staging_path_is_never_removed(tmp_path, monkeypatch, low_space):
    from types import SimpleNamespace

    manager, ready, target = _setup(tmp_path, monkeypatch)
    existing = tmp_path / ".prefetch-promote-collision.part"
    existing.write_bytes(b"not owned by this promotion")
    if low_space:
        monkeypatch.setattr(dl_helpers.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(OSError):
        manager.claim_ready(QID, str(target), staging_path=str(existing))
    assert existing.read_bytes() == b"not owned by this promotion"
    assert target.read_bytes() == b"previous target"
    assert ready.exists()
    assert manager.has_ready(QID)
