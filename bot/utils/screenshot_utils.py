import asyncio
import os
import shutil
from typing import List, Optional, Set, Tuple

from bot import LOGS
from bot.utils.os_utils import get_stream_duration, get_video_metadata, is_image_blank_or_black

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError:
    Image = None
    ImageDraw = None
    ImageFont = None
    ImageOps = None


def calculate_screenshot_timestamps(duration: float, count: int = 10) -> List[float]:
    """
    Calculate evenly distributed timestamps across video duration with safe
    margins from first and last frames.

    For normal videos (>= 5.0s):
    - Returns exactly `count` timestamps.
    - Strictly monotonic ascending order (t_1 < t_2 < ... < t_n).
    - Safely clamped within video duration bounds.

    For very short videos (< 5.0s):
    - Does not manufacture artificial duplicate frames.
    - Gracefully calculates the maximum visually distinct frame count
      (at least ~0.5s apart), down to 1 frame for micro-clips.
    - Returns [] for 0 or negative duration.
    """
    if duration <= 0 or count <= 0:
        return []

    # Adaptive distinct frame count for short videos
    if duration < 5.0:
        effective_count = min(count, max(1, int(duration / 0.5)))
        if effective_count < count:
            LOGS.info(
                f"[screenshot_utils] Short video ({duration:.2f}s); "
                f"targeting {effective_count} distinct screenshots to prevent duplicates."
            )
    else:
        effective_count = count

    step = duration / (effective_count + 1)
    timestamps = []
    margin = 0.05 if duration < 1.0 else 0.15

    for i in range(1, effective_count + 1):
        ts = round(step * i, 3)
        if duration > margin * 2:
            ts = max(margin, min(duration - margin, ts))
        timestamps.append(ts)

    # Ensure strictly monotonic ascending
    for idx in range(1, len(timestamps)):
        if timestamps[idx] <= timestamps[idx - 1]:
            timestamps[idx] = min(duration - 0.01, timestamps[idx - 1] + 0.05)

    return [t for t in timestamps if 0 <= t <= duration]


def format_timestamp(seconds: float, duration: float) -> str:
    """
    Format seconds into HH:MM:SS or MM:SS based on total duration.
    """
    total_sec = max(0, int(round(seconds)))
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    secs = total_sec % 60
    if duration >= 3600:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def overlay_timestamp_badge(image_path: str, timestamp_str: str, title: Optional[str] = None) -> bool:
    """
    Render a subtle, readable timestamp badge on the bottom-right corner of the image.

    Guarantees:
    - Atomic file replacement: failure during Pillow processing leaves the
      original extracted JPEG untouched and valid.
    - Preserves orientation via ImageOps.exif_transpose.
    """
    if not Image or not os.path.exists(image_path):
        return False

    tmp_overlay_path = f"{image_path}.badge.jpg"
    try:
        with Image.open(image_path) as img:
            if ImageOps:
                img = ImageOps.exif_transpose(img)
            img = img.convert("RGBA")
            w, h = img.size

            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)

            # Font size proportional to image resolution
            font_size = max(16, min(40, int(h * 0.04)))
            font = None

            font_candidates = [
                "fonts/Imprima_Love.ttf",
                "fonts/evolve.otf",
                "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            ]
            for fc in font_candidates:
                if os.path.exists(fc):
                    try:
                        font = ImageFont.truetype(fc, font_size)
                        break
                    except Exception:
                        pass

            if not font:
                font = ImageFont.load_default()

            badge_text = timestamp_str

            try:
                bbox = draw.textbbox((0, 0), badge_text, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            except Exception:
                tw, th = font_size * len(badge_text) * 0.6, font_size

            pad_x = int(font_size * 0.45)
            pad_y = int(font_size * 0.25)
            margin = int(min(w, h) * 0.03)

            x1 = w - tw - (pad_x * 2) - margin
            y1 = h - th - (pad_y * 2) - margin
            x2 = x1 + tw + (pad_x * 2)
            y2 = y1 + th + (pad_y * 2)

            # Rounded rectangle background pill (semi-transparent dark)
            draw.rounded_rectangle([x1, y1, x2, y2], radius=int(font_size * 0.3), fill=(0, 0, 0, 185))

            # Crisp white text
            draw.text((x1 + pad_x, y1 + pad_y), badge_text, font=font, fill=(255, 255, 255, 245))

            final_img = Image.alpha_composite(img, overlay).convert("RGB")
            final_img.save(tmp_overlay_path, "JPEG", quality=90, optimize=True)

        # Atomic replacement ensures original JPEG is never corrupted
        if os.path.exists(tmp_overlay_path) and os.path.getsize(tmp_overlay_path) > 0:
            os.replace(tmp_overlay_path, image_path)
            return True
        return False

    except Exception as e:
        LOGS.warning(f"[screenshot_utils] Failed to overlay badge on {image_path}: {e}")
        if os.path.exists(tmp_overlay_path):
            try:
                os.remove(tmp_overlay_path)
            except OSError:
                pass
        # Original screenshot remains completely usable
        return False


async def _extract_frame(video_path: str, ts: float, out_jpg: str) -> bool:
    """
    Execute a single fast FFmpeg frame extraction at timestamp `ts`.
    Uses subprocess_exec with explicit args to prevent shell injection,
    enforces a 15-second timeout, and rejects blank/black frames.
    """
    args = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{ts:.3f}",
        "-i",
        str(video_path),
        "-vframes",
        "1",
        "-q:v",
        "2",
        str(out_jpg),
        "-y",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            LOGS.error(f"[screenshot_utils] FFmpeg process timed out at {ts:.3f}s")
            return False

        if proc.returncode != 0 or not os.path.exists(out_jpg) or os.path.getsize(out_jpg) == 0:
            if proc.returncode != 0 and stderr_bytes:
                LOGS.warning(
                    f"[screenshot_utils] FFmpeg error at {ts:.3f}s: "
                    f"{stderr_bytes.decode('utf-8', errors='replace').strip()}"
                )
            return False

        if is_image_blank_or_black(out_jpg):
            LOGS.info(f"[screenshot_utils] Frame at {ts:.3f}s is blank/black. Rejecting for replacement.")
            try:
                os.remove(out_jpg)
            except OSError:
                pass
            return False

        return True
    except Exception as exc:
        LOGS.error(f"[screenshot_utils] FFmpeg process error at {ts}s: {exc}")
        return False


async def generate_screenshots(
    video_path: str,
    title: Optional[str] = None,
    count: int = 10,
    work_dir: Optional[str] = None,
) -> List[Tuple[float, str]]:
    """
    Extract screenshots from the final video file with guaranteed bounded fallback
    for failed positions.

    Behavior:
    1. Calculates target timestamps across video duration.
    2. Sequentially extracts frames.
    3. If any extraction fails, attempts bounded alternative timestamps near the failed
       position while preserving valid bounds, avoiding duplicates, and checking spacing.
    4. Overlays atomic visual timestamp badges.
    5. Returns chronologically sorted [(timestamp, filepath)].
    """
    if not os.path.exists(video_path):
        LOGS.error(f"[screenshot_utils] Video file does not exist: {video_path}")
        return []

    dur, _, _ = await get_video_metadata(video_path)
    if not dur or dur <= 0:
        dur = await get_stream_duration(video_path)

    if not dur or dur <= 0:
        LOGS.warning(f"[screenshot_utils] Unable to determine video duration for {video_path}")
        return []

    target_timestamps = calculate_screenshot_timestamps(dur, count=count)
    if not target_timestamps:
        return []

    folder = work_dir or os.path.join(
        "downloads", f"ss_{os.path.splitext(os.path.basename(video_path))[0]}_{int(dur)}"
    )
    os.makedirs(folder, exist_ok=True)

    results: List[Tuple[float, str]] = []
    tried_timestamps: Set[float] = set(target_timestamps)
    margin = 0.05 if dur < 1.0 else 0.15
    replacement_offsets = [0.5, -0.5, 1.0, -1.0, 1.5, -1.5, 0.25, -0.25, 2.0, -2.0]
    file_counter = 0

    for ts in target_timestamps:
        file_counter += 1
        out_jpg = os.path.join(folder, f"screenshot_{file_counter:03d}.jpg")
        success = await _extract_frame(video_path, ts, out_jpg)

        if success:
            ts_str = format_timestamp(ts, dur)
            overlay_timestamp_badge(out_jpg, ts_str, title=title)
            results.append((ts, out_jpg))
            continue

        # Extraction failed at `ts`. Attempt bounded replacements.
        LOGS.warning(f"[screenshot_utils] Primary extraction failed at {ts:.3f}s. Attempting replacements...")
        replacement_found = False

        for delta in replacement_offsets:
            alt_ts = round(ts + delta, 3)
            if not (margin <= alt_ts <= dur - margin):
                continue
            if alt_ts in tried_timestamps:
                continue
            # Ensure safe distance from already captured timestamps
            if any(abs(alt_ts - existing_ts) < 0.15 for existing_ts, _ in results):
                continue

            tried_timestamps.add(alt_ts)
            file_counter += 1
            alt_jpg = os.path.join(folder, f"screenshot_{file_counter:03d}.jpg")

            alt_success = await _extract_frame(video_path, alt_ts, alt_jpg)
            if alt_success:
                LOGS.info(f"[screenshot_utils] Replacement succeeded at {alt_ts:.3f}s (offset {delta:+.2f}s)")
                alt_ts_str = format_timestamp(alt_ts, dur)
                overlay_timestamp_badge(alt_jpg, alt_ts_str, title=title)
                results.append((alt_ts, alt_jpg))
                replacement_found = True
                break

        if not replacement_found:
            LOGS.warning(f"[screenshot_utils] All replacement attempts exhausted for position {ts:.3f}s")

    # If could not reach target count after bounded attempts, log actual count
    if len(results) < len(target_timestamps):
        LOGS.warning(
            f"[screenshot_utils] Could only extract {len(results)} of {len(target_timestamps)} "
            f"requested screenshots for {video_path}"
        )

    # Strictly guarantee chronological ordering
    results.sort(key=lambda x: x[0])
    return results


def cleanup_screenshots(items: List[Tuple[float, str]] | List[str], folder: Optional[str] = None) -> None:
    """
    Reliably delete all temporary screenshot files and directory.
    """
    paths = []
    for item in items:
        if isinstance(item, tuple):
            paths.append(item[1])
        elif isinstance(item, str):
            paths.append(item)

    for p in paths:
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass

    if folder and os.path.exists(folder):
        try:
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
