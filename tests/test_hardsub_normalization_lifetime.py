"""Subtitle normalization must not block the event loop or outlive its workspace."""
import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import sub_utils


async def _fake_exec(argv, **kwargs):
    Path(argv[-1]).write_bytes(b"neutral caption or mock output")
    return 0, "", ""


@pytest.mark.asyncio
async def test_external_subtitle_normalization_runs_off_event_loop(tmp_path, monkeypatch):
    video = tmp_path / "neutral.mkv"
    video.write_bytes(b"mock video")
    external = tmp_path / "neutral.srt"
    caption = "1\n00:00:00,000 --> 00:00:01,000\nNeutral dialogue.\n"
    external.write_text(caption, encoding="utf-16")
    work = tmp_path / "work"
    loop_tid = threading.get_ident()
    observed = []
    real_normalize = sub_utils._stage_utf8_subtitle_file

    def normalize(src, dst):
        observed.append(threading.get_ident())
        real_normalize(src, dst)
        assert Path(dst).read_text(encoding="utf-8") == caption

    monkeypatch.setattr(sub_utils, "_stage_utf8_subtitle_file", normalize)
    monkeypatch.setattr(sub_utils, "dump_mkv_font_attachments", AsyncMock(return_value=[]))
    monkeypatch.setattr(sub_utils, "probe_media_details", AsyncMock(return_value={}))
    monkeypatch.setattr(sub_utils, "run_subprocess_exec", _fake_exec)
    output, meta = await sub_utils.run_standalone_hardsub(
        str(video), str(work), external_sub_path=str(external)
    )
    assert observed and observed[0] != loop_tid
    assert Path(output).exists() and meta["source"] == "external"
    assert not list(work.glob("sub_extract_*"))
    assert external.read_text(encoding="utf-16") == caption


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
@pytest.mark.parametrize("external", [False, True])
async def test_normalization_finishes_before_cancelled_owner_cleans(
    tmp_path, monkeypatch, repeat_cancel, external
):
    video = tmp_path / "neutral.mkv"
    video.write_bytes(b"mock video")
    work = tmp_path / "work"
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    released = threading.Event()
    finished = threading.Event()
    observed = []

    def normalize(src, dst):
        target = Path(dst)
        loop.call_soon_threadsafe(entered.set)
        try:
            assert released.wait(5)
            observed.append(target.parent.is_dir())
            # A late write must never happen after the owner's cleanup.
            if target.parent.is_dir():
                target.write_text("neutral", encoding="utf-8")
        finally:
            finished.set()

    monkeypatch.setattr(sub_utils, "_stage_utf8_subtitle_file", normalize)
    monkeypatch.setattr(sub_utils, "dump_mkv_font_attachments", AsyncMock(return_value=[]))
    monkeypatch.setattr(sub_utils, "probe_media_details", AsyncMock(return_value={
        "subtitle_streams": [{"index": 2, "codec_name": "subrip",
            "tags": {"language": "eng"}, "disposition": {"default": 1}}],
    }))
    monkeypatch.setattr(sub_utils, "run_subprocess_exec", _fake_exec)
    caption = tmp_path / "caption.srt"
    caption.write_text("neutral", encoding="utf-8")
    task = asyncio.create_task(sub_utils.run_standalone_hardsub(
        str(video), str(work), external_sub_path=str(caption) if external else None,
    ))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.sleep(0.05)
        if repeat_cancel:
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done()
        assert list(work.glob("sub_extract_*"))
    finally:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # A baseline failure must not leave the test's synthetic worker alive.
        assert await asyncio.to_thread(finished.wait, 5)
    assert observed == [True]
    assert not list(work.glob("sub_extract_*"))
    assert caption.read_text(encoding="utf-8") == "neutral"
