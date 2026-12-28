"""Use the already-decoded RGB image, retaining the previous exact JPEG output."""

import io
import random

import pytest
from PIL import Image

from bot.utils import frame_selection


def _baseline_bytes(path):
    with Image.open(path) as img, img.convert("RGB") as rgb:
        rgb.thumbnail((320, 320), Image.Resampling.LANCZOS)
        for quality in (85, 75, 65, 50, 35):
            with io.BytesIO() as buf:
                rgb.save(buf, format="JPEG", quality=quality, optimize=True)
                if len(buf.getvalue()) < 200 * 1024:
                    return buf.getvalue()
    return None


@pytest.mark.parametrize("mode,fmt", [("RGB", "JPEG"), ("L", "PNG"), ("RGBA", "PNG")])
def test_telegram_jpeg_matches_original_conversion(monkeypatch, tmp_path, mode, fmt):
    source = tmp_path / ("source.jpg" if fmt == "JPEG" else "source.png")
    target = tmp_path / "result.jpg"
    channels = len(mode)
    pixels = random.Random(17).randbytes(640 * 360 * channels)
    with Image.frombytes(mode, (640, 360), pixels) as img:
        img.save(source, format=fmt)
    original = source.read_bytes()
    expected = _baseline_bytes(source)
    assert expected is not None
    real_convert = Image.Image.convert
    calls = []

    def observed_convert(img, *args, **kwargs):
        if args and args[0] == "RGB":
            calls.append(img.mode)
        return real_convert(img, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "convert", observed_convert)
    assert frame_selection._save_telegram_jpeg(str(source), str(target)) == str(target)
    assert target.read_bytes() == expected
    assert source.read_bytes() == original
    if mode == "RGB":
        assert "RGB" not in calls, "already-RGB image must not allocate a duplicate conversion"
    else:
        assert mode in calls
