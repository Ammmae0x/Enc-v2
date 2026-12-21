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
