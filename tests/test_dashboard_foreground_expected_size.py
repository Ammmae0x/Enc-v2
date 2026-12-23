"""Known Telegram input size is visible before a foreground progress callback."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock

from bot.web import api, progress
from bot.workers.downloaders import download


async def test_exact_foreground_media_size_before_first_callback(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(download, "get_aria2", lambda: None)
    current = download.Downloader()
    monkeypatch.setattr(current, "register", Mock())
    entered = asyncio.Event()

    async def before_lookup():
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(current, "get_dl_info", before_lookup)
    message = NS(media="MessageMediaType.VIDEO", video=NS(file_id="file", file_size=123),
                 document=NS(file_id="unrelated", file_size=999))
    task = asyncio.create_task(current.start("Current.mkv", message.video.file_id, message=message))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        monkeypatch.setattr(api.job_control, "active", NS(
            stage="download", job=NS(download=current, sdt=None, queue_id=(1, 2)),
        ))
        view = api.overview()
        assert view["stages"]["download"]["total_bytes"] == 123
        assert view["stages"]["download"]["progress"] is None
        assert view["active_job"]["total_bytes"] == 123
        assert view["active_job"]["transfer_state"] == "waiting"
        assert view["stages"]["download"]["transfer_state"] == "waiting"
        progress.transfer("prefetch", "next.part", 20, 100, display_name="Next.mkv")
        view = api.overview()
        assert view["stages"]["download"]["display_name"] == "Next.mkv"
        assert view["active_job"]["total_bytes"] == 123
        progress.transfer("download", "Current.mkv", 10, 0, slot=current.dashboard_progress)
        view = api.overview()
        assert view["active_job"]["current_bytes"] == 10 and view["active_job"]["total_bytes"] == 123
        assert view["active_job"]["progress_pct"] == 8.1
        assert view["active_job"]["progress_estimated"] is True
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_expected_size_is_only_from_the_actual_media():
    assert download.telegram_media_size(NS(file_id="direct", file_size="99")) == 99
    assert download.telegram_media_size(NS(media="MessageMediaType.DOCUMENT",
                                          document=NS(file_size=44),
                                          video=NS(file_size=99))) == 44
    assert download.telegram_media_size("file_id_string") is None
    assert download.telegram_media_size(NS(file_id="bad", file_size=True)) is None
    assert download.telegram_media_size(NS(media="MessageMediaType.VIDEO",
                                          document=NS(file_size=99))) is None
