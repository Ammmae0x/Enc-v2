"""Large JPEGs should not need a full-resolution raster for contact-sheet tiles."""
from PIL import Image, JpegImagePlugin, ImageChops, ImageDraw, ImageStat
import pytest

from bot.utils import sheet_utils


@pytest.mark.parametrize("orientation", (1, 6, 8))
def test_large_jpeg_sheet_decodes_at_bounded_resolution(tmp_path, monkeypatch, orientation):
    path = tmp_path / "large.jpg"
    with Image.new("RGB", (3840, 2160), (50, 80, 120)) as src:
        src.paste((220, 45, 25), (0, 0, 1920, 1080))
        src.paste((25, 160, 70), (1920, 1080, 3840, 2160))
        src.paste((230, 190, 30), (1920, 0, 3840, 1080))
        exif = src.getexif()
        exif[274] = orientation
        src.save(path, "JPEG", quality=95, exif=exif)

    sizes = []
    original = JpegImagePlugin.JpegImageFile.load

    def spy(image, *args, **kwargs):
        sizes.append(image.size)
        return original(image, *args, **kwargs)

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "load", spy)
    out = tmp_path / "sheet.png"
    sheet_utils.render_contact_sheet([(1.0, str(path))], str(out), rows=2, cols=4, as_png=True)
    assert sizes
    assert all(w * h <= 3840 * 2160 // 4 for w, h in sizes)
    with Image.open(out) as sheet:
        assert sheet.width == 4 * 400 + 5 * 12
        expected_height = 225 if orientation == 1 else 710
        expected_height -= expected_height % 2
        # The display layout stays based on the full original frame.
        assert sheet.height == 84 + 2 * expected_height + 3 * 12
        # Distinct colors check rotation is applied after the reduced decode.
        assert sheet.getpixel((112, 96 + expected_height // 4)) == pytest.approx(
            {1: (220, 45, 25), 6: (50, 80, 120), 8: (230, 190, 30)}[orientation], abs=4
        )

def test_reduced_decode_preserves_tile_detail_and_canvas(tmp_path, monkeypatch):
    path = tmp_path / "texture.jpg"
    with Image.linear_gradient("L").resize((3840, 2160)).convert("RGB") as source:
        draw = ImageDraw.Draw(source)
        for n in range(0, 3840, 53):
            draw.line((n, 0, 3839 - n, 2159), fill=(250, 25, 90), width=7)
        source.save(path, "JPEG", quality=95)

    optimized = tmp_path / "optimized.png"
    full = tmp_path / "full.png"
    args = ([(1.0, str(path))],)
    options = {"rows": 2, "cols": 4, "as_png": True}
    sheet_utils.render_contact_sheet(*args, str(optimized), **options)
    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", lambda *_: None)
    sheet_utils.render_contact_sheet(*args, str(full), **options)
    with Image.open(optimized) as a, Image.open(full) as b:
        assert a.size == b.size
        # Exclude the unchanged banner and empty cells from the quality check.
        box = (12, 96, 412, 320)
        with a.crop(box) as tile, b.crop(box) as reference:
            with ImageChops.difference(tile, reference) as diff:
                assert max(ImageStat.Stat(diff).mean) < 3.0
