"""Owned thumbnail candidates must survive their outstanding local Pillow workers."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import os_utils


@pytest.mark.parametrize("kind", ["smart", "legacy", "cover", "custom_cover", "custom_probe"])
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_thumbnail_worker_stops_before_cleanup(tmp_path, monkeypatch, kind, cancel_count):
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "destination.jpg"
    output.write_bytes(b"existing output")
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    candidates, observed = [], []
    monkeypatch.setattr(os_utils, "_cached_thumbnail_window", AsyncMock(return_value=(0, 2)))
    monkeypatch.setattr(os_utils._bot, "chapter_skip_frames", False)
    monkeypatch.setattr(os_utils, "get_smart_thumbnail_timestamps", lambda duration: [1])
    monkeypatch.setattr(os_utils, "get_candidate_thumbnail_timestamps", lambda duration: [1])

    async def extract(argv):
        path = Path(argv[-2] if argv[-1] == "-y" else argv[-1])
        with Image.new("RGB", (640, 360), "green") as image:
            image.save(path, "JPEG")
        return SimpleNamespace(returncode=0), "", ""

    monkeypatch.setattr(os_utils, "enshell", extract)

    def worker(path, *args, **kwargs):
        path = Path(path)
        candidates.append(path)
        started.set()
        try:
            assert release.wait(5)
            observed.append(path.is_file())
            # The cover writer publishes only while its owning task is alive.
            if kind in ("cover", "custom_cover") and path.is_file():
                Path(args[0]).write_bytes(b"normalized cover")
                return args[0]
            if kind == "custom_probe":
                return (640, 360)
            return 10.0 if kind == "smart" else False
        finally:
            finished.set()

    if kind == "smart":
        monkeypatch.setattr(os_utils, "_score_thumbnail_frame", worker)
        coro = os_utils.select_best_video_thumbnail(str(source), str(output), duration=2)
    elif kind == "legacy":
        monkeypatch.setattr(os_utils, "is_image_blank_or_black", worker)
        coro = os_utils.get_video_thumbnail(str(source), str(output), duration=2, force_legacy=True)
    else:
        if kind == "custom_probe":
            monkeypatch.setattr(os_utils, "_probe_image_dimensions", worker)
            monkeypatch.setattr(os_utils, "_normalize_telegram_jpeg", lambda *args, **kwargs: pytest.fail("cancelled probe must not start a writer"))
        else:
            monkeypatch.setattr(os_utils, "_normalize_telegram_jpeg", worker)
        thumb = None
        if kind in ("custom_cover", "custom_probe"):
            thumb = tmp_path / "custom.jpg"
            with Image.new("RGB", (640, 360), "green") as image:
                image.save(thumb, "JPEG")
        coro = os_utils.prepare_hd_video_cover(
            str(source), thum=str(thumb) if thumb else None,
            output=str(output), duration=2, timestamp=1,
        )

    task = asyncio.create_task(coro)
    try:
        assert await asyncio.to_thread(started.wait, 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.03)
        assert not task.done(), "cancel must wait for the outstanding local image worker"
        assert candidates[0].is_file()
        assert output.read_bytes() == b"existing output"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)

    assert observed == [True]
    if kind in ("custom_cover", "custom_probe"):
        assert candidates[0].exists(), "caller-owned custom cover is borrowed"
    else:
        assert not candidates[0].exists()
    assert not list(tmp_path.glob("sthumb_*"))
    assert not list(tmp_path.glob(".enc-thumb-*"))
    assert not list(tmp_path.glob("*.raw.jpg"))
    if kind in ("cover", "custom_cover"):
        assert output.read_bytes() == b"normalized cover"
    else:
        assert output.read_bytes() == b"existing output"
