"""Photo JPEG normalization releases superseded full-size buffers before the next stage."""
from PIL import Image, ImageOps
import pytest

from bot.utils import os_utils


@pytest.mark.parametrize("mode,format", [("hd", "PNG"), ("off", "JPEG")])
def test_owned_source_is_closed_before_resize_and_save(tmp_path, monkeypatch, mode, format):
    source = tmp_path / ("source.png" if format == "PNG" else "source.jpg")
    output = tmp_path / "out.jpg"
    with Image.new("RGBA" if format == "PNG" else "RGB", (3000, 1800), "red") as im:
        im.paste((0, 255, 0, 255) if format == "PNG" else (0, 255, 0), (0, 0, 400, 300))
        exif = im.getexif()
        exif[274] = 6
        im.save(source, format, exif=exif)

    handles = []
    original_open = Image.open
    original_transpose = ImageOps.exif_transpose
    original_resize = Image.Image.resize
    original_save = Image.Image.save

    def open_image(*args, **kwargs):
        img = original_open(*args, **kwargs)
        handles.append(img)
        return img

    def transpose(img, *args, **kwargs):
        result = original_transpose(img, *args, **kwargs)
        handles.append(result)
        return result

    def resize(img, *args, **kwargs):
        for handle in handles:
            if handle is not img:
                with pytest.raises(ValueError, match="closed"):
                    handle.getpixel((0, 0))
        handles.append(img)
        return original_resize(img, *args, **kwargs)

    def save(img, *args, **kwargs):
        for handle in handles:
            if handle is not img:
                with pytest.raises(ValueError, match="closed"):
                    handle.getpixel((0, 0))
        return original_save(img, *args, **kwargs)

    monkeypatch.setattr(Image, "open", open_image)
    monkeypatch.setattr(ImageOps, "exif_transpose", transpose)
    monkeypatch.setattr(Image.Image, "resize", resize)
    monkeypatch.setattr(Image.Image, "save", save)
    assert os_utils.prepare_hd_photo(str(source), str(output), mode=mode) == str(output)
    assert output.is_file()


def test_borrowed_source_remains_readable_after_resize(tmp_path, monkeypatch):
    with Image.new("RGB", (3000, 1800), "blue") as img:
        original_save = Image.Image.save

        def save(target, *args, **kwargs):
            assert img.getpixel((0, 0)) == (0, 0, 255)
            return original_save(target, *args, **kwargs)

        monkeypatch.setattr(Image.Image, "save", save)
        out = tmp_path / "borrowed.jpg"
        assert os_utils.prepare_hd_canvas(img, str(out), mode="off") == str(out)
        assert img.getpixel((0, 0)) == (0, 0, 255)
