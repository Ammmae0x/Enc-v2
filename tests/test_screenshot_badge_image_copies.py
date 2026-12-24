"""Timestamp badges need not duplicate an already RGB, unrotated frame."""
from PIL import Image

import pytest

from bot.utils import screenshot_utils


@pytest.mark.parametrize("orientation", [1, 6])
def test_badge_reuses_rgb_canvas_without_redundant_full_frame_copy(monkeypatch, tmp_path, orientation):
    path = tmp_path / "frame.jpg"
    with Image.new("RGB", (640, 360), (230, 210, 190)) as im:
        im.paste((30, 170, 50), (0, 0, 320, 180))
        exif = im.getexif()
        exif[274] = orientation
        im.save(path, "JPEG", quality=95, exif=exif)
    before = path.read_bytes()
    full_copies = []
    original_copy = Image.Image.copy

    def copy(im, *args, **kwargs):
        if im.size in ((640, 360), (360, 640)):
            full_copies.append(im.size)
        return original_copy(im, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "copy", copy)
    monkeypatch.setattr(screenshot_utils, "get_hd_photo_mode", lambda: "off")
    assert screenshot_utils.overlay_timestamp_badge(str(path), "00:12")
    assert not full_copies
    assert path.read_bytes() != before
    with Image.open(path) as rendered:
        assert rendered.size == ((640, 360) if orientation == 1 else (360, 640))
        assert rendered.mode == "RGB"


def test_badge_failure_preserves_original_when_reusing_frame(monkeypatch, tmp_path):
    path = tmp_path / "frame.jpg"
    with Image.new("RGB", (640, 360), "red") as im:
        im.save(path, "JPEG")
    original = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("synthetic failed JPEG write")

    monkeypatch.setattr(screenshot_utils.Image.Image, "save", fail)
    assert not screenshot_utils.overlay_timestamp_badge(str(path), "00:12")
    assert path.read_bytes() == original


@pytest.mark.parametrize("orientation", [1, 6])
def test_badge_releases_large_source_before_jpeg_save(monkeypatch, tmp_path, orientation):
    path = tmp_path / "large.jpg"
    with Image.new("RGB", (1800, 1000), "navy") as im:
        exif = im.getexif()
        exif[274] = orientation
        im.save(path, "JPEG", exif=exif)
    source = []
    original_open = Image.open
    original_save = Image.Image.save
    original_resize = Image.Image.resize
    checked = []

    def open_image(*args, **kwargs):
        image = original_open(*args, **kwargs)
        source.append(image)
        return image

    def resize(image, *args, **kwargs):
        if orientation == 6 and image is not source[0]:
            with pytest.raises(ValueError):
                source[0].getpixel((0, 0))
        return original_resize(image, *args, **kwargs)

    def save(image, *args, **kwargs):
        with pytest.raises(ValueError):
            source[0].getpixel((0, 0))
        checked.append(image.size)
        return original_save(image, *args, **kwargs)

    monkeypatch.setattr(Image, "open", open_image)
    monkeypatch.setattr(Image.Image, "resize", resize)
    monkeypatch.setattr(Image.Image, "save", save)
    monkeypatch.setattr(screenshot_utils, "get_hd_photo_mode", lambda: "off")
    assert screenshot_utils.overlay_timestamp_badge(str(path), "00:42")
    assert checked == [(1280, 711) if orientation == 1 else (711, 1280)]
