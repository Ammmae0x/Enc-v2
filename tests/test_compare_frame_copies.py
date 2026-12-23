"""Visual compare preserves RGB crops without duplicating full RGB frames."""
from PIL import Image

import pytest

from bot.utils import compare_utils


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_compare_converts_only_non_rgb_frames(monkeypatch, tmp_path, mode):
    source = tmp_path / "source.png"
    encoded = tmp_path / "encoded.png"
    with Image.new("RGB", (640, 360), (100, 170, 230)) as im:
        im.paste((180, 70, 40), (100, 80, 500, 280))
        im.save(source)
        with im.convert(mode) as other:
            other.save(encoded)

    expected = tmp_path / "expected.png"
    # An RGB copy of the encoded image establishes the reference pixels.
    compare_utils.render_compare_png([(1, 20, str(source), str(source))], str(expected), metrics={})

    conversions = []
    original = Image.Image.convert

    def convert(im, mode=None, *args, **kwargs):
        if im.size == (640, 360) and mode == "RGB":
            conversions.append(im.mode)
        return original(im, mode, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "convert", convert)
    actual = tmp_path / "actual.png"
    compare_utils.render_compare_png([(1, 20, str(source), str(encoded))], str(actual), metrics={})
    assert conversions == ([] if mode == "RGB" else ["RGBA", "RGBA"])
    assert actual.read_bytes() == expected.read_bytes()
