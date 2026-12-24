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


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_compare_releases_source_before_full_encoded_alignment(monkeypatch, tmp_path, mode):
    source = tmp_path / "source.png"
    encoded = tmp_path / "encoded.png"
    with Image.new(mode, (1000, 560), "red") as im:
        im.save(source)
    with Image.new("RGB", (640, 360), "blue") as im:
        im.save(encoded)

    opened_sources = []
    converted_sources = []
    closed = set()
    full_alignments = 0
    original_open, original_close = Image.open, Image.Image.close
    original_resize = Image.Image.resize
    original_convert = Image.Image.convert

    def observe_open(path, *args, **kwargs):
        image = original_open(path, *args, **kwargs)
        if str(path) == str(source):
            opened_sources.append(image)
        return image

    def observe_close(image, *args, **kwargs):
        closed.add(id(image))
        return original_close(image, *args, **kwargs)

    def observe_convert(image, *args, **kwargs):
        converted = original_convert(image, *args, **kwargs)
        if any(image is im for im in opened_sources):
            converted_sources.append(converted)
        return converted

    def observe_resize(image, size, *args, **kwargs):
        nonlocal full_alignments
        if size == (1000, 560) and image.size == (640, 360):
            full_alignments += 1
            assert opened_sources and all(id(im) in closed for im in opened_sources)
            assert all(id(im) in closed for im in converted_sources)
        return original_resize(image, size, *args, **kwargs)

    monkeypatch.setattr(Image, "open", observe_open)
    monkeypatch.setattr(Image.Image, "close", observe_close)
    monkeypatch.setattr(Image.Image, "resize", observe_resize)
    monkeypatch.setattr(Image.Image, "convert", observe_convert)
    compare_utils.render_compare_png(
        [(1, 20, str(source), str(encoded))], str(tmp_path / "out.png"), metrics={}
    )
    assert full_alignments == 2
    assert len(converted_sources) == (2 if mode == "RGBA" else 0)
