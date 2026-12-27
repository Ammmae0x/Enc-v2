"""Contact sheet grid generator (`/sheet` & `AUTO_SHEET`) built on Pillow and screenshot_utils."""

from __future__ import annotations

from bot.utils.file_io import await_worker_completion, file_io
import asyncio
import math
import os
import re
import shlex
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot import LOGS, pyro, pyro_errors
from bot.utils.bot_utils import hbs, sync_to_async
from bot.utils.os_utils import (
    _parse_positive_float,
    get_hd_photo_mode,
    prepare_hd_photo,
    prepare_hd_canvas,
    sanitize_filename,
)
from bot.utils.sample_utils import (
    _visual_sampling_interval,
    format_hms,
    probe_media_details,
)
from bot.utils.screenshot_utils import (
    calculate_screenshot_timestamps,
    cleanup_screenshots,
    format_timestamp,
    generate_screenshots,
)
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.ui_utils import clamp_telegram_caption, html_escape, nsfw_delivery_caption, utf16_len

_PIL_NAMES = ("Image", "ImageDraw", "ImageFont", "ImageOps")


def _lazy_pil(name: str):
    if name in globals():
        return globals()[name]
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps

        mapping = {
            "Image": Image,
            "ImageDraw": ImageDraw,
            "ImageFont": ImageFont,
            "ImageOps": ImageOps,
        }
        globals().update(mapping)
        return mapping[name]
    except ImportError:
        for key in _PIL_NAMES:
            globals()[key] = None
        return None


def __getattr__(name: str):
    if name in _PIL_NAMES:
        return _lazy_pil(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_GRID_RE = re.compile(r"^(\d+)[x×](\d+)$", re.IGNORECASE)
_TG_PHOTO_MAX_BYTES = 9_500_000
_TG_PHOTO_MAX_DIM_SUM = 9800
_TG_PHOTO_MAX_ASPECT = 19.0
_SHEET_FRAME_SEMS: dict[int, asyncio.Semaphore] = {}


def _sheet_frame_concurrency() -> int:
    from bot.config import conf

    if getattr(conf, "IS_RAILWAY", False):
        return 1
    try:
        from bot.utils.telemetry import read_container_memory

        mem = read_container_memory(require_explicit_limit=True)
        lim = mem.get("effective_limit_bytes") or mem.get("limit_bytes")
        if isinstance(lim, (int, float)) and 0 < lim <= (1024**3):
            return 1
    except Exception:
        pass
    return 2


def get_sheet_frame_semaphore() -> asyncio.Semaphore:
    """Lightweight frame-extraction semaphore decoupled from heavy video-encode tools."""
    try:
        loop_key = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_key = 0
    sem = _SHEET_FRAME_SEMS.get(loop_key)
    if sem is None:
        if len(_SHEET_FRAME_SEMS) > 8:
            _SHEET_FRAME_SEMS.clear()
        sem = asyncio.Semaphore(_sheet_frame_concurrency())
        _SHEET_FRAME_SEMS[loop_key] = sem
    return sem


@dataclass
class SheetOptions:
    rows: int = 4
    cols: int = 4
    as_doc: bool = False
    auto_action: str | None = None


def parse_sheet_args(args: str | None) -> tuple[SheetOptions, list[str]]:
    """Parse `/sheet [RxC] [-doc] [-auto on|off|status] [url_or_path]`."""
    opts = SheetOptions()
    positionals: list[str] = []
    raw = str(args or "").strip()
    if not raw:
        return opts, positionals

    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-doc", "--doc", "-png"):
            opts.as_doc = True
            i += 1
            continue
        if low in ("-auto", "--auto"):
            nxt = tokens[i + 1].lower() if i + 1 < len(tokens) else ""
            if nxt in ("on", "true", "1", "enable"):
                opts.auto_action = "on"
            elif nxt in ("off", "false", "0", "disable"):
                opts.auto_action = "off"
            elif nxt in ("status", "state", ""):
                opts.auto_action = "status"
            else:
                raise ValueError(f"Invalid -auto value {nxt!r} (expected on/off/status).")
            i += 2 if i + 1 < len(tokens) else 1
            continue
        m = _GRID_RE.match(low)
        if m:
            r_raw, c_raw = int(m.group(1)), int(m.group(2))
            if r_raw <= 0 or c_raw <= 0:
                raise ValueError("Grid rows and columns must be positive integers.")
            opts.rows = max(2, min(5, r_raw))
            opts.cols = max(2, min(5, c_raw))
            i += 1
            continue
        if tok.startswith("-"):
            raise ValueError(f"Unknown flag {tok!r}. Use RxC (e.g. 4x4), -doc, or -auto on|off|status.")
        positionals.append(tok)
        i += 1

    return opts, positionals


def _load_sheet_font(size: int):
    ImageFont = _lazy_pil("ImageFont")
    if ImageFont is None:
        return None
    for candidate in (
        "fonts/Imprima_Love.ttf",
        "fonts/evolve.otf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow 10.0 has only the fixed-size bundled font.
        return ImageFont.load_default()


def _fit_sheet_line(draw, text: str, font, max_width: int, *, suffix: str = "") -> str:
    """Fit a single line by rendered width, reserving an optional fixed suffix."""
    clean = " ".join(text.split())

    def fits(value):
        box = draw.textbbox((0, 0), value, font=font)
        return box[2] - min(0, box[0]) <= max_width

    if fits(clean + suffix):
        return clean + suffix
    lo, hi = 0, len(clean)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(clean[:mid].rstrip() + "…" + suffix):
            lo = mid
        else:
            hi = mid - 1
    fitted = clean[:lo].rstrip() + "…" + suffix
    return fitted if fits(fitted) else suffix.strip(" |")


class _UnreadableSheetFrame(ValueError):
    """The contact sheet cannot reuse one of its decoded images."""


@contextmanager
def _open_sheet_frame(path, tile_size=None):
    Image = _lazy_pil("Image")
    try:
        image = Image.open(path)
    except OSError as exc:
        raise _UnreadableSheetFrame("Could not open a contact sheet frame.") from exc
    # Pillow Image.__exit__ handles file ownership but may keep the
    # decoded raster alive. Release it before the next tile is decoded.
    with closing(image):
        try:
            if tile_size and image.format == "JPEG" and image.mode in ("RGB", "L"):
                # A sheet only displays a small tile. Let libjpeg decode a reduced
                # raster rather than allocating a full 4K/8K RGB frame and
                # throwing nearly all of those pixels away. Keep at least 2x
                # the fitted tile resolution for the final antialiased resize.
                # Orientations that swap the axes must fit the upright image.
                width, height = image.size
                rotated = image.getexif().get(274, 1) in (5, 6, 7, 8)
                display_w, display_h = (height, width) if rotated else (width, height)
                scale = min(1.0, 2 * tile_size[0] / display_w, 2 * tile_size[1] / display_h)
                target = (max(1, math.ceil(width * scale)), max(1, math.ceil(height * scale)))
                if width >= target[0] * 2 and height >= target[1] * 2:
                    image.draft(image.mode, target)
            image.load()
        except OSError as exc:
            raise _UnreadableSheetFrame("Could not decode a contact sheet frame.") from exc
        yield image


def render_contact_sheet(
    frame_items: list[tuple[float, str]],
    out_path: str,
    *,
    rows: int = 4,
    cols: int = 4,
    filename: str = "video",
    duration: float = 0.0,
    width: int = 0,
    height: int = 0,
    vcodec: str | None = None,
    acodec: str | None = None,
    bitrate_bps: float = 0.0,
    file_size: int = 0,
    as_png: bool = False,
) -> str:
    """Composite extracted frames + dark metadata banner into one contact sheet image."""
    Image = _lazy_pil("Image")
    ImageDraw = _lazy_pil("ImageDraw")
    ImageOps = _lazy_pil("ImageOps")
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow is required for /sheet generation.")

    valid_items = [(ts, p) for ts, p in (frame_items or []) if p and os.path.isfile(p)]
    if not valid_items:
        raise _UnreadableSheetFrame("No valid video frames were extracted for the contact sheet.")

    rows = max(2, min(5, int(rows)))
    cols = max(2, min(5, int(cols)))

    # Determine source aspect ratio from first frame (or probed dimensions)
    src_w, src_h = width, height
    try:
        with closing(Image.open(valid_items[0][1])) as probe_im:
            # Image dimensions and EXIF orientation are available from metadata.
            # Do not decode/copy the first full-resolution frame just to size tiles.
            src_w, src_h = probe_im.size
            if ImageOps and probe_im.getexif().get(274, 1) in (5, 6, 7, 8):
                src_w, src_h = src_h, src_w
    except Exception:
        pass
    if src_w <= 0 or src_h <= 0:
        src_w, src_h = 1280, 720

    tile_w = 480 if cols <= 3 else (400 if cols == 4 else 336)
    tile_h = max(120, min(720, int(round(tile_w * (src_h / float(src_w))))))
    tile_h -= tile_h % 2

    pad = 12
    banner_h = 84
    canvas_w = cols * tile_w + (cols + 1) * pad
    canvas_h = banner_h + rows * tile_h + (rows + 1) * pad

    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 20, 26))
    try:
        draw = ImageDraw.Draw(canvas)

        # Top metadata banner
        draw.rectangle([0, 0, canvas_w, banner_h], fill=(26, 29, 38))
        draw.line([(0, banner_h - 1), (canvas_w, banner_h - 1)], fill=(48, 54, 72), width=2)

        title_font = _load_sheet_font(22)
        meta_font = _load_sheet_font(15)
        badge_font = _load_sheet_font(max(13, min(20, int(tile_h * 0.085))))

        banner_width = canvas_w - 2 * (pad + 4)
        disp_name = _fit_sheet_line(draw, str(filename or "video"), title_font, banner_width)
        draw.text((pad + 4, 14), disp_name, font=title_font, fill=(242, 245, 250))

        meta_parts = []
        if width > 0 and height > 0:
            meta_parts.append(f"{width}x{height}")
        elif src_w > 0 and src_h > 0:
            meta_parts.append(f"{src_w}x{src_h}")
        if vcodec or acodec:
            codec_str = " / ".join(p.upper() for p in (vcodec, acodec) if p)
            if codec_str:
                # Keep unusual legacy codec labels from consuming the space
                # needed by the remaining measured metadata.
                meta_parts.append(_fit_sheet_line(draw, codec_str, meta_font, banner_width // 3))
        if bitrate_bps and bitrate_bps > 0:
            meta_parts.append(f"{int(round(bitrate_bps / 1000.0))} kbps")
        if file_size and file_size > 0:
            meta_parts.append(hbs(int(file_size)))
        if duration and duration > 0:
            meta_parts.append(format_hms(duration))
        grid_label = f"Grid {rows}x{cols}"
        meta_line = _fit_sheet_line(
            draw, "  |  ".join(meta_parts), meta_font, banner_width,
            suffix="  |  " + grid_label if meta_parts else grid_label,
        )
        draw.text((pad + 4, 48), meta_line, font=meta_font, fill=(166, 178, 200))

        # Render each tile in RGB (avoiding full-res RGBA conversions and full-canvas overlays)
        for idx in range(rows * cols):
            r = idx // cols
            c = idx % cols
            x0 = pad + c * (tile_w + pad)
            y0 = banner_h + pad + r * (tile_h + pad)
            draw.rectangle([x0 - 1, y0 - 1, x0 + tile_w + 1, y0 + tile_h + 1], outline=(42, 47, 62), width=1)

            if idx >= len(valid_items):
                draw.rectangle([x0, y0, x0 + tile_w, y0 + tile_h], fill=(12, 13, 18))
                continue

            ts, img_path = valid_items[idx]
            with _open_sheet_frame(img_path, (tile_w, tile_h)) as im:
                # Pillow normally returns a full-pixel copy even for an unrotated image.
                # These frames are read-only and discarded after fitting the tile.
                needs_transpose = ImageOps and im.getexif().get(274, 1) in (2, 3, 4, 5, 6, 7, 8)
                work_im = im
                rgb_im = None
                fitted = None
                cell_bg = None
                try:
                    if needs_transpose:
                        work_im = ImageOps.exif_transpose(im)
                    rgb_im = work_im if work_im.mode == "RGB" else work_im.convert("RGB")
                    if ImageOps:
                        fitted = ImageOps.contain(rgb_im, (tile_w, tile_h))
                    else:
                        fitted = rgb_im.copy()
                        fitted.thumbnail((tile_w, tile_h))
                    if fitted.width == tile_w and fitted.height == tile_h:
                        canvas.paste(fitted, (x0, y0))
                    else:
                        cell_bg = Image.new("RGB", (tile_w, tile_h), (10, 11, 15))
                        off_x = (tile_w - fitted.width) // 2
                        off_y = (tile_h - fitted.height) // 2
                        cell_bg.paste(fitted, (off_x, off_y))
                        canvas.paste(cell_bg, (x0, y0))
                finally:
                    if cell_bg is not None:
                        cell_bg.close()
                    if fitted is not None and fitted is not rgb_im:
                        fitted.close()
                    if rgb_im is not None and rgb_im is not work_im:
                        rgb_im.close()
                    if work_im is not im:
                        work_im.close()

            badge = format_timestamp(ts, duration or max(t for t, _ in valid_items))
            try:
                bbox = draw.textbbox((0, 0), badge, font=badge_font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            except Exception:
                tw, th = int(len(badge) * 9), 14
                bbox = (0, 0, tw, th)
            bx_pad, by_pad, bm = 7, 4, 8
            px2 = min(canvas_w, x0 + tile_w - bm)
            py2 = min(canvas_h, y0 + tile_h - bm)
            px1 = max(x0, px2 - tw - bx_pad * 2)
            py1 = max(y0, py2 - th - by_pad * 2)
            bw, bh = px2 - px1, py2 - py1
            if bw > 2 and bh > 2:
                crop_rgba = canvas.crop((px1, py1, px2, py2)).convert("RGBA")
                pill_layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
                blended_pill = None
                blended_rgb = None
                try:
                    pdraw = ImageDraw.Draw(pill_layer)
                    pdraw.rounded_rectangle([0, 0, bw - 1, bh - 1], radius=5, fill=(0, 0, 0, 195))
                    pdraw.text((bx_pad - bbox[0], by_pad - bbox[1]), badge, font=badge_font, fill=(255, 255, 255, 248))
                    blended_pill = Image.alpha_composite(crop_rgba, pill_layer)
                    blended_rgb = blended_pill.convert("RGB")
                    canvas.paste(blended_rgb, (px1, py1))
                finally:
                    if blended_rgb is not None:
                        blended_rgb.close()
                    if blended_pill is not None:
                        blended_pill.close()
                    pill_layer.close()
                    crop_rgba.close()

        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        tmp_out = f"{out_path}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            if as_png:
                # PNG remains pixel-exact at ordinary zlib compression.
                # Avoid Pillow's slow exhaustive level-9 optimization on
                # large document-mode sheets; level 6 balances CPU and size.
                canvas.save(tmp_out, "PNG", compress_level=6)
            else:
                photo_mode = get_hd_photo_mode()
                if photo_mode == "off":
                    # Resize the lossless generated canvas before the first
                    # JPEG encode; the old full-size JPEG round-trip wasted
                    # CPU/disk and introduced an extra lossy generation.
                    if max(canvas.size) <= 1280:
                        canvas.save(tmp_out, "JPEG", quality=85, optimize=True)
                    elif not prepare_hd_canvas(canvas, tmp_out, mode="off"):
                        # Preserve the previous output fallback if direct
                        # normalization cannot prepare the photo.
                        canvas.save(tmp_out, "JPEG", quality=85, optimize=True)
                        prepare_hd_photo(tmp_out, tmp_out, mode="off")
                else:
                    canvas.save(tmp_out, "JPEG", quality=95, subsampling=0, optimize=True)
                    if os.path.getsize(tmp_out) > _TG_PHOTO_MAX_BYTES:
                        canvas.save(tmp_out, "JPEG", quality=90, subsampling=0, optimize=True)
                    if os.path.getsize(tmp_out) > _TG_PHOTO_MAX_BYTES:
                        canvas.save(tmp_out, "JPEG", quality=85, optimize=True)
                if os.path.getsize(tmp_out) > _TG_PHOTO_MAX_BYTES:
                    scaled = canvas.resize(
                        (max(320, int(canvas.width * 0.8)), max(240, int(canvas.height * 0.8)))
                    )
                    try:
                        scaled.save(tmp_out, "JPEG", quality=80, optimize=True)
                    finally:
                        scaled.close()
            os.replace(tmp_out, out_path)
        finally:
            if os.path.exists(tmp_out):
                try:
                    os.remove(tmp_out)
                except OSError:
                    pass
    finally:
        canvas.close()
    return out_path


async def generate_contact_sheet(
    video_path: str,
    work_dir: str,
    opts: SheetOptions,
    *,
    display_name: str | None = None,
    prefetched_meta: dict[str, Any] | None = None,
    prefetched_frames: list[tuple[float, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Extract `rows * cols` frames (or reuse `prefetched_frames`) and render a contact sheet inside `work_dir`."""
    await file_io(os.makedirs, work_dir, exist_ok=True)
    meta = prefetched_meta or await probe_media_details(video_path)
    start_time, duration = _visual_sampling_interval(meta)
    if duration <= 0:
        raise ValueError("Could not determine video duration for /sheet.")

    base_stem = Path(sanitize_filename(display_name or os.path.basename(video_path) or "video")).stem[:60]
    effective_as_doc = opts.as_doc or (get_hd_photo_mode() == "document")
    ext = ".png" if effective_as_doc else ".jpg"
    out_path = os.path.join(work_dir, f"{base_stem}_sheet_{opts.rows}x{opts.cols}{ext}")

    frames_dir = os.path.join(work_dir, f"frames_{uuid.uuid4().hex[:8]}")
    own_frames = False
    frame_items: list[tuple[float, str]] = []

    async def render(items):
        audio_streams = meta.get("audio_streams") or []
        acodec = (audio_streams[0].get("codec_name") or "").lower() if audio_streams else None
        # Keep the existing shared render executor, but wait for Pillow to
        # finish reading/writing before cancellation releases the frame pool.
        return await await_worker_completion(sync_to_async(
            render_contact_sheet,
            items,
            out_path,
            rows=opts.rows,
            cols=opts.cols,
            filename=display_name or os.path.basename(video_path),
            duration=duration,
            width=int(meta.get("width") or 0),
            height=int(meta.get("height") or 0),
            vcodec=meta.get("vcodec"),
            acodec=acodec,
            bitrate_bps=_parse_positive_float(meta.get("bitrate_bps")),
            file_size=int(meta.get("size_bytes") or 0),
            as_png=effective_as_doc,
        ))

    try:
        total_slots = opts.rows * opts.cols
        expected_count = len(calculate_screenshot_timestamps(duration, count=total_slots))
        borrowed_items: list[tuple[float, str]] = []
        if prefetched_frames:
            def available_frames() -> list[tuple[float, str]]:
                existing = [(ts, path) for ts, path in prefetched_frames if path and os.path.isfile(path)]
                return sorted(existing)[:total_slots]

            borrowed_items = await file_io(available_frames)
            if borrowed_items and len(borrowed_items) >= expected_count:
                try:
                    return (await render(borrowed_items)), meta
                except _UnreadableSheetFrame:
                    borrowed_items = []

        # A partial shared pool can leave most of the contact sheet blank.
        # Retry once through the existing bounded extraction path, except
        # when a short video already has every expected distinct frame.
        own_frames = True
        await file_io(os.makedirs, frames_dir, exist_ok=True)
        async def extract_frames():
            async with get_sheet_frame_semaphore():
                return await generate_screenshots(
                    video_path=video_path,
                    title=display_name,
                    count=total_slots,
                    work_dir=frames_dir,
                    overlay_timestamps=False,
                    duration=duration,
                    **({"start_time": start_time} if start_time else {}),
                )

        try:
            # A partial pool is already usable. Do not spend the caller's
            # entire 120-second auto-sheet budget trying to improve it.
            frame_items = (
                await asyncio.wait_for(extract_frames(), timeout=45.0)
                if borrowed_items else await extract_frames()
            )
        except Exception:
            if borrowed_items:
                try:
                    return (await render(borrowed_items)), meta
                except _UnreadableSheetFrame:
                    pass
            raise

        # Keep a usable partial pool if retrying did not improve coverage.
        # Never transfer ownership of these paths to the generated-frame cleanup.
        if borrowed_items and len(borrowed_items) >= len(frame_items):
            try:
                return (await render(borrowed_items)), meta
            except _UnreadableSheetFrame:
                pass
        if not frame_items:
            raise RuntimeError("Failed to extract frames for contact sheet.")

        return (await render(frame_items)), meta
    finally:
        if own_frames:
            if frame_items:
                cleanup_screenshots(frame_items, owned_dir=frames_dir)
            from .os_utils import async_rmtree

            await async_rmtree(frames_dir)


def format_sheet_caption(
    filename: str, opts: SheetOptions, meta: dict[str, Any], *, content_category: str | None = None,
) -> str:
    """Build concise HTML caption accompanying uploaded contact sheets (clamped <= 1024 UTF-16 units)."""
    res = (
        f"{int(meta.get('width') or 0)}x{int(meta.get('height') or 0)}"
        if meta.get("width") and meta.get("height")
        else "-"
    )
    codec = (meta.get("vcodec") or "video").upper()
    _, duration = _visual_sampling_interval(meta)
    dur = format_hms(duration)
    size_str = hbs(int(meta.get("size_bytes") or 0)) if meta.get("size_bytes") else "-"
    header = f"<b>🖼 Contact Sheet ({opts.rows}x{opts.cols})</b>\n<code>"
    label = nsfw_delivery_caption("", content_category, parse_mode="html")
    if label:
        header = label + "\n" + header
    footer = (
        f"</code>\n"
        f"• <code>{html_escape(res)}</code> | <code>{html_escape(codec)}</code> | "
        f"<code>{html_escape(size_str)}</code> | <code>{html_escape(dur)}</code>"
    )
    budget = max(0, 1024 - utf16_len(header) - utf16_len(footer))
    fname_clean = str(filename or "video")
    escaped_name = html_escape(fname_clean)
    if len(fname_clean) > 240 or utf16_len(escaped_name) > budget:
        max_raw = min(len(fname_clean), 239)
        lo, hi = 0, max_raw
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = html_escape(fname_clean[:mid].rstrip() + "…")
            if utf16_len(cand) <= budget:
                lo = mid
            else:
                hi = mid - 1
        escaped_name = html_escape((fname_clean[:lo].rstrip() + "…") if lo > 0 else "…")
        if utf16_len(escaped_name) > budget:
            escaped_name = ""
    cap = f"{header}{escaped_name}{footer}"
    if utf16_len(cap) > 1024:
        return clamp_telegram_caption(cap, 1024, parse_mode="html") or ""
    return cap


async def upload_contact_sheet(
    chat_id: int,
    sheet_path: str,
    caption_html: str,
    *,
    reply_to_msg: Any = None,
    as_doc: bool = False,
    has_spoiler: bool = False,
) -> Any:
    """Upload contact sheet as Telegram photo or document using ReplyParameters & media gate."""
    try:
        from wzgram.types import ReplyParameters
    except ImportError:
        try:
            from pyrogram.types import ReplyParameters
        except ImportError:
            ReplyParameters = None

    photo_mode = get_hd_photo_mode()
    send_as_doc = as_doc or (photo_mode == "document") or (await file_io(os.path.getsize, sheet_path) > _TG_PHOTO_MAX_BYTES)
    Image = _lazy_pil("Image") if not send_as_doc else None
    if not send_as_doc and Image is not None:
        try:
            def _exceeds_tg_photo_dims(path: str) -> bool:
                with Image.open(path) as probe_im:
                    w, h = probe_im.size
                if w <= 0 or h <= 0:
                    return False
                return (w + h) > _TG_PHOTO_MAX_DIM_SUM or (max(w, h) / float(min(w, h))) > _TG_PHOTO_MAX_ASPECT

            # A cancellation may trigger the caller's workspace cleanup.
            # Keep the source owned until the header reader has stopped.
            if await await_worker_completion(sync_to_async(_exceeds_tg_photo_dims, sheet_path)):
                send_as_doc = True
        except Exception:
            pass
    upload_path = sheet_path
    temp_prepared = None
    async def prepare_owned_photo():
        nonlocal temp_prepared
        norm = await sync_to_async(prepare_hd_photo, sheet_path, mode=photo_mode)
        # Record the actual output before yielding to async validation. The
        # shielded owner can then remove it even if cancellation was requested
        # while the normalizer was still writing.
        if norm and os.path.abspath(norm) != os.path.abspath(sheet_path):
            temp_prepared = norm
        return norm

    try:
        if not send_as_doc:
            try:
                norm = await await_worker_completion(prepare_owned_photo())
                if norm and await file_io(os.path.isfile, norm):
                    upload_path = norm
            except Exception:
                upload_path = sheet_path
        reply_params = None
        use_reply_id = None
        mid = getattr(reply_to_msg, "id", None)
        if isinstance(mid, int) and not isinstance(mid, bool) and mid < 2_147_483_647:
            if ReplyParameters is not None:
                reply_params = ReplyParameters(message_id=mid)
            else:
                use_reply_id = mid

        thread_id = getattr(reply_to_msg, "message_thread_id", None) if reply_to_msg is not None else None
        common_kw: dict[str, Any] = {
            "caption": caption_html,
            "parse_mode": normalize_parse_mode("html", is_pyrogram=True),
        }
        if reply_params is not None:
            common_kw["reply_parameters"] = reply_params
        elif use_reply_id is not None:
            common_kw["reply_to_message_id"] = use_reply_id
        if isinstance(thread_id, int) and not isinstance(thread_id, bool):
            common_kw["message_thread_id"] = thread_id

        curr_attempt = 1
        max_retries = 3
        while curr_attempt <= max_retries:
            try:
                async with tg_gate.media_upload_slot():
                    if send_as_doc:
                        # Never pass has_spoiler to send_document (Telegram rejects it on documents)
                        return await pyro.send_document(chat_id=chat_id, document=upload_path, **common_kw)
                    photo_kw = dict(common_kw)
                    if has_spoiler:
                        photo_kw["has_spoiler"] = True
                    return await pyro.send_photo(chat_id=chat_id, photo=upload_path, **photo_kw)
            except pyro_errors.FloodWait as exc:
                wait_val = float(getattr(exc, "value", 5) or 5)
                await tg_gate.record_flood_wait(wait_val, method="send_document" if send_as_doc else "send_photo")
                if wait_val > 60.0 or curr_attempt >= max_retries:
                    raise
                await asyncio.sleep(wait_val + 1)
                curr_attempt += 1
            except pyro_errors.BadRequest as exc:
                LOGS.error(f"[sheet_utils] Upload rejected: {exc}")
                raise
    finally:
        if temp_prepared:
            try:
                await file_io(os.remove, temp_prepared)
            except OSError:
                pass
