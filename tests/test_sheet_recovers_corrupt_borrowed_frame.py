import shutil

import pytest

from bot.utils import media_sampling, sheet_utils


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
async def test_contact_sheet_regenerates_corrupt_borrowed_frame(tmp_path):
    source = str(tmp_path / "source.mp4")
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=128x96:r=12:d=6",
        "-c:v", "libx264", "-threads", 1, source,
    )
    borrowed = tmp_path / "borrowed.jpg"
    borrowed.write_bytes(b"not a JPEG")
    output, _ = await sheet_utils.generate_contact_sheet(
        source,
        str(tmp_path / "sheet"),
        sheet_utils.SheetOptions(rows=2, cols=2),
        prefetched_frames=[(1.0, str(borrowed))],
    )
    assert borrowed.read_bytes() == b"not a JPEG"
    with sheet_utils.Image.open(output) as image:
        image.verify()
