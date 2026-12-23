"""Contact sheet orientation should preserve pixels without copying normal frames."""
from PIL import Image, ImageOps

import pytest

from bot.utils import sheet_utils


@pytest.mark.parametrize("orientation", [1, 2, 3, 4, 5, 6, 7, 8])
def test_sheet_applies_exif_orientation_only_when_required(monkeypatch, tmp_path, orientation):
    frame = tmp_path / "frame.jpg"
    with Image.new("RGB", (320, 180), "red") as src:
        # Distinct colors make rotations and mirror directions observable.
        src.paste((0, 255, 0), (0, 0, 160, 90))
        src.paste((0, 0, 255), (160, 90, 320, 180))
        exif = src.getexif()
        exif[274] = orientation
        src.save(frame, "JPEG", quality=95, exif=exif)

    normal = tmp_path / "normal.png"
    with Image.open(frame) as src:
        with ImageOps.exif_transpose(src) as transposed:
            transposed.save(normal, "PNG")
    expected = tmp_path / "expected.png"
    sheet_utils.render_contact_sheet([(1.0, str(normal))], str(expected), rows=2, cols=2, as_png=True)

    calls = []
    original = ImageOps.exif_transpose

    def spy(image, *args, **kwargs):
        calls.append(image.size)
        return original(image, *args, **kwargs)

    monkeypatch.setattr(sheet_utils.ImageOps, "exif_transpose", spy)
    actual = tmp_path / "actual.png"
    sheet_utils.render_contact_sheet([(1.0, str(frame))], str(actual), rows=2, cols=2, as_png=True)
    # Header dimensions must not require a full decoded/transposed copy.
    # Only the single rendered tile of a genuinely rotated/mirrored frame may be transposed.
    assert len(calls) == (0 if orientation == 1 else 1)
    with Image.open(actual) as a, Image.open(expected) as b:
        assert a.size == b.size
        assert a.tobytes() == b.tobytes()
