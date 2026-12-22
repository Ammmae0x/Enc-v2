"""An unreadable extracted image is not a successfully selected frame."""

from pathlib import Path

from PIL import Image

from bot.config import _bot
from bot.utils.frame_selection import luminance, select_frame


async def test_unreadable_first_frame_uses_readable_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", True)
    output = tmp_path / "frame.jpg"

    async def extract(at, dest):
        if at == 0:
            Path(dest).write_bytes(b"not an image")
        else:
            Image.new("L", (20, 20), 80).save(dest, "JPEG")
        return True

    assert await select_frame(extract, 0, 20, str(output)) == (True, 3)
    assert luminance(output) == 80
    assert list(tmp_path.iterdir()) == [output]


async def test_all_unreadable_frames_are_not_returned_as_success(tmp_path, monkeypatch):
    monkeypatch.setattr(_bot, "smart_frame_avoid_black", True)
    output = tmp_path / "frame.jpg"
    attempts = []

    async def extract(at, dest):
        attempts.append(at)
        Path(dest).write_bytes(b"not an image")
        return True

    assert await select_frame(extract, 0, 20, str(output)) == (False, 0)
    assert attempts == [0, 3, 6]
    assert not list(tmp_path.iterdir())
