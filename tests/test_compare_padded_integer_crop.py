"""Retain exact bicubic comparison pixels with bounded integer-upscale scratch."""
import random

from PIL import Image
import pytest

from bot.utils import compare_utils


@pytest.mark.parametrize("size,factor", [((64, 48), 2), ((48, 64), 3), ((65, 49), 4)])
def test_padded_integer_crop_matches_full_resize(size, factor):
    rng = random.Random(123)
    w, h = size
    target = (w * factor, h * factor)
    with Image.frombytes("RGB", size, rng.randbytes(w * h * 3)) as enc:
        with enc.resize(target, Image.Resampling.BICUBIC) as full:
            # Odd positions, borders, one-pixel tiles and random center regions.
            boxes = [(0, 0, 31, 29), (target[0] - 31, target[1] - 29, *target), (3, 5, 4, 6)]
            for _ in range(40):
                x, y = rng.randrange(target[0]), rng.randrange(target[1])
                boxes.append((x, y, min(target[0], x + 33), min(target[1], y + 27)))
            for box in boxes:
                with compare_utils._aligned_compare_crop(enc, target, box, Image.Resampling.BICUBIC) as got:
                    with full.crop(box) as expected:
                        assert got.size == expected.size
                        assert got.tobytes() == expected.tobytes()


def test_integer_compare_does_not_allocate_a_full_encoded_upscale(tmp_path, monkeypatch):
    rng = random.Random(45)
    src, enc = tmp_path / "src.png", tmp_path / "enc.png"
    with Image.frombytes("RGB", (640, 360), rng.randbytes(640 * 360 * 3)) as image:
        image.save(enc)
        with image.resize((1920, 1080), Image.Resampling.NEAREST) as large:
            large.save(src)
    reference, actual = tmp_path / "reference.png", tmp_path / "actual.png"
    pair = [(1, 20, str(src), str(enc))]
    original = Image.Image.resize
    helper = getattr(compare_utils, "_aligned_compare_crop", None)

    def full_crop(im, size, box, resample):
        with original(im, size, resample=resample) as resized:
            return resized.crop(box)

    monkeypatch.setattr(compare_utils, "_aligned_compare_crop", full_crop, raising=False)
    compare_utils.render_compare_png(pair, str(reference), metrics={})
    if helper is not None:
        monkeypatch.setattr(compare_utils, "_aligned_compare_crop", helper)
    sizes = []

    def observe(im, size, *args, **kwargs):
        if im.size == (640, 360):
            sizes.append(size)
        return original(im, size, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", observe)
    compare_utils.render_compare_png(pair, str(actual), metrics={})
    assert (1920, 1080) not in sizes
    assert actual.read_bytes() == reference.read_bytes()


@pytest.mark.parametrize("target,resample", [((96, 72), Image.Resampling.BICUBIC),
                                             ((32, 24), Image.Resampling.BICUBIC),
                                             ((128, 95), Image.Resampling.BICUBIC),
                                             ((128, 96), Image.Resampling.LANCZOS)])
def test_other_alignment_modes_preserve_full_resize(target, resample):
    rng = random.Random(98)
    box = (3, 5, min(target[0], 22), min(target[1], 21))
    with Image.frombytes("RGB", (64, 48), rng.randbytes(64 * 48 * 3)) as enc:
        with enc.resize(target, resample) as full:
            with full.crop(box) as expected:
                with compare_utils._aligned_compare_crop(enc, target, box, resample) as got:
                    assert got.tobytes() == expected.tobytes()
