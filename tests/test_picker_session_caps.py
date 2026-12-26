"""Bound local picker workspaces immediately, including concurrent staging."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from bot.utils import sub_utils, track_utils


def test_track_sessions_enforce_cap_on_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(track_utils, "MAX_TRACK_SESSIONS", 2)
    tokens = []
    dirs = []
    for i in range(3):
        work = tmp_path / f"track-{i}"
        work.mkdir()
        (work / "clip.bin").write_bytes(b"neutral")
        dirs.append(work)
        tokens.append(track_utils.create_track_session(
            owner_id=1, src=str(work / "clip.bin"), display_name="neutral",
            work_dir=str(work), streams=[],
        ))
    # Inspect before a subsequent getter has a chance to prune.
    assert list(track_utils._TRACK_SESSIONS) == tokens[1:]
    assert not dirs[0].exists()
    assert all(folder.is_dir() for folder in dirs[1:])


def _stage(tmp_path, user, name):
    work = tmp_path / name
    work.mkdir()
    src = work / "caption.srt"
    src.write_text("neutral", encoding="utf-8")
    sub_utils.set_pending_hardsub_file(user, 1, str(src), owned_dir=str(work))
    return work


def test_subtitle_sessions_enforce_cap_and_preserve_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(sub_utils, "_PENDING_SUB_CAP", 2)
    first = _stage(tmp_path, 1, "first")
    second = _stage(tmp_path, 2, "second")
    replacement = _stage(tmp_path, 2, "replace")
    assert not second.exists()
    assert first.exists() and replacement.exists()
    third = _stage(tmp_path, 3, "third")
    assert list(sub_utils._PENDING_EXTERNAL_SUBS) == [(2, 1), (3, 1)]
    assert not first.exists()
    assert replacement.exists() and third.exists()


def test_concurrent_staged_subtitle_replacement_keeps_no_orphans(tmp_path, monkeypatch):
    first = _stage(tmp_path, 1, "first")
    entered_cleanup = Event()
    finish_cleanup = Event()
    competitor_ready = Event()
    original_rmtree = sub_utils.shutil.rmtree

    def blocked_cleanup(path, *args, **kwargs):
        if path == str(first):
            entered_cleanup.set()
            assert finish_cleanup.wait(5)
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(sub_utils.shutil, "rmtree", blocked_cleanup)

    def competitor():
        competitor_ready.set()
        return _stage(tmp_path, 1, "third")

    with ThreadPoolExecutor(max_workers=2) as pool:
        second_future = pool.submit(_stage, tmp_path, 1, "second")
        try:
            assert entered_cleanup.wait(5)
            third_future = pool.submit(competitor)
            assert competitor_ready.wait(5)
            # Give the competing writer a chance to run while cleanup waits.
            # With synchronization, it cannot complete until cleanup releases.
            try:
                third_future.result(timeout=0.1)
            except TimeoutError:
                pass
        finally:
            finish_cleanup.set()
        second = second_future.result(timeout=5)
        third = third_future.result(timeout=5)

    saved = sub_utils._PENDING_EXTERNAL_SUBS[(1, 1)]
    assert not first.exists()
    assert sum(folder.exists() for folder in (second, third)) == 1
    assert saved["dir"] in (str(second), str(third))
    assert (tmp_path / saved["dir"] / "caption.srt").exists()


def test_subtitle_restage_same_directory_and_pop_transfer_ownership(tmp_path):
    work = _stage(tmp_path, 1, "same")
    src = work / "caption.srt"
    sub_utils.set_pending_hardsub_file(1, 1, str(src), owned_dir=str(work))
    entry = sub_utils.pop_pending_hardsub_file(1, 1)
    assert entry["path"] == str(src)
    assert src.exists()
    assert sub_utils.pop_pending_hardsub_file(1, 1) is None
    sub_utils.reset_pending_hardsub_files()
    assert src.exists()
