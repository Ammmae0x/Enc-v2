"""A janitor may only delete an unleased, unchanged filesystem entry."""

import asyncio
import os
import time
from threading import Event

from bot.utils import os_utils, queue_utils
from bot.workers.downloaders import dl_helpers


async def test_runtime_lease_acquired_after_cleanup_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    parent = tmp_path / "temp"
    parent.mkdir()
    artifact = parent / "fixture.mkv"
    artifact.write_bytes(b"fixture")
    old = time.time() - 90_000
    os.utime(artifact, (old, old))
    scan_ready, resume_scan = Event(), Event()

    def pause_snapshot():
        scan_ready.set()
        assert resume_scan.wait(5)
        return set()

    monkeypatch.setattr(queue_utils, "get_protected_runtime_paths", pause_snapshot)
    cleanup = asyncio.create_task(asyncio.to_thread(os_utils.cleanup_safe_temp_files, 86400, max_entries=256))
    try:
        assert await asyncio.to_thread(scan_ready.wait, 5)
        # Three references to the same normalized path; releasing two must
        # preserve the last reference even if all registrations use one task.
        first = queue_utils.protect_temp_path(artifact)
        second = queue_utils.protect_temp_path("temp/fixture.mkv")
        third = queue_utils.protect_temp_path(artifact)
        try:
            first()
            second()
            first()
            resume_scan.set()
            assert await cleanup == (0, 0)
            assert artifact.read_bytes() == b"fixture"
        finally:
            third()
    finally:
        resume_scan.set()
        await cleanup
    monkeypatch.setattr(queue_utils, "get_protected_runtime_paths", lambda: set())
    assert os_utils.cleanup_safe_temp_files(86400, max_entries=256) == (1, 7)


def test_reclamation_rejects_replaced_inode(tmp_path):
    path = tmp_path / "original"
    path.write_bytes(b"old")
    with os.scandir(tmp_path) as entries:
        entry = next(entries)
        observed = entry.stat(follow_symlinks=False)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new")
    replacement.replace(path)
    assert os_utils._remove_fs_entry(entry, observed) == (False, 0)
    assert path.read_bytes() == b"new"


async def test_directory_reclamation_respects_descendant_lease(tmp_path):
    directory = tmp_path / "sample_fixture"
    directory.mkdir()
    child = directory / "frame"
    child.write_bytes(b"fixture")
    with os.scandir(tmp_path) as entries:
        entry = next(entries)
        observed = entry.stat(follow_symlinks=False)
    release = queue_utils.protect_temp_path(child)
    try:
        assert await asyncio.to_thread(os_utils._remove_fs_entry, entry, observed) == (False, 0)
        assert child.read_bytes() == b"fixture"
    finally:
        release()
    assert await asyncio.to_thread(os_utils._remove_fs_entry, entry, observed) == (True, 7)
    assert not directory.exists()
    assert not list(tmp_path.glob(".reclaim-*"))


async def test_prefetch_janitor_rechecks_late_ready_receipt(tmp_path, monkeypatch):
    manager = dl_helpers.PrefetchManager()
    directory = tmp_path / ".prefetch"
    directory.mkdir()
    ready_path = directory / "fixture.ready"
    ready_path.write_bytes(b"fixture")
    scan_ready, resume_scan = Event(), Event()
    original_snapshot = manager.ready_snapshot

    def pause_snapshot():
        snapshot = original_snapshot()
        scan_ready.set()
        assert resume_scan.wait(5)
        return snapshot

    monkeypatch.setattr(manager, "ready_snapshot", pause_snapshot)
    cleanup = asyncio.create_task(asyncio.to_thread(manager.cleanup_orphaned_staging_files, str(tmp_path)))
    try:
        assert await asyncio.to_thread(scan_ready.wait, 5)
        manager.register_ready((1, 2), str(ready_path), str(tmp_path / "output"), 7)
        resume_scan.set()
        assert await cleanup == (0, 0)
        assert ready_path.read_bytes() == b"fixture"
    finally:
        resume_scan.set()
        await cleanup
