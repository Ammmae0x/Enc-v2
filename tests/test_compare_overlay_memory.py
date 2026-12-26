"""Bounded compare-report compositing preserves pixels and output encoding."""
from PIL import Image, ImageDraw
import pytest

from bot.utils import compare_utils


def test_overlay_bands_match_full_composite(monkeypatch):
    with Image.new("RGBA", (310, 397), (50, 60, 70, 255)) as canvas:
        with Image.new("RGBA", canvas.size) as overlay:
            draw = ImageDraw.Draw(overlay)
            draw.rounded_rectangle((14, 119, 200, 158), radius=6, fill=(100, 140, 180, 215))
            draw.rectangle((130, 150, 309, 203), fill=(211, 37, 120, 252))
            draw.ellipse((10, 384, 70, 396), fill=(90, 110, 80, 17))
            with Image.alpha_composite(canvas, overlay) as expected:
                original = Image.alpha_composite
                sizes = []

                def bounded(background, band):
                    sizes.append(background.size)
                    assert band.size == background.size
                    return original(background, band)

                monkeypatch.setattr(Image, "alpha_composite", bounded)
                compare_utils._composite_compare_overlay(canvas, overlay)
                assert canvas.tobytes() == expected.tobytes()
                assert len(sizes) == 3
                assert all(w == 310 and h <= 128 for w, h in sizes)


@pytest.mark.parametrize("zoom,crop", [(1, (80, 60)), (2, (320, 180)), (4, (320, 180))])
def test_compare_png_byte_identical_to_full_overlay(tmp_path, monkeypatch, zoom, crop):
    source, encoded = tmp_path / "source.png", tmp_path / "encoded.png"
    with Image.new("RGB", (640, 360), "#345678") as frame:
        frame.paste("#99aacc", (80, 50, 300, 200))
        frame.save(source)
    with Image.new("RGB", (480, 270), "#345777") as frame:
        frame.paste("#99aabb", (60, 38, 225, 150))
        frame.save(encoded)
    pairs = [(1.2, 20, str(source), str(encoded)), (3.4, 80, str(source), str(encoded))]
    ref, actual = tmp_path / "ref.png", tmp_path / "actual.png"

    def full_composite(canvas, overlay):
        with Image.alpha_composite(canvas, overlay) as result:
            canvas.paste(result)

    with monkeypatch.context() as patch:
        patch.setattr(compare_utils, "_composite_compare_overlay", full_composite)
        compare_utils.render_compare_png(pairs, str(ref), metrics={"ssim": 0.962}, zoom_factor=zoom, crop_size=crop)
    compare_utils.render_compare_png(pairs, str(actual), metrics={"ssim": 0.962}, zoom_factor=zoom, crop_size=crop)
    assert actual.read_bytes() == ref.read_bytes()
