"""A cancelled visual report must not race its temporary-directory cleanup."""
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import quality_utils


@pytest.mark.parametrize("mode", ["document", "off", "hd"])
async def test_visual_report_finishes_save_before_cancellation_cleans_temp(monkeypatch, tmp_path, mode):
    src, enc = tmp_path / "source.mp4", tmp_path / "encoded.mp4"
    src.write_bytes(b"source")
    enc.write_bytes(b"encoded")
    profile = {"width": 320, "height": 180, "size_bytes": 10, "bitrate_bps": 1000}
    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(quality_utils, "frame", AsyncMock(side_effect=lambda *_: Image.new("RGB", (320, 180), "green")))
    monkeypatch.setattr(quality_utils, "send_strip", AsyncMock())
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    saved_paths = []
    original = Image.Image.save

    def blocked_save(image, path, *args, **kwargs):
        name = Path(path).name
        if name == "comparison.png" or (name.startswith("comparison.jpg.") and name.endswith(".tmp")):
            saved_paths.append(Path(path))
            started.set()
            if not release.wait(5):
                raise TimeoutError("synthetic save wait exceeded")
            try:
                return original(image, path, *args, **kwargs)
            finally:
                finished.set()
        return original(image, path, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", blocked_save)
    task = asyncio.create_task(quality_utils.visual(
        str(src), str(enc), 10, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=False),
        {"visual_diff_frames": 1, "hd_photo_mode": mode},
    ))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "must wait for the in-flight Pillow save"
        assert saved_paths[0].parent.is_dir()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert not saved_paths[0].parent.exists()
    quality_utils.send_strip.assert_not_awaited()
