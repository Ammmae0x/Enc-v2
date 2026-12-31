"""Prepare Telegram covers from the original input while the job owns it."""

import asyncio
import math
from pathlib import Path

import aiofiles

from bot.utils.file_io import file_io, temporary_directory
from bot.utils.media_profile import probe_media_profile, visual_track_seek_window
from bot.utils.media_sampling import display_frame_scale, run
from bot.utils.os_utils import (
    _normalize_telegram_jpeg,
    is_image_blank_or_black,
    prepare_hd_canvas,
)

_COVER_SLOT = asyncio.Semaphore(1)
_MAX_IMAGE_BYTES = 8 * 1024**2
_MAX_IMAGE_PIXELS = 16_777_216
_CELL = 624
_GUTTER = 8
_GRID_SIDE = 4


def _pixels(media):
    if isinstance(media, dict):
        width, height = media.get("width"), media.get("height")
    else:
        width, height = getattr(media, "width", None), getattr(media, "height", None)
    return width * height if type(width) is int and type(height) is int and width > 0 and height > 0 else 0


def _normalize_image(path, output, *, minimum_pixels=0, original_pixels=0):
    from PIL import Image

    try:
        if not 0 < Path(path).stat().st_size <= _MAX_IMAGE_BYTES:
            return 0
        with Image.open(path) as image:
            if not 0 < image.width * image.height <= _MAX_IMAGE_PIXELS:
                return 0
            if image.format not in {"JPEG", "PNG", "WEBP", "AVIF"}:
                return 0
            pixels = original_pixels or image.width * image.height
        if pixels > minimum_pixels and _normalize_telegram_jpeg(path, output):
            return pixels
    except (OSError, ValueError, Image.DecompressionBombError):
        pass
    return 0


async def _extract_still(source, output, *, stream="0:V:0", timestamp=None, edge=_CELL):
    seek = ("-ss", f"{timestamp:.6f}") if timestamp is not None else ()
    try:
        await run(
            "-loglevel", "error", *seek, "-protocol_whitelist", "file",
            "-max_pixels", _MAX_IMAGE_PIXELS, "-threads", "1", "-filter_threads", "1", "-i", str(Path(source).absolute()), "-map", stream,
            "-vf", display_frame_scale(edge, edge), "-frames:v", "1",
            "-threads", "1", "-q:v", "2", "-y", output,
            timeout=8,
        )
        return await file_io(Path(output).is_file)
    except (OSError, RuntimeError, TimeoutError):
        return False


async def _download_public_image(url, path):
    from bot.utils.public_http import request

    async with request("GET", url, timeout=5) as response:
        if response.status != 200 or (response.content_length or 0) > _MAX_IMAGE_BYTES:
            return False
        size = 0
        async with aiofiles.open(path, "wb") as stream:
            async for chunk in response.content.iter_chunked(65536):
                size += len(chunk)
                if size > _MAX_IMAGE_BYTES:
                    return False
                await stream.write(chunk)
        return size > 0


async def _download_telegram_image(client, media, path):
    if not getattr(media, "file_id", None) or not 0 < (getattr(media, "file_size", 0) or 0) <= _MAX_IMAGE_BYTES:
        return False
    from bot.utils.tg_gate import tg_gate

    async with asyncio.timeout(6), tg_gate.media_download_slot():
        return bool(await client.download_media(media.file_id, file_name=str(path.absolute())))


async def _source_cover(source, profile, message, client, urls, folder, output):
    best = 0
    raw = folder / "candidate.jpg"
    streams = [
        stream for stream in profile.get("streams", ())
        if (stream.get("disposition") or {}).get("attached_pic") == 1
        and type(stream.get("index")) is int
        and 0 < _pixels(stream) <= _MAX_IMAGE_PIXELS
    ]
    for stream in sorted(streams, key=_pixels, reverse=True)[:4]:
        if await _extract_still(source, raw, stream=f"0:{stream['index']}", edge=2560):
            best = await file_io(_normalize_image, raw, output, original_pixels=_pixels(stream))
            if best:
                break
        await file_io(raw.unlink, missing_ok=True)

    media = getattr(message, "video", None) or getattr(message, "document", None)
    photo = getattr(media, "video_cover", None)
    candidates = [photo, *(getattr(photo, "thumbs", None) or ()), *(getattr(media, "thumbs", None) or ())]
    if client is not None:
        for candidate in sorted((item for item in candidates if item is not None), key=_pixels, reverse=True)[:4]:
            if _pixels(candidate) and _pixels(candidate) <= best:
                break
            await file_io(raw.unlink, missing_ok=True)
            try:
                if await _download_telegram_image(client, candidate, raw):
                    score = await file_io(_normalize_image, raw, output, minimum_pixels=best)
                    if score:
                        best = score
                        break
            except Exception:
                # File references may have expired. Keep trying other source candidates.
                continue

    for url in urls[:3]:
        await file_io(raw.unlink, missing_ok=True)
        try:
            if await _download_public_image(url, raw):
                best = await file_io(_normalize_image, raw, output, minimum_pixels=best) or best
        except Exception:
            # URLs may be signed. Keep them out of logs and job metadata.
            continue
    return output if best else None


async def _grid_frame(source, folder, index, timestamps):
    path = folder / f"frame-{index:02}.jpg"
    for timestamp in timestamps:
        await file_io(path.unlink, missing_ok=True)
        if await _extract_still(source, path, timestamp=timestamp) and not await file_io(is_image_blank_or_black, path):
            return path, timestamp
    return None


def _compose_grid(frames, output, *, side=_GRID_SIDE, timestamps=True, header="", companion=False):
    from PIL import Image, ImageDraw, ImageFont

    with Image.open(frames[0][0]) as first:
        width, height = first.size
    # Keep even ultra-wide or tall material within Telegram's cover aspect limit.
    width, height = max(width, height // 12, 2), max(height, width // 12, 2)
    strip = 36 if header else 0
    canvas_size = (width * side + _GUTTER * (side + 1), height * side + _GUTTER * (side + 1) + strip)
    with Image.new("RGB", canvas_size, "#10151e") as canvas:
        draw = ImageDraw.Draw(canvas)
        try:
            font = ImageFont.load_default(size=max(10, min(22, height // 13)))
        except TypeError:  # Pillow 10.0 supplies only a fixed-size default font.
            font = ImageFont.load_default()
        _, _, _, label_bottom = font.getbbox("00:00")
        if header and canvas.width >= 180:
            draw.text((_GUTTER + 6, 8), header, font=font, fill="#e4edf8")
        for index, (path, timestamp) in enumerate(frames):
            row, col = divmod(index, side)
            x, y = _GUTTER + col * (width + _GUTTER), strip + _GUTTER + row * (height + _GUTTER)
            with Image.open(path) as frame:
                frame.thumbnail((width, height), Image.Resampling.LANCZOS)
                canvas.paste(frame, (x + (width - frame.width) // 2, y + (height - frame.height) // 2))
            if timestamps and width >= 96 and height >= 64:
                minutes, seconds = divmod(int(timestamp), 60)
                label = f"{minutes // 60}:{minutes % 60:02}:{seconds:02}" if minutes >= 60 else f"{minutes:02}:{seconds:02}"
                left, top = x + 7, y + height - label_bottom - 12
                draw.rounded_rectangle((left, top, left + draw.textlength(label, font=font) + 12, y + height - 5),
                                       radius=4, fill="#10151e")
                draw.text((left + 6, top + 1), label, font=font, fill="#e4edf8")
        if companion:
            return prepare_hd_canvas(canvas, output, mode="hd")
        return _normalize_telegram_jpeg(None, output, source_image=canvas)


async def _grid_cover(
    source, offset, duration, folder, output, *, side=_GRID_SIDE, timestamps=True, header="", companion=False,
):
    if not math.isfinite(duration) or duration <= 0:
        return None
    # Find real pictures at the edges before spreading the remaining seeks over the video.
    edges = (0.025, 0.07, 0.14, 0.23, 0.33)
    first = await _grid_frame(source, folder, 0, (offset + duration * p for p in edges))
    if first is None:
        return None
    last_index = side * side - 1
    last = await _grid_frame(source, folder, last_index, (offset + duration * (1 - p) for p in edges))
    if last is None:
        return None
    step = (last[1] - first[1]) / last_index
    frames = [first]
    for index in range(1, last_index):
        frame = await _grid_frame(
            source, folder, index,
            (first[1] + step * (index + offset) for offset in (0, 0.35, -0.35)),
        )
        frames.append(frame)
    frames.append(last)
    # For a black segment between scenes, fill from the closest usable tile.
    # Display that tile's original time rather than labeling the skipped seek.
    valid = [index for index, frame in enumerate(frames) if frame]
    frames = [frame or frames[min(valid, key=lambda other: abs(other - index))]
              for index, frame in enumerate(frames)]
    return await file_io(
        _compose_grid, frames, output, side=side, timestamps=timestamps, header=header, companion=companion,
    )


async def prepare_original_video_cover(
    mode, source, output, *, message=None, client=None, urls=(),
    grid_layout="4x4", grid_timestamps=True, grid_header=False, grid_companion=False,
):
    """Return an owned JPEG; remove all scratch files on success, error or cancellation."""
    try:
        async with _COVER_SLOT, asyncio.timeout(75):
            if not source or not await file_io(Path(source).is_file):
                return None
            profile = await probe_media_profile(str(Path(source).absolute()))
            parent = Path(output).parent
            await file_io(parent.mkdir, parents=True, exist_ok=True)
            async with temporary_directory(dir=parent, prefix=".cover-") as scratch:
                folder = Path(scratch)
                if mode == "source":
                    return await _source_cover(source, profile, message, client, urls, folder, output)
                if mode == "grid_4x4":
                    offset, duration = visual_track_seek_window(profile)
                    side = {"2x2": 2, "3x3": 3, "4x4": 4}.get(grid_layout, 4)
                    return await _grid_cover(
                        source, offset, duration, folder, output, side=side, timestamps=grid_timestamps,
                        header=_grid_header(profile, duration) if grid_header else "",
                        companion=grid_companion,
                    )
    except (OSError, RuntimeError, TimeoutError, ValueError):
        # A source cover is optional. An earlier candidate might already be usable.
        return output if await file_io(Path(output).is_file) else None
    return None


async def prepare_custom_video_cover(path, output):
    """Use the saved custom thumbnail at its available resolution."""
    if path and await file_io(_normalize_image, path, output):
        return output
    return None


def _grid_header(profile, duration):
    width, height = profile.get("width"), profile.get("height")
    fields = [f"{width}x{height}"] if width and height else []
    if math.isfinite(duration) and duration > 0:
        hours, seconds = divmod(int(duration), 3600)
        minutes, seconds = divmod(seconds, 60)
        fields.append(f"{hours}:{minutes:02}:{seconds:02}")
    codec = str(profile.get("vcodec") or "")[:16]
    if codec.isascii() and codec.isalnum():
        fields.append(codec.upper())
    return "  |  ".join(fields)
