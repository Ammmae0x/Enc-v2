"""A snapshot disappearing during rotation doesn't hide the other backups."""

from bot.utils import backup_utils


def test_backup_listing_skips_a_snapshot_that_disappears_during_sort(tmp_path, monkeypatch):
    rotated = tmp_path / "pre_clear_20261221_090002_rotated.json"
    newest = tmp_path / "pre_clear_20261221_090001_newest.json"
    older = tmp_path / "pre_clear_20261221_090000_older.json"
    for path in (rotated, newest, older):
        path.write_text("{}", encoding="utf-8")

    def simulated_mtime(path):
        if path == str(rotated):
            raise FileNotFoundError(path)
        return 2 if path == str(newest) else 1

    monkeypatch.setattr(backup_utils.os.path, "getmtime", simulated_mtime)
    assert backup_utils.list_pre_clear_backups(str(tmp_path)) == [str(newest), str(older)]
