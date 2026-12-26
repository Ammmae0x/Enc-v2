"""Each tile owns its decoded raster and releases it before the next decode."""
from PIL import Image, ImageOps, PngImagePlugin
import pytest

from bot.utils import sheet_utils


def test_sheet_releases_decoded_frames_before_next_tile(tmp_path, monkeypatch):
    path = tmp_path / "source.png"
    with Image.new("RGB", (1280, 720), "#345678") as source:
        source.save(path)
    decoded = []
    closed = []
    original_load = PngImagePlugin.PngImageFile.load
    original_close = Image.Image.close

    def load(image, *args, **kwargs):
        if not any(image is item for item in decoded):
            assert all(any(item is candidate for candidate in closed) for item in decoded)
            decoded.append(image)
        return original_load(image, *args, **kwargs)

    def close(image):
        closed.append(image)
        return original_close(image)

    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load", load)
    monkeypatch.setattr(Image.Image, "close", close)
    sheet_utils.render_contact_sheet([(i, str(path)) for i in range(4)], str(tmp_path / "sheet.png"),
                                     rows=2, cols=2, duration=4, as_png=True)
    assert len(decoded) in (4, 5)  # PNG EXIF metadata may load the header probe.
    assert all(any(item is candidate for candidate in closed) for item in decoded)


def test_sheet_closes_rotated_raster_if_conversion_fails(tmp_path, monkeypatch):
    path = tmp_path / "rotated.png"
    with Image.new("RGBA", (320, 180), (30, 80, 120, 100)) as source:
        exif = source.getexif()
        exif[274] = 6
        source.save(path, exif=exif)
    original_transpose = ImageOps.exif_transpose
    original_convert = Image.Image.convert
    original_close = Image.Image.close
    owned = []
    closed = []

    def transpose(image, *args, **kwargs):
        result = original_transpose(image, *args, **kwargs)
        owned.extend((image, result))
        return result

    def convert(image, *args, **kwargs):
        if len(owned) == 2 and image is owned[1]:
            raise OSError("synthetic conversion failure")
        return original_convert(image, *args, **kwargs)

    def close(image):
        closed.append(image)
        return original_close(image)

    monkeypatch.setattr(ImageOps, "exif_transpose", transpose)
    monkeypatch.setattr(Image.Image, "convert", convert)
    monkeypatch.setattr(Image.Image, "close", close)
    with pytest.raises(OSError, match="synthetic conversion failure"):
        sheet_utils.render_contact_sheet([(1, str(path))], str(tmp_path / "sheet.png"),
                                         rows=2, cols=2, duration=4, as_png=True)
    assert len(owned) == 2
    assert all(any(item is candidate for candidate in closed) for item in owned)
