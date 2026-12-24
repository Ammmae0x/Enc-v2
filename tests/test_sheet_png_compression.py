"""Generated PNG contact sheets remain lossless without expensive level-9 optimization."""
from PIL import Image, ImageDraw
import pytest

from bot.utils import sheet_utils


@pytest.mark.parametrize("portrait", [False, True])
def test_sheet_png_uses_balanced_lossless_compression(tmp_path, monkeypatch, portrait):
    size = (360, 640) if portrait else (640, 360)
    frame = tmp_path / "frame.jpg"
    with Image.linear_gradient("L").resize(size).convert("RGB") as image:
        draw = ImageDraw.Draw(image)
        for x in range(0, size[0], 13):
            draw.line((x, 0, size[0] - x, size[1]), fill=(200, 80, 50), width=3)
        image.save(frame, "JPEG", quality=95)

    items = [(float(i), str(frame)) for i in range(25)]
    old, new = tmp_path / "old.png", tmp_path / "new.png"
    original_save = Image.Image.save
    calls = []

    def save(image, target, format=None, **kwargs):
        if format == "PNG":
            calls.append(dict(kwargs))
            if str(target).startswith(str(old)):
                kwargs = {"optimize": True}
        return original_save(image, target, format, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save)
    for path in (old, new):
        sheet_utils.render_contact_sheet(items, str(path), rows=5, cols=5, as_png=True)
    assert calls == [{"compress_level": 6}, {"compress_level": 6}]
    with Image.open(old) as expected, Image.open(new) as actual:
        assert actual.format == "PNG"
        assert actual.size == expected.size
        assert actual.tobytes() == expected.tobytes()
    assert not list(tmp_path.glob("*.tmp"))
