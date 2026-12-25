"""Local smart-thumbnail resources and display geometry, without media services."""
import asyncio
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from PIL import Image

from bot.utils import frame_selection, sample_utils


async def test_cancel_waits_for_smart_thumbnail_writer(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "out.jpg"
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    folders = []

    async def extract(argv, **kwargs):
        candidate = Path(argv[-1])
        folders.append(candidate.parent)
        with Image.new("RGB", (32, 32), "gray") as image:
            image.save(candidate)
        return 0, "", ""

    def slow_pick(candidates, dst):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        # The worker still needs its candidates and may publish the result.
        assert all(Path(path).is_file() for path in candidates)
        Path(dst).write_bytes(b"thumbnail")
        return dst

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", extract)
    monkeypatch.setattr(frame_selection, "_pick_and_save_best_frame", slow_pick)
    task = asyncio.create_task(frame_selection.select_smart_thumbnail(str(source), str(output), duration=1))
    await asyncio.wait_for(started.wait(), 5)
    try:
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done(), "gallery cleanup must wait for its outstanding writer"
        assert all(folder.is_dir() for folder in folders)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert folders and all(not folder.exists() for folder in folders)


@pytest.mark.parametrize("size,sar,aspect", [("720x1280", "1/1", 720/1280), ("480x360", "3/2", 2.0)])
async def test_smart_thumbnail_display_geometry(tmp_path, monkeypatch, size, sar, aspect):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg unavailable")
    source, output = tmp_path / "source.mp4", tmp_path / "thumb.jpg"
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=12:d=1",
         "-vf", f"setsar={sar}", "-an", "-c:v", "libx264", "-threads", "1", str(source)],
        check=True, timeout=20,
    )
    real_pick = frame_selection._pick_and_save_best_frame
    seen = []

    def pick(candidates, dst):
        for path in candidates:
            with Image.open(path) as image:
                seen.append(image.size)
        return real_pick(candidates, dst)

    monkeypatch.setattr(frame_selection, "_pick_and_save_best_frame", pick)
    result = await frame_selection.select_smart_thumbnail(str(source), str(output), duration=1)
    assert result == str(output)
    assert seen and max(seen[0]) <= 640
    with Image.open(output) as image:
        assert max(image.size) <= 320
        assert image.width / image.height == pytest.approx(aspect, abs=0.02)


async def test_smart_thumbnail_selects_primary_picture(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg unavailable")
    source, output = tmp_path / "tracks.mkv", tmp_path / "thumb.jpg"
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error",
         "-f", "lavfi", "-i", "color=c=red:s=160x90:r=12:d=1",
         "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=12:d=1",
         "-map", "0:v", "-map", "1:v", "-an", "-c:v", "libx264", "-threads", "1",
         "-disposition:v:0", "0", "-disposition:v:1", "default", str(source)],
        check=True, timeout=20,
    )
    assert await frame_selection.select_smart_thumbnail(str(source), str(output), duration=1) == str(output)
    with Image.open(output) as image:
        r, g, b = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
        assert r > 200 and g < 40 and b < 40


@pytest.mark.parametrize("delay", [0, 8])
async def test_smart_thumbnail_samples_only_primary_picture_window(tmp_path, monkeypatch, delay):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg unavailable")
    source, output = tmp_path / "short-primary.mp4", tmp_path / "thumb.jpg"
    # The secondary visual stream makes the container much longer than the
    # intended primary picture. No audio or external file is needed.
    await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-v", "error", "-itsoffset", str(delay),
         "-f", "lavfi", "-i", "testsrc2=s=160x90:r=12:d=1",
         "-f", "lavfi", "-i", "color=c=blue:s=128x72:r=1:d=20",
         "-map", "0:v", "-map", "1:v", "-an", "-c:v", "libx264", "-threads", "1",
         str(source)], check=True, timeout=20,
    )
    real_extract = sample_utils.run_subprocess_exec
    positions = []

    async def extract(argv, **kwargs):
        positions.append(float(argv[argv.index("-ss") + 1]))
        return await real_extract(argv, **kwargs)

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", extract)
    result = await frame_selection.select_smart_thumbnail(str(source), str(output), duration=20)
    assert positions == [pytest.approx(delay + 0.5, abs=0.01)]
    assert result == str(output)
    assert output.stat().st_size > 0


@pytest.mark.parametrize("size", [(64, 64), (320, 180), (360, 640)])
def test_smart_thumbnail_ignores_artificial_filter_border(tmp_path, size):
    from PIL import ImageDraw

    flat = tmp_path / "flat.png"
    detail = tmp_path / "detail.png"
    with Image.new("L", size, 200) as image:
        image.save(flat)
    with Image.new("L", size, 110) as image:
        draw = ImageDraw.Draw(image)
        for x in range(0, size[0], 16):
            draw.rectangle((x, 0, x + 7, size[1] - 1), fill=116)
        image.save(detail)

    assert frame_selection._score_thumbnail_frame(str(flat)) == pytest.approx(0)
    assert frame_selection._score_thumbnail_frame(str(detail)) > 0
    output = tmp_path / "chosen.jpg"
    assert frame_selection._pick_and_save_best_frame([str(flat), str(detail)], str(output)) == str(output)
    with Image.open(output) as chosen, chosen.convert("L") as gray:
        assert gray.getextrema()[1] < 150


@pytest.mark.parametrize("size", [(1, 1), (2, 5), (5, 2)])
def test_smart_thumbnail_tiny_flat_frames_keep_exposure_penalty(tmp_path, size):
    for brightness, expected in [(0, -100), (128, 0), (255, -100)]:
        path = tmp_path / f"{brightness}.png"
        with Image.new("L", size, brightness) as image:
            image.save(path)
        assert frame_selection._score_thumbnail_frame(str(path)) == pytest.approx(expected)
