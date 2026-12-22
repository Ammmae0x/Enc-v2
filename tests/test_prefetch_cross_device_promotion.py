"""Failed cross-device cache promotion never exposes partial target bytes."""
import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.workers.downloaders import dl_helpers


def _setup(tmp_path, monkeypatch):
    manager = dl_helpers.PrefetchManager()
    # These tiny promotion/ownership fixtures must not depend on the host
    # retaining a production-sized free-space reserve. Dedicated low-space
    # tests below override this allowance and exercise the actual guard.
    monkeypatch.setattr(dl_helpers.conf, "DISK_MIN_FREE_GB", 2)
    monkeypatch.setattr(dl_helpers.shutil, "disk_usage",
                        lambda _: SimpleNamespace(free=16 * 1024 ** 3))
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


def test_verified_ready_credit_requires_same_device_and_exact_size(tmp_path, monkeypatch):
    from types import SimpleNamespace

    manager = dl_helpers.PrefetchManager()
    qid = (1, 2)
    d = tmp_path / "download"
    d.mkdir()
    ready, target = d / "owned.ready", d / "target.mkv"
    ready.write_bytes(b"complete input")
    size = ready.stat().st_size
    manager.register_ready(qid, str(ready), str(target), size)
    assert manager.reusable_ready_bytes(qid, str(target), size) == size
    assert manager.reusable_ready_bytes(qid, str(target), size + 1) == 0
    assert manager.reusable_ready_bytes((1, 3), str(target), size) == 0
    assert manager.reusable_ready_bytes(qid, str(d / "different.mkv"), size) == 0
    actual_stat = dl_helpers.os.stat

    def separate_device(path, *args, **kwargs):
        st = actual_stat(path, *args, **kwargs)
        if Path(path) == ready:
            return SimpleNamespace(st_dev=st.st_dev + 1, st_mode=st.st_mode, st_size=st.st_size)
        return st

    monkeypatch.setattr(dl_helpers.os, "stat", separate_device)
    assert manager.reusable_ready_bytes(qid, str(target), size) == 0


def test_cross_device_promotion_checks_destination_budget_before_copy(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    manager, ready, target, qid = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(dl_helpers.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    copy = Mock()
    monkeypatch.setattr(dl_helpers.shutil, "copy2", copy)
    with pytest.raises(OSError, match="Insufficient disk space"):
        manager.claim_ready(qid, str(target))
    copy.assert_not_called()
    assert ready.exists()
    assert manager.has_ready(qid)
    assert target.read_bytes() == b"previous intact destination"


def test_cross_device_promotion_keeps_configured_free_space_reserve(tmp_path, monkeypatch):
    manager, ready, target, qid = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(dl_helpers.conf, "DISK_MIN_FREE_GB", 2)
    monkeypatch.setattr(dl_helpers.shutil, "disk_usage",
                        lambda _: SimpleNamespace(free=ready.stat().st_size + 1024 ** 3))
    with pytest.raises(OSError, match="Insufficient disk space"):
        manager.claim_ready(qid, str(target))
    assert target.read_bytes() == b"previous intact destination"
    assert ready.exists()
    assert manager.has_ready(qid)
