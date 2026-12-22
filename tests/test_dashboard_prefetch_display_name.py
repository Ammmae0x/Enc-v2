"""Prefetch progress identifies the logical file, not its internal staging path."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.web import progress
from bot.workers.downloaders import dl_helpers


@pytest.mark.parametrize("as_message", [False, True])
async def test_background_prefetch_reports_only_the_logical_basename(monkeypatch, tmp_path, as_message):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    logical = tmp_path / "private folder" / "Episode 05.mkv"
    logical.parent.mkdir()
    captured = []

    async def fake_download(message, file_name, progress=None, progress_args=()):
        captured.append(file_name)
        await progress(2, 10, *progress_args)
        Path(file_name).parent.mkdir(parents=True, exist_ok=True)
        Path(file_name).write_bytes(b"synthetic!")
        await progress(10, 10, *progress_args)
        return file_name

    monkeypatch.setattr(dl_helpers.pyro, "download_media", fake_download)
    message = SimpleNamespace(media="MessageMediaType.DOCUMENT") if as_message else None
    task = await dl_helpers.download2(str(logical), "file_id_1", message=message, target_qid=(11, 22), stage_as_ready=True)
    assert task is not None
    await task
    assert captured and captured[0] != str(logical)
    latest = progress.latest("prefetch")
    assert latest["display_name"] == "Episode 05.mkv"
    assert "private folder" not in str(latest)
    assert ".prefetch" not in str(latest)
    assert latest["total_bytes"] == 10


def test_display_name_is_optional_and_path_components_are_removed(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    progress.transfer("prefetch", "/private/.prefetch/internal.part", 1, 2, display_name=r"C:\\private\\Episode.mkv")
    assert progress.latest("prefetch")["display_name"] == "Episode.mkv"
    progress.transfer("prefetch", "/private/.prefetch/internal.part", 1, 2)
    assert "display_name" not in progress.latest("prefetch")
