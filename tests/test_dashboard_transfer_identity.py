"""A new transfer should not inherit another file's elapsed duration."""
from types import SimpleNamespace
from unittest.mock import Mock

from bot.web import progress
from bot.workers.downloaders import dl_helpers

MIB = 1024 * 1024


def test_dashboard_starts_a_new_timer_for_same_basename_in_another_folder(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    clock = [100.0]
    monkeypatch.setattr(progress, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]))
    first, second = "first/Intro.mkv", "second/Intro.mkv"

    progress.transfer("download", first, MIB, 8 * MIB)
    clock[0] += 10
    progress.transfer("download", second, 2 * MIB, 8 * MIB)
    assert progress.latest("download")["speed"] is None
    clock[0] += 1
    progress.transfer("download", second, 3 * MIB, 8 * MIB)
    assert progress.latest("download")["speed"] == "3.00 MiB/s"

    clock[0] += 2
    progress.transfer("download", second, 8 * MIB, 8 * MIB)
    clock[0] += 1
    progress.transfer("download", second, 8 * MIB, 16 * MIB)
    assert progress.latest("download")["speed"] is None
    assert set(progress.latest("download")) == {"progress", "speed", "eta"}


async def test_prefetch_progress_identifies_the_staging_file(monkeypatch):
    transfer = Mock()
    monkeypatch.setattr(dl_helpers, "transfer", transfer)
    monkeypatch.setattr(dl_helpers, "record_download_heartbeat", Mock())
    monkeypatch.setattr(dl_helpers, "_cache_dl_path", "queue/Intro.mkv")
    await dl_helpers._prefetch_progress_cb(1, 2, target_qid=(1, 2), stage_path="prefetch/intro-12.part")
    transfer.assert_called_once_with("download", "prefetch/intro-12.part", 1, 2)
