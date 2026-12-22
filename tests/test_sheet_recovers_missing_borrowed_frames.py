"""A missing prefetched frame pool should not prevent rendering a contact sheet."""

import shutil

import pytest

from bot.utils import media_sampling, sheet_utils


async def test_contact_sheet_regenerates_missing_borrowed_frames(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = str(tmp_path / "source.mp4")
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=128x96:r=12:d=6",
        "-c:v", "libx264", "-threads", 1, source,
    )
    pool = tmp_path / "shared-pool"
    pool.mkdir()
    sentinel = pool / "notes.txt"
    sentinel.write_text("borrowed", encoding="utf-8")

    output, info = await sheet_utils.generate_contact_sheet(
        source,
        str(tmp_path / "sheet"),
        sheet_utils.SheetOptions(rows=2, cols=2),
        prefetched_frames=[(1, str(pool / "missing-1.jpg")), (2, str(pool / "missing-2.jpg"))],
    )

    assert info["duration"] == pytest.approx(6)
    assert sentinel.read_text(encoding="utf-8") == "borrowed"
    with sheet_utils.Image.open(output) as image:
        assert image.width > 480 and image.height > 240


async def test_contact_sheet_regenerates_incomplete_borrowed_pool(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = str(tmp_path / "source.mp4")
    await media_sampling.run(
        "-f", "lavfi", "-i", "color=blue:s=128x96:r=12:d=6",
        "-c:v", "libx264", "-threads", 1, source,
    )
    borrowed = tmp_path / "borrowed.jpg"
    with sheet_utils.Image.new("RGB", (128, 96), (255, 0, 0)) as image:
        image.save(borrowed)
    old_bytes = borrowed.read_bytes()

    output, _ = await sheet_utils.generate_contact_sheet(
        source, str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=2, cols=2),
        prefetched_frames=[(1.0, str(borrowed))],
    )

    assert borrowed.read_bytes() == old_bytes
    with sheet_utils.Image.open(output) as image:
        # Bottom-right tile must show real video, not the empty-cell background.
        red, _, blue = image.convert("RGB").getpixel((image.width * 3 // 4, image.height * 3 // 4))
        assert blue > red + 100


async def test_contact_sheet_keeps_partial_borrowed_pool_if_retry_fails(tmp_path, monkeypatch):
    borrowed = tmp_path / "borrowed.jpg"
    with sheet_utils.Image.new("RGB", (128, 96), (255, 0, 0)) as image:
        image.save(borrowed)
    calls = []

    async def unavailable(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(sheet_utils, "generate_screenshots", unavailable)
    output, _ = await sheet_utils.generate_contact_sheet(
        "unavailable.mp4", str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=2, cols=2),
        prefetched_meta={"duration": 6, "width": 128, "height": 96},
        prefetched_frames=[(1.0, str(borrowed))],
    )
    assert len(calls) == 1
    assert borrowed.exists()
    with sheet_utils.Image.open(output) as image:
        image.verify()


async def test_short_contact_sheet_does_not_reextract_expected_distinct_frames(tmp_path, monkeypatch):
    borrowed = tmp_path / "borrowed.jpg"
    with sheet_utils.Image.new("RGB", (128, 96), (255, 0, 0)) as image:
        image.save(borrowed)

    async def unnecessary(**kwargs):
        pytest.fail("short video already has its one distinct frame")

    monkeypatch.setattr(sheet_utils, "generate_screenshots", unnecessary)
    output, _ = await sheet_utils.generate_contact_sheet(
        "short.mp4", str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=4, cols=4),
        prefetched_meta={"duration": 0.4, "width": 128, "height": 96},
        prefetched_frames=[(0.2, str(borrowed))],
    )
    assert borrowed.exists()
    with sheet_utils.Image.open(output) as image:
        image.verify()


async def test_partial_sheet_retains_pool_when_retry_raises(tmp_path, monkeypatch):
    borrowed = tmp_path / "borrowed.jpg"
    with sheet_utils.Image.new("RGB", (128, 96), (255, 0, 0)) as image:
        image.save(borrowed)

    async def failed(**kwargs):
        raise TimeoutError("synthetic extraction timeout")

    monkeypatch.setattr(sheet_utils, "generate_screenshots", failed)
    output, _ = await sheet_utils.generate_contact_sheet(
        "unavailable.mp4", str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=2, cols=2),
        prefetched_meta={"duration": 6, "width": 128, "height": 96},
        prefetched_frames=[(1.0, str(borrowed))],
    )
    assert borrowed.exists()
    with sheet_utils.Image.open(output) as image:
        image.verify()
