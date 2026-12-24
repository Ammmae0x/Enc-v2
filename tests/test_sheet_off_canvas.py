"""Off-mode generated sheets should avoid a full-size lossy intermediate."""
from PIL import Image, ImageChops, ImageDraw, ImageStat
import pytest

from bot.utils import os_utils, sheet_utils


@pytest.mark.parametrize("portrait", [False, True])
def test_off_sheet_saves_from_lossless_canvas(tmp_path, monkeypatch, portrait):
    frame = tmp_path / "frame.jpg"
    size = (640, 960) if portrait else (960, 640)
    with Image.linear_gradient("L").resize(size).convert("RGB") as img:
        draw = ImageDraw.Draw(img)
        for i in range(0, size[0], 23):
            draw.line((i, 0, size[0] - i, size[1]), fill=(210, 34, 125), width=4)
        img.save(frame, "JPEG", quality=95)
    items = [(float(i), str(frame)) for i in range(25)]
    png, out, reference = (tmp_path / name for name in ("ref.png", "out.jpg", "expected.jpg"))
    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "off")
    sheet_utils.render_contact_sheet(items, str(png), rows=5, cols=5, as_png=True)
    with Image.open(png) as image:
        assert os_utils.prepare_hd_canvas(image, str(reference), mode="off") == str(reference)
    sheet_utils.render_contact_sheet(items, str(out), rows=5, cols=5)
    with Image.open(out) as actual, Image.open(reference) as expected:
        assert actual.size == expected.size
        assert max(actual.size) == 1280
        with ImageChops.difference(actual, expected) as diff:
            assert max(ImageStat.Stat(diff).mean) == 0
    assert out.read_bytes() == reference.read_bytes()
    assert not list(tmp_path.glob("*.tmp"))


def test_off_sheet_falls_back_if_direct_preparation_fails(tmp_path, monkeypatch):
    frame = tmp_path / "frame.jpg"
    with Image.new("RGB", (320, 640), "red") as image:
        image.save(frame)
    out = tmp_path / "out.jpg"
    monkeypatch.setattr(sheet_utils, "get_hd_photo_mode", lambda: "off")
    monkeypatch.setattr(sheet_utils, "prepare_hd_canvas", lambda *args, **kwargs: None, raising=False)
    sheet_utils.render_contact_sheet([(1.0, str(frame))], str(out), rows=5, cols=5)
    with Image.open(out) as image:
        assert max(image.size) == 1280
    assert not list(tmp_path.glob("*.tmp"))
