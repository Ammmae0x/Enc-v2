"""Resize only owned thumbnail images without redundant decoded RGB copies."""

from PIL import Image
import pytest

from bot.utils import os_utils


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "BMP", "TIFF"])
async def test_resize_rgb_no_full_image_copy(tmp_path, monkeypatch, fmt):
    src = tmp_path / "src.img"
    dst = tmp_path / "dst.jpg"
    reference = tmp_path / "reference.jpg"
    with Image.new("RGB", (1024, 705), (34, 80, 150)) as frame:
        frame.paste((230, 180, 70), (80, 210, 801, 555))
        frame.save(src, fmt)
    original = src.read_bytes()
    with Image.open(src) as raw, raw.convert("RGB") as image:
        image.thumbnail((320, 320), Image.Resampling.LANCZOS)
        image.save(reference, "JPEG", quality=90, optimize=True)
    convert = Image.Image.convert
    redundant = []

    def tracked(image, mode=None, *args, **kwargs):
        if image.mode == mode == "RGB" and image.size == (1024, 705):
            redundant.append(image.size)
        return convert(image, mode, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "convert", tracked)
    assert await os_utils.resize_thumbnail_file(str(src), str(dst)) == str(dst)
    assert src.read_bytes() == original
    assert dst.read_bytes() == reference.read_bytes()
    assert not redundant, "owned decoded RGB already has the required pixel format"


@pytest.mark.parametrize("mode", ["RGBA", "P", "L", "CMYK"])
async def test_resize_non_rgb_closes_decoded_source_before_resizing(tmp_path, monkeypatch, mode):
    src = tmp_path / "src.img"
    dst = tmp_path / "dst.jpg"
    reference = tmp_path / "reference.jpg"
    with Image.new("RGB", (1024, 705), (34, 80, 150)) as frame:
        with frame.convert(mode) as converted:
            converted.save(src, "TIFF" if mode == "CMYK" else "PNG")
    original = src.read_bytes()
    with Image.open(src) as raw, raw.convert("RGB") as image:
        image.thumbnail((320, 320), Image.Resampling.LANCZOS)
        image.save(reference, "JPEG", quality=90, optimize=True)

    original_open = Image.open
    original_thumbnail = Image.Image.thumbnail
    original_close = Image.Image.close
    opened, closed, observed = [], set(), []

    def tracked_open(*args, **kwargs):
        im = original_open(*args, **kwargs)
        opened.append(im)
        return im

    def tracked_close(image):
        closed.add(id(image))
        return original_close(image)

    def tracked_thumbnail(image, *args, **kwargs):
        observed.append(bool(opened) and id(opened[0]) in closed)
        return original_thumbnail(image, *args, **kwargs)

    monkeypatch.setattr(Image, "open", tracked_open)
    monkeypatch.setattr(Image.Image, "close", tracked_close)
    monkeypatch.setattr(Image.Image, "thumbnail", tracked_thumbnail)
    assert await os_utils.resize_thumbnail_file(str(src), str(dst)) == str(dst)
    assert dst.read_bytes() == reference.read_bytes()
    assert src.read_bytes() == original
    assert observed == [True]


async def test_owned_rgb_can_resize_to_same_path(tmp_path):
    src = tmp_path / "image.jpg"
    ref = tmp_path / "reference.jpg"
    with Image.new("RGB", (901, 668), (20, 100, 175)) as frame:
        frame.save(src, "JPEG")
    with Image.open(src) as raw, raw.convert("RGB") as image:
        image.thumbnail((320, 320), Image.Resampling.LANCZOS)
        image.save(ref, "JPEG", quality=90, optimize=True)
    assert await os_utils.resize_thumbnail_file(str(src), str(src)) == str(src)
    assert src.read_bytes() == ref.read_bytes()
