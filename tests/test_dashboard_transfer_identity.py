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
    # Only one MiB was received since the new transfer first reported progress.
    assert progress.latest("download")["speed"] == "1.00 MiB/s"

    clock[0] += 2
    progress.transfer("download", second, 8 * MIB, 8 * MIB)
    clock[0] += 1
    progress.transfer("download", second, 8 * MIB, 16 * MIB)
    assert progress.latest("download")["speed"] is None
    assert progress.latest("download")["current_bytes"] == 8 * MIB
    assert progress.latest("download")["total_bytes"] == 16 * MIB
    assert set(progress.latest("download")) == {"progress", "speed", "eta", "current_bytes", "total_bytes"}


async def test_prefetch_progress_identifies_the_staging_file(monkeypatch):
    transfer = Mock()
    monkeypatch.setattr(dl_helpers, "transfer", transfer)
    monkeypatch.setattr(dl_helpers, "record_download_heartbeat", Mock())
    monkeypatch.setattr(dl_helpers, "_cache_dl_path", "queue/Intro.mkv")
    await dl_helpers._prefetch_progress_cb(1, 2, target_qid=(1, 2), stage_path="prefetch/intro-12.part")
    transfer.assert_called_once_with("prefetch", "prefetch/intro-12.part", 1, 2)


async def test_prefetch_does_not_replace_the_foreground_download_on_overview(monkeypatch):
    from bot.web import api

    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(dl_helpers, "record_download_heartbeat", Mock())
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.job_control, "active", SimpleNamespace(
        stage="download",
        job=SimpleNamespace(download=True, sdt=None, queue_id=(7, 1)),
    ))
    clock = [100.0]
    monkeypatch.setattr(progress, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]))

    progress.transfer("download", "current.mkv", 8 * MIB, 10 * MIB)
    clock[0] = 104
    await dl_helpers._prefetch_progress_cb(MIB, 10 * MIB, target_qid=(7, 2), stage_path="next.part")
    foreground = api.overview()
    assert foreground["stages"]["download"]["progress"] == 80
    assert foreground["stages"]["download"]["transfer_kind"] == "foreground"
    assert foreground["stages"]["download"]["current_bytes"] == 8 * MIB
    assert foreground["stages"]["download"]["total_bytes"] == 10 * MIB
    assert foreground["active_job"]["progress_pct"] == 80

    clock[0] = 146
    missing_foreground = api.overview()
    assert missing_foreground["stages"]["download"]["progress"] == 10
    assert missing_foreground["stages"]["download"]["transfer_kind"] == "prefetch"
    assert missing_foreground["stages"]["download"]["current_bytes"] == MIB
    assert missing_foreground["stages"]["download"]["total_bytes"] == 10 * MIB
    assert missing_foreground["active_job"]["progress_pct"] is None


async def test_dashboard_prefetch_size_uses_transfer_counts_without_inventing_total(monkeypatch):
    from bot.web import api

    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(dl_helpers, "record_download_heartbeat", Mock())
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())

    await dl_helpers._prefetch_progress_cb(312 * MIB, 0, stage_path="next.part")
    stage = api.overview()["stages"]["download"]
    assert stage["transfer_kind"] == "prefetch"
    assert stage["current_bytes"] == 312 * MIB
    assert stage["total_bytes"] is None
    assert stage["progress"] is None
    assert stage["eta"] is None

    await dl_helpers._prefetch_progress_cb(400 * MIB, 1600 * MIB, stage_path="next.part")
    stage = api.overview()["stages"]["download"]
    assert stage["current_bytes"] == 400 * MIB
    assert stage["total_bytes"] == 1600 * MIB
    assert stage["progress"] == 25.0
    assert "next.part" not in str(stage)


def test_dashboard_pipeline_card_renders_transfer_totals_and_unknown_progress():
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/pipeline_transfer_card_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )


async def test_dashboard_prefetch_is_visible_after_foreground_enters_encode(monkeypatch):
    from bot.web import api

    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(dl_helpers, "record_download_heartbeat", Mock())
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    download = SimpleNamespace(dashboard_progress=progress.TransferSlot())
    active = SimpleNamespace(
        stage="download",
        job=SimpleNamespace(download=download, sdt=None, queue_id=(7, 1)),
    )
    monkeypatch.setattr(api.job_control, "active", active)
    # A transfer can finish (especially with an unknown total) without a final
    # completed callback; its retained sample is not proof that it is active.
    progress.transfer("download", "current.mkv", 8 * MIB, 0, slot=download.dashboard_progress)
    await dl_helpers._prefetch_progress_cb(MIB, 10 * MIB, target_qid=(7, 2), stage_path="next.part")
    assert api.overview()["stages"]["download"]["transfer_kind"] == "foreground"

    active.stage = "encode"
    stage = api.overview()["stages"]["download"]
    assert stage["transfer_kind"] == "prefetch"
    assert stage["current_bytes"] == MIB
    assert stage["total_bytes"] == 10 * MIB
    progress._samples.pop("prefetch")
    assert api.overview()["stages"]["download"] is None
