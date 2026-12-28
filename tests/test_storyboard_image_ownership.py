"""Storyboard composer retains caller ownership and closes scratch images."""

import io
from unittest.mock import patch

import pytest
from PIL import Image, ImageOps

from bot.utils import storyboard


def _legacy(frames, tile_w=160, tile_h=90):
    with Image.new("RGB", (tile_w * len(frames), tile_h), (14, 21, 35)) as sheet:
        for idx, frame in enumerate(frames):
            with frame.convert("RGB") as rgb, ImageOps.contain(
                rgb, (tile_w, tile_h), Image.Resampling.LANCZOS
            ) as tile:
                sheet.paste(tile, (idx * tile_w + (tile_w - tile.width) // 2, (tile_h - tile.height) // 2))
        with io.BytesIO() as buf:
            sheet.save(buf, format="JPEG", quality=72, optimize=True)
            return buf.getvalue()


def test_existing_rgb_frames_are_not_converted_and_output_is_identical(monkeypatch):
    with Image.new("RGB", (240, 360), (10, 40, 90)) as rgb, Image.new(
        "RGBA", (360, 240), (20, 80, 140, 200)
    ) as rgba:
        expected = _legacy([rgb, rgba])
        real_convert = Image.Image.convert
        converted = []

        def track(image, *args, **kwargs):
            converted.append(image)
            return real_convert(image, *args, **kwargs)

        monkeypatch.setattr(Image.Image, "convert", track)
        assert storyboard.compose_strip_jpeg([rgb, rgba]) == expected
        assert rgb not in converted
        assert any(img is rgba for img in converted)
        assert rgb.getpixel((0, 0)) == (10, 40, 90)
        assert rgba.getpixel((0, 0)) == (20, 80, 140, 200)


def test_composer_closes_owned_images_when_paste_fails(monkeypatch):
    with Image.new("RGBA", (200, 100)) as frame:
        original_new = Image.new
        original_convert = Image.Image.convert
        original_contain = ImageOps.contain
        owned = []

        def track_new(*args, **kwargs):
            image = original_new(*args, **kwargs)
            owned.append(image)
            return image

        def track_convert(image, *args, **kwargs):
            result = original_convert(image, *args, **kwargs)
            owned.append(result)
            return result

        def track_contain(image, *args, **kwargs):
            result = original_contain(image, *args, **kwargs)
            owned.append(result)
            return result

        monkeypatch.setattr(Image, "new", track_new)
        monkeypatch.setattr(Image.Image, "convert", track_convert)
        monkeypatch.setattr(ImageOps, "contain", track_contain)
        with patch.object(Image.Image, "paste", side_effect=RuntimeError("paste failed")):
            with pytest.raises(RuntimeError, match="paste failed"):
                storyboard.compose_strip_jpeg([frame])
        assert len(owned) >= 3
        for image in owned:
            with pytest.raises(ValueError, match="closed"):
                image.getpixel((0, 0))
        assert frame.getpixel((0, 0)) == (0, 0, 0, 0)


def test_placeholder_frames_close_even_if_composition_fails(monkeypatch):
    captured = []

    def fail(frames, **kwargs):
        captured.extend(frames)
        raise RuntimeError("compose failed")

    monkeypatch.setattr(storyboard, "compose_strip_jpeg", fail)
    with pytest.raises(RuntimeError, match="compose failed"):
        storyboard.generate_placeholder_strip("synthetic")
    assert len(captured) == 6
    for image in captured:
        with pytest.raises(ValueError, match="closed"):
            image.getpixel((0, 0))
