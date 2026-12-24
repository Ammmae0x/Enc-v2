"""Visual report owns frame/canvas images and must finish a cancelled midpoint worker."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import quality_utils
from bot.web import media


def configure(monkeypatch, tmp_path):
    src, enc = tmp_path / "source.mp4", tmp_path / "encoded.mp4"
    src.write_bytes(b"source")
    enc.write_bytes(b"encoded")
    profile = {"width": 320, "height": 180, "size_bytes": 10, "bitrate_bps": 1000}
    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(quality_utils, "send_strip", AsyncMock())
    return src, enc


def tracked_images(monkeypatch):
    opened = []
    closed = []
    original_new, original_copy, original_close = Image.new, Image.Image.copy, Image.Image.close

    def new(*args, **kwargs):
        im = original_new(*args, **kwargs)
        opened.append(im)
        return im

    def copy(im, *args, **kwargs):
        out = original_copy(im, *args, **kwargs)
        opened.append(out)
        return out

    def close(im, *args, **kwargs):
        closed.append(id(im))
        return original_close(im, *args, **kwargs)

    monkeypatch.setattr(Image, "new", new)
    monkeypatch.setattr(Image.Image, "copy", copy)
    monkeypatch.setattr(Image.Image, "close", close)
    return opened, closed


async def test_visual_report_closes_images_when_a_later_frame_fails(monkeypatch, tmp_path):
    src, enc = configure(monkeypatch, tmp_path)
    opened, closed = tracked_images(monkeypatch)
    count = 0
    async def frame(*args):
        nonlocal count
        count += 1
        if count > 1:
            raise OSError("synthetic unreadable frame")
        return Image.new("RGB", (320, 180), "green")
    monkeypatch.setattr(quality_utils, "frame", frame)
    with pytest.raises(OSError):
        await quality_utils.visual(
            str(src), str(enc), 10, {}, SimpleNamespace(), 42,
            SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True),
            {"visual_diff_frames": 1, "hd_photo_mode": "document"},
        )
    assert len(opened) >= 3
    assert all(id(im) in closed for im in opened)


async def test_cancelled_midpoint_finishes_reading_before_images_close(monkeypatch, tmp_path):
    src, enc = configure(monkeypatch, tmp_path)
    opened, closed = tracked_images(monkeypatch)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    consumed = []
    def report(images):
        started.set()
        if not release.wait(5):
            raise TimeoutError("synthetic midpoint wait")
        try:
            consumed.extend(image.tobytes() for image in images)
            return {"before": "fixture", "after": "fixture"}
        finally:
            finished.set()
    monkeypatch.setattr(media, "_report_frames", report)
    monkeypatch.setattr(quality_utils, "frame", AsyncMock(side_effect=lambda *_: Image.new("RGB", (320, 180), "green")))
    task = asyncio.create_task(quality_utils.visual(
        str(src), str(enc), 10, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True),
        {"visual_diff_frames": 1, "hd_photo_mode": "document"},
    ))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "midpoint reader must finish before closing owned frames"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert len(consumed) == 2
    assert all(id(im) in closed for im in opened)


@pytest.mark.parametrize("mode", ["off", "hd"])
async def test_visual_report_photo_does_not_roundtrip_png(monkeypatch, tmp_path, mode):
    src, enc = configure(monkeypatch, tmp_path)
    monkeypatch.setattr(quality_utils, "frame", AsyncMock(side_effect=lambda *_: Image.new("RGB", (320, 180), "green")))
    saves = []
    original_save = Image.Image.save

    def save(image, path, *args, **kwargs):
        saves.append(str(path))
        return original_save(image, path, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save)
    await quality_utils.visual(
        str(src), str(enc), 10, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=False),
        {"visual_diff_frames": 1, "hd_photo_mode": mode},
    )
    assert not any(path.endswith("comparison.png") for path in saves)
    assert saves and quality_utils.send_strip.await_count == 1
