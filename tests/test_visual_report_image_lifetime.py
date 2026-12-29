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


@pytest.mark.parametrize("failed_side,failed_row", [("source", 2), ("encoded", 2), ("encoded", 1)])
async def test_visual_report_keeps_only_complete_frame_pairs(monkeypatch, tmp_path, failed_side, failed_row):
    src, enc = configure(monkeypatch, tmp_path)
    opened, closed = tracked_images(monkeypatch)
    snapshots = []
    calls = []

    async def frame(path, t, dest, width):
        side = "source" if path == str(src) else "encoded"
        row = int(dest.stem.split("-")[1])
        calls.append((side, row))
        if (side, row) == (failed_side, failed_row):
            raise quality_utils.FrameUnavailable("synthetic missing generated frame")
        return Image.new("RGB", (width, width * 9 // 16), "green" if side == "source" else "blue")

    async def upload(*args, **kwargs):
        with Image.open(args[4]) as image:
            # Read a pixel in the center of each image. The missing pair
            # must contain neither one-sided picture nor a substitute.
            snapshots.extend(
                image.getpixel((x, 32 + row * 192 + 80))
                for row in range(3) for x in (160, 486)
            )

    monkeypatch.setattr(quality_utils, "frame", frame)
    monkeypatch.setattr(quality_utils, "send_strip", AsyncMock(side_effect=upload))
    save = AsyncMock()
    monkeypatch.setattr(media, "save_midpoint", save)
    await quality_utils.visual(
        str(src), str(enc), 10, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True),
        {"visual_diff_frames": 3, "hd_photo_mode": "document"},
    )
    assert snapshots[failed_row * 2:failed_row * 2 + 2] == [(16, 21, 27)] * 2
    for row in set(range(3)) - {failed_row}:
        assert snapshots[row * 2:row * 2 + 2] == [(0, 128, 0), (0, 0, 255)]
    assert save.await_count == (failed_row != 1)
    assert "2/3 frame pairs" in quality_utils.send_strip.await_args.kwargs["caption"]
    if failed_side == "source":
        assert ("encoded", failed_row) not in calls
    assert all(id(im) in closed for im in opened if im.mode == "RGB")


async def test_visual_report_without_any_complete_pair_does_not_publish(monkeypatch, tmp_path, caplog):
    src, enc = configure(monkeypatch, tmp_path)
    monkeypatch.setattr(quality_utils, "frame", AsyncMock(side_effect=quality_utils.FrameUnavailable("synthetic missing frame")))
    save = AsyncMock()
    monkeypatch.setattr(media, "save_midpoint", save)
    await quality_utils.visual(
        str(src), str(enc), 10, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True),
        {"visual_diff_frames": 3, "hd_photo_mode": "document"},
    )
    assert quality_utils.frame.await_count == 3
    assert quality_utils.send_strip.await_count == save.await_count == 0
    assert "no matched frame pairs" in caplog.text


@pytest.mark.asyncio
async def test_real_empty_successful_ffmpeg_seek_is_handled_as_missing_frame(tmp_path, monkeypatch):
    import shutil
    import subprocess

    from bot.utils import media_sampling

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required")
    clip = tmp_path / "neutral.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=green:s=64x48:r=5:d=1", "-c:v", "libx264",
                    "-threads", "1", str(clip)], check=True, timeout=15)
    # A valid source, but seeking beyond its final picture emits no file on
    # FFmpeg versions that return success for an empty output.
    actual_run = media_sampling.run

    async def capture(*args, **kwargs):
        result = await actual_run(*args, **kwargs)
        assert not (tmp_path / "missing.png").exists()
        return result

    monkeypatch.setattr(media_sampling, "run", capture)
    with pytest.raises(media_sampling.FrameUnavailable, match="No decoded picture"):
        await media_sampling.frame(str(clip), 4, tmp_path / "missing.png")


async def test_real_visual_report_survives_a_sparse_or_short_picture_tail(monkeypatch, tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required")
    src, enc = configure(monkeypatch, tmp_path)
    for clip, duration in ((src, 6), (enc, 10)):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        f"color=c=green:s=64x48:r=5:d={duration}", "-c:v", "libx264",
                        "-threads", "1", str(clip)], check=True, timeout=20)
    # The mocked metadata advertises the full 10-second container extent,
    # but the last source seek cannot decode any picture at 8.5s.
    observed = []
    async def upload(*args, **kwargs):
        with Image.open(args[4]) as panel:
            for row in range(3):
                observed.append(tuple(panel.getpixel((x, 32 + row * 192 + 80)) for x in (160, 486)))

    monkeypatch.setattr(quality_utils, "send_strip", AsyncMock(side_effect=upload))
    await quality_utils.visual(
        str(src), str(enc), 10, {}, SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=False),
        {"visual_diff_frames": 3, "hd_photo_mode": "document"},
    )
    assert len(observed) == 3
    assert all(a == b and a[1] > 100 for a, b in observed[:2])
    assert observed[2] == ((16, 21, 27), (16, 21, 27))
    assert "2/3 frame pairs" in quality_utils.send_strip.await_args.kwargs["caption"]
