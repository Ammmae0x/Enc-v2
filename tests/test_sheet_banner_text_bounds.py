"""Contact Sheets keep banner text and time labels inside their allocated space."""
import pytest
from PIL import Image, ImageDraw, ImageFont

from bot.utils import sheet_utils


@pytest.mark.parametrize("filename", ["W" * 160 + ".mkv", "First line\nSecond line " + "W" * 160])
def test_sheet_banner_fits_titles_and_metadata(tmp_path, monkeypatch, filename):
    sample = tmp_path / "sample.png"
    with Image.new("RGB", (320, 180), (50, 80, 120)) as frame:
        frame.save(sample)
    drawn = []
    original = ImageDraw.ImageDraw.text

    def capture(self, xy, text, *args, **kwargs):
        drawn.append((text, self.textbbox(xy, text, font=kwargs.get("font")), self._image.size))
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(sheet_utils, "_load_sheet_font", lambda size: ImageFont.load_default(size=size))
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    out = tmp_path / "sheet.png"
    sheet_utils.render_contact_sheet([(1.0, str(sample))], str(out), rows=2, cols=2,
                                    filename=filename, vcodec="W" * 200, duration=5,
                                    as_png=True)
    with Image.open(out) as image:
        assert image.size == (996, 660)
    title, meta, badge = drawn
    assert "\n" not in title[0]
    assert title[1][0] >= 12 and title[1][2] <= 996 - 12
    assert title[1][3] < 48
    assert meta[1][2] <= 996 - 12 and "Grid 2x2" in meta[0]
    assert "00:05" in meta[0] and "320x180" in meta[0]
    # Pillow fonts have non-zero top bearings; a badge must account for them.
    assert badge[0] == "00:01"
    assert badge[1][0] >= 3 and badge[1][2] <= badge[2][0] - 3
    assert badge[1][1] >= 3 and badge[1][3] <= badge[2][1] - 3
