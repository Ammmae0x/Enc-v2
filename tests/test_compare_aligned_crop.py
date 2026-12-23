"""Compare should crop the source directly when aligning different aspect ratios."""
from PIL import Image

import pytest

from bot.utils import compare_utils


@pytest.mark.parametrize(
    "source_size,encoded_size,expected_box",
    [
        ((640, 360), (360, 640), (219, 0, 421, 360)),
        ((360, 640), (640, 360), (0, 219, 360, 421)),
    ],
)
def test_compare_alignment_avoids_intermediate_source_crop(
    monkeypatch, tmp_path, source_size, encoded_size, expected_box
):
    source = tmp_path / "source.png"
    aligned = tmp_path / "aligned.png"
    encoded = tmp_path / "encoded.png"
    with Image.new("RGB", source_size, (100, 170, 230)) as im:
        w, h = source_size
        im.paste((180, 70, 40), (w // 4, h // 4, w * 3 // 4, h * 3 // 4))
        im.save(source)
        with im.crop(expected_box) as prealigned:
            prealigned.save(aligned)
    with Image.new("RGB", encoded_size, (130, 70, 180)) as im:
        im.save(encoded)

    expected = tmp_path / "reference.png"
    compare_utils.render_compare_png([(1, 20, str(aligned), str(encoded))], str(expected), metrics={}, crop_size=(120, 80))
    source_crops = []
    original = Image.Image.crop

    def crop(im, box=None):
        if im.size == source_size:
            source_crops.append(box)
        return original(im, box)

    monkeypatch.setattr(Image.Image, "crop", crop)
    actual = tmp_path / "actual.png"
    compare_utils.render_compare_png([(1, 20, str(source), str(encoded))], str(actual), metrics={}, crop_size=(120, 80))
    assert source_crops
    assert all(x2 - x1 <= 120 and y2 - y1 <= 80 for x1, y1, x2, y2 in source_crops)
    assert actual.read_bytes() == expected.read_bytes()
