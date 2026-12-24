"""Fallback storyboards must never resemble measured video timestamps."""
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from bot.utils import storyboard


@pytest.mark.parametrize("tiles", [2, 6, 8])
def test_placeholder_labels_missing_frames_without_fake_timestamps(monkeypatch, tiles):
    labels = []
    original = ImageDraw.ImageDraw.text

    def capture(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    jpeg = storyboard.generate_placeholder_strip("synthetic-id", tiles=tiles)
    with Image.open(BytesIO(jpeg)) as decoded:
        assert decoded.size == (160 * tiles, 90)
        assert decoded.format == "JPEG"
        decoded.load()
    assert labels == ["No cached frame"] * tiles
