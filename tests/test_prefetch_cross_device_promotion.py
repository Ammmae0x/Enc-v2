"""Failed cross-device cache promotion never exposes partial target bytes."""
import errno
from pathlib import Path

import pytest

from bot.workers.downloaders import dl_helpers


def _setup(tmp_path, monkeypatch):
    manager = dl_helpers.PrefetchManager()
    ready = tmp_path / "cached.ready"
    target = tmp_path / "target.mkv"
    ready.write_bytes(b"verified complete media")
    target.write_bytes(b"previous intact destination")
    qid = (1, 2)
    manager.register_ready(qid, str(ready), str(target), ready.stat().st_size)
    replace = dl_helpers.os.replace

    def cross_device(src, dst):
        if Path(src) == ready:
            raise OSError(errno.EXDEV, "different mount")
        return replace(src, dst)

    monkeypatch.setattr(dl_helpers.os, "replace", cross_device)
    return manager, ready, target, qid


def test_interrupted_cross_device_copy_keeps_target_and_cache_intact(tmp_path, monkeypatch):
    manager, ready, target, qid = _setup(tmp_path, monkeypatch)

    def fail_after_copying(_src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"partial")
        raise OSError(errno.ENOSPC, "device full")

    monkeypatch.setattr(dl_helpers.shutil, "move", fail_after_copying)
    monkeypatch.setattr(dl_helpers.shutil, "copy2", fail_after_copying)

    with pytest.raises(OSError):
        manager.claim_ready(qid, str(target))

    assert target.read_bytes() == b"previous intact destination"
    assert ready.read_bytes() == b"verified complete media"
    assert manager.has_ready(qid)
    assert set(tmp_path.iterdir()) == {ready, target}


def test_successful_cross_device_copy_atomically_publishes_target(tmp_path, monkeypatch):
    manager, ready, target, qid = _setup(tmp_path, monkeypatch)
    assert manager.claim_ready(qid, str(target)) == str(target)
    assert target.read_bytes() == b"verified complete media"
    assert not ready.exists()
    assert not manager.has_ready(qid)
    assert set(tmp_path.iterdir()) == {target}


def test_truncated_ready_file_does_not_replace_destination(tmp_path):
    manager = dl_helpers.PrefetchManager()
    qid = (1, 2)
    ready = tmp_path / "truncated.ready"
    dest = tmp_path / "destination.mkv"
    ready.write_bytes(b"complete file")
    dest.write_bytes(b"intact destination")
    manager.register_ready(qid, str(ready), str(dest), ready.stat().st_size)
    ready.write_bytes(b"part")
    assert manager.claim_ready(qid, str(dest)) is None
    assert dest.read_bytes() == b"intact destination"
    assert not manager.has_ready(qid)
