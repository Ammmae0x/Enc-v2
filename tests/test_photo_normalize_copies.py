"""JPEG normalization can use owned decoded RGB data without a redundant copy."""
from PIL import Image, ImageOps

import pytest

from bot.utils import os_utils


@pytest.mark.parametrize("orientation", [1, 2, 6, 8])
@pytest.mark.parametrize("mode", ["off", "hd"])
def test_photo_orients_when_needed_without_redundant_copy(monkeypatch, tmp_path, orientation, mode):
    src = tmp_path / "source.jpg"
    with Image.new("RGB", (640, 360), "red") as im:
        im.paste((0, 255, 0), (0, 0, 320, 180))
        exif = im.getexif()
        exif[274] = orientation
        im.save(src, "JPEG", quality=95, exif=exif)

    # Compare decoded output to a physically oriented source, avoiding
    # any assumption about the ordering of EXIF transformation methods.
    reference = tmp_path / "reference.png"
    with Image.open(src) as im:
        with ImageOps.exif_transpose(im) as oriented:
            oriented.save(reference, "PNG")
    expected = tmp_path / "expected.jpg"
    assert os_utils.prepare_hd_photo(str(reference), str(expected), mode=mode)
    calls = []
    original = ImageOps.exif_transpose

    def spy(image, *args, **kwargs):
        calls.append(image.size)
        return original(image, *args, **kwargs)

    monkeypatch.setattr(os_utils.ImageOps, "exif_transpose", spy)
    actual = tmp_path / "actual.jpg"
    assert os_utils.prepare_hd_photo(str(src), str(actual), mode=mode)
    assert len(calls) == (0 if orientation == 1 else 1)
    assert actual.read_bytes() == expected.read_bytes()
