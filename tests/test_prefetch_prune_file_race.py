"""A file disappearing during cache inspection must not interrupt prefetch."""

from bot.workers.downloaders import dl_helpers


def test_prune_skips_disappeared_file_without_dropping_other_ready_items(monkeypatch, tmp_path):
    manager = dl_helpers.PrefetchManager()
    missing = tmp_path / "old.mkv"
    still_here = tmp_path / "next.mkv"
    still_here.write_bytes(b"ready")
    manager.register_ready((1, 1), str(missing), str(missing), 5)
    manager.register_ready((1, 2), str(still_here), str(still_here), 5)

    original_isfile = dl_helpers.os.path.isfile
    with monkeypatch.context() as race:
        # The old two-call check can observe an earlier positive isfile
        # result, followed by a missing file when reading its size.
        race.setattr(dl_helpers.os.path, "isfile",
                     lambda path: str(path) == str(missing) or original_isfile(path))
        manager.prune_missing()

    assert list(manager.ready) == [(1, 2)]
