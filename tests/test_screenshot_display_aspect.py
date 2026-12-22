"""Automatic screenshots and contact sheets should preserve display aspect ratio."""

import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils.screenshot_utils import _extract_frame
from bot.utils.sheet_utils import render_contact_sheet


@pytest.mark.parametrize(
    ("sar", "expected"),
    [("3/4", (240, 180)), ("4/3", (320, 135)), ("1/1", (320, 180))],
)
async def test_screenshot_and_contact_sheet_frames_are_square_pixel(tmp_path, sar, expected):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "source.mkv"
    out = tmp_path / "frame.jpg"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", f"testsrc2=s=320x180:r=12:d=2,setsar={sar}",
            "-c:v", "libx264", "-threads", "1", str(source),
        ],
        check=True, timeout=20,
    )
    original = source.read_bytes()
    assert await _extract_frame(str(source), 0.5, str(out))
    with Image.open(out) as im:
        assert im.size == expected
    # Contact sheets use exactly these screenshot frames. Their tile geometry
    # must follow the corrected still rather than the coded 320x180 metadata.
    sheet = tmp_path / "sheet.png"
    render_contact_sheet(
        [(0.5, str(out))], str(sheet), rows=2, cols=2,
        width=320, height=180, as_png=True,
    )
    tile_h = int(round(480 * expected[1] / expected[0]))
    tile_h -= tile_h % 2
    with Image.open(sheet) as im:
        assert im.size == (2 * 480 + 3 * 12, 84 + 2 * tile_h + 3 * 12)
    assert source.read_bytes() == original
