"""Select a frame before rendering overlays, without touching borrowed files."""

import asyncio
import os
import uuid
from pathlib import Path

from PIL import Image, ImageStat

from bot.config import _bot


def luminance(path):
    try:
        with Image.open(path) as image, image.convert("L") as gray:
            return ImageStat.Stat(gray).mean[0]
    except (OSError, ValueError):
        return None


async def select_frame(extract, timestamp, duration, output):
    if not await extract(timestamp, output):
        return False, timestamp
    if not getattr(_bot, "smart_frame_avoid_black", True):
        return True, timestamp
    score = await asyncio.to_thread(luminance, output)
    selected = timestamp
    if score is None or score >= 12:
        return True, selected
    previous = timestamp
    for delta in (3, 6):
        at = min(timestamp + delta, max(0, duration - 0.05))
        if at <= previous:
            break
        previous = at
        candidate = Path(output).with_name(f".candidate_{uuid.uuid4().hex}.jpg")
        try:
            if await extract(at, str(candidate)):
                mean = await asyncio.to_thread(luminance, candidate)
                if mean is not None and mean > score:
                    os.replace(candidate, output)
                    selected, score = at, mean
                    if score >= 12:
                        break
        finally:
            candidate.unlink(missing_ok=True)
    return True, selected
