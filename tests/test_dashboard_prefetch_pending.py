"""A live prefetch is visible before its first callback and after samples age."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from bot.web import api, progress
from bot.workers.downloaders import dl_helpers


async def test_owned_prefetch_waiting_and_stale_samples_preserve_known_size(monkeypatch, tmp_path):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(dl_helpers, "prefetch_manager", dl_helpers.PrefetchManager())
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(progress, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.now,
    ))
    entered, first_callback, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    progressed = asyncio.Event()

    async def fake_download(message, file_name, progress=None, progress_args=()):
        entered.set()
        await first_callback.wait()
        await progress(2, 0, *progress_args)
        progressed.set()
        await release.wait()
        Path(file_name).write_bytes(b"synthetic!")
        await progress(10, 10, *progress_args)
        return file_name

    monkeypatch.setattr(dl_helpers.pyro, "download_media", fake_download)
    # A previous aggregate sample is not the newly scheduled transfer.
    progress.transfer("prefetch", "old.part", 9, 20, display_name="Old.mkv")
    progress.transfer("download", "finished", 5, 5)
    task = await dl_helpers.download2(
        str(tmp_path / "Current.mkv"), "file_id", target_qid=(1, 2),
        stage_as_ready=True, expected_bytes=10,
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        waiting = api.overview()["stages"]["download"]
        assert waiting["transfer_kind"] == "prefetch"
        assert waiting["display_name"] == "Current.mkv"
        assert waiting["progress"] is None
        assert waiting["transfer_state"] == "waiting"
        assert waiting["total_bytes"] == 10
        assert waiting.get("current_bytes") is None
        first_callback.set()
        await asyncio.wait_for(progressed.wait(), timeout=2)
        sample = api.overview()["stages"]["download"]
        assert sample["current_bytes"] == 2 and sample["total_bytes"] == 10
        assert sample["display_name"] == "Current.mkv"
        assert sample["progress"] == 20.0 and sample["progress_estimated"] is True
        assert sample["eta"] is None  # no measured speed after the first callback
        clock.now += 46
        stale = api.overview()["stages"]["download"]
        assert stale["display_name"] == "Current.mkv"
        assert stale["total_bytes"] == 10
        assert stale["progress"] is None and stale.get("speed") is None
        assert stale["transfer_state"] == "stale"
        assert stale.get("current_bytes") is None
    finally:
        first_callback.set()
        release.set()
        await task
    complete = api.overview()["stages"]["download"]
    assert complete["progress"] == 100 and complete["display_name"] == "Current.mkv"


async def test_cancelled_prefetch_cannot_hide_replacement_placeholder(monkeypatch, tmp_path):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(dl_helpers, "prefetch_manager", dl_helpers.PrefetchManager())
    old_entered, old_cleanup, release_new = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def fake_download(message, file_name, progress=None, progress_args=()):
        if message == "old_file":
            old_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Old-run cleanup may happen after a replacement was installed.
                await old_cleanup.wait()
                raise
        await release_new.wait()
        Path(file_name).write_bytes(b"synthetic!")
        await progress(10, 10, *progress_args)
        return file_name

    monkeypatch.setattr(dl_helpers.pyro, "download_media", fake_download)
    old = await dl_helpers.download2(str(tmp_path / "Old.mkv"), "old_file",
                                     target_qid=(1, 1), stage_as_ready=True, expected_bytes=7)
    new = None
    try:
        await asyncio.wait_for(old_entered.wait(), timeout=2)
        assert dl_helpers.cancel_prefetch(target_qid=(1, 1))
        new = await dl_helpers.download2(str(tmp_path / "New.mkv"), "new_file",
                                         target_qid=(1, 2), stage_as_ready=True, expected_bytes=10)
        assert new is not None
        placeholder = api.overview()["stages"]["download"]
        assert placeholder["display_name"] == "New.mkv" and placeholder["total_bytes"] == 10
        old_cleanup.set()
        await asyncio.gather(old, return_exceptions=True)
        after_old = api.overview()["stages"]["download"]
        assert after_old["display_name"] == "New.mkv" and after_old["progress"] is None
    finally:
        old_cleanup.set()
        release_new.set()
        await asyncio.gather(*(t for t in (old, new) if t is not None), return_exceptions=True)
    assert dl_helpers.dashboard_prefetch_context() is None
    assert api.overview()["stages"]["download"]["display_name"] == "New.mkv"
