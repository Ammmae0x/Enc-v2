from bot.utils.file_io import file_io
import asyncio
import os
import tempfile
import uuid
from pathlib import Path

from bot import LOGS
from bot.config import _bot
from bot.utils.frame_selection import (
    extract_video_chapters,
    get_excluded_chapter_ranges,
    plan_chapter_safe_timestamps,
    select_frame,
    timestamp_in_excluded_chapters,
)
from bot.utils.os_utils import (
    get_hd_photo_mode,
    get_stream_duration,
    get_video_metadata,
    sanitize_filename,
)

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


def calculate_screenshot_timestamps(duration: float, count: int = 10) -> list[float]:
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
    if duration >= 3600 or hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


import threading as _threading

_BADGE_SEM = _threading.BoundedSemaphore(2)


def overlay_timestamp_badge(image_path: str, timestamp_str: str, title: str | None = None) -> bool:
    """
    Render a subtle, readable timestamp badge on the bottom-right corner of the image.

    Guarantees:
    - Bounded RAM: uses JPEG draft decoding, limits concurrency to 2, and composites only the pill crop in RGBA.
    - Atomic file replacement: failure during Pillow processing leaves the
      original extracted JPEG untouched and valid.
    - Preserves orientation via ImageOps.exif_transpose.
    """
    Image = _lazy_pil("Image")
    ImageDraw = _lazy_pil("ImageDraw")
    ImageFont = _lazy_pil("ImageFont")
    ImageOps = _lazy_pil("ImageOps")
    if not Image or not os.path.exists(image_path):
        return False

    tmp_overlay_path = f"{image_path}.badge.jpg"
    try:
        with _BADGE_SEM:
            with Image.open(image_path) as raw_img:
                photo_mode = get_hd_photo_mode()
                max_edge = 1280 if photo_mode == "off" else 2560
                try:
                    if hasattr(raw_img, "draft"):
                        raw_img.draft("RGB", (max_edge, max_edge))
                except Exception:
                    pass
                # Orient only when metadata requires it. This opened image
                # belongs to the badge operation and may be edited in memory.
                needs_transpose = ImageOps and raw_img.getexif().get(274, 1) in (2, 3, 4, 5, 6, 7, 8)
                work_img = ImageOps.exif_transpose(raw_img) if needs_transpose else raw_img
                if work_img is not raw_img:
                    raw_img.close()
                pill_base = None
                overlay = None
                composited = None
                final_img = None
                try:
                    # Cap badge compositing input edge to keep RAM bounded on Railway
                    if max(work_img.width, work_img.height) > max_edge:
                        scale = max_edge / float(max(work_img.width, work_img.height))
                        new_w = max(2, int(round(work_img.width * scale)))
                        new_h = max(2, int(round(work_img.height * scale)))
                        resampling = getattr(Image, "Resampling", Image).LANCZOS
                        resized = work_img.resize((new_w, new_h), resampling)
                        work_img.close()
                        work_img = resized
                    final_img = work_img.convert("RGB") if work_img.mode != "RGB" else work_img
                    if final_img is not work_img:
                        work_img.close()
                    w, h = final_img.size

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
                    dummy_draw = ImageDraw.Draw(final_img)
                    try:
                        bbox = dummy_draw.textbbox((0, 0), badge_text, font=font)
                        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                    except Exception:
                        tw, th = int(font_size * len(badge_text) * 0.6), font_size

                    pad_x = int(font_size * 0.45)
                    pad_y = int(font_size * 0.25)
                    margin = int(min(w, h) * 0.03)
                    x1 = max(0, int(w - tw - (pad_x * 2) - margin))
                    y1 = max(0, int(h - th - (pad_y * 2) - margin))
                    x2 = min(w, int(x1 + tw + (pad_x * 2)))
                    y2 = min(h, int(y1 + th + (pad_y * 2)))

                    if x2 > x1 and y2 > y1:
                        pw, ph = x2 - x1, y2 - y1
                        pill_base = final_img.crop((x1, y1, x2, y2)).convert("RGBA")
                        overlay = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
                        draw = ImageDraw.Draw(overlay)
                        draw.rounded_rectangle([0, 0, pw, ph], radius=int(font_size * 0.3), fill=(0, 0, 0, 185))
                        draw.text((pad_x, pad_y), badge_text, font=font, fill=(255, 255, 255, 245))
                        composited = Image.alpha_composite(pill_base, overlay)
                        with composited.convert("RGB") as pill_rgb:
                            final_img.paste(pill_rgb, (x1, y1))

                    if photo_mode == "off":
                        final_img.save(tmp_overlay_path, "JPEG", quality=85, optimize=True)
                    else:
                        final_img.save(
                            tmp_overlay_path, "JPEG", quality=95, subsampling=0, optimize=True
                        )
                finally:
                    distinct_final = final_img if final_img is not work_img else None
                    for _im in (composited, distinct_final, overlay, pill_base):
                        if _im is not None:
                            try:
                                _im.close()
                            except Exception:
                                pass
                    if work_img is not raw_img:
                        try:
                            work_img.close()
                        except Exception:
                            pass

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


def _remove_file_quiet(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _helper_screenshot_threads_and_conc() -> tuple[int, int]:
    """Return (ffmpeg_threads, max_concurrent_frames) scaled to cgroup vCPUs and active encode load."""
    import math

    active = 0
    try:
        from bot.workers.encoders.encode import _ACTIVE_ENCODERS

        active = len(_ACTIVE_ENCODERS)
    except Exception:
        active = 0
    try:
        from bot.utils.telemetry import read_container_memory

        mem = read_container_memory(require_explicit_limit=True)
        lim = mem.get("effective_limit_bytes") or mem.get("limit_bytes")
        if isinstance(lim, (int, float)) and 0 < lim <= (1024**3):
            return 1, 1
    except Exception:
        pass
    if active > 0:
        return 1, 2
    try:
        from bot.utils.telemetry import read_container_vcpus

        vcpus = max(1, int(math.floor(float(read_container_vcpus() or 2.0))))
    except Exception:
        vcpus = 2
    return min(2, vcpus), min(4, max(2, vcpus))


def _wrap_screenshot_ffmpeg_priority(argv: list[str]) -> list[str]:
    """Prefix helper FFmpeg command with nice/ionice on POSIX."""
    try:
        from bot.workers.encoders.encode import (
            apply_ffmpeg_ionice_args,
            apply_ffmpeg_nice_args,
        )

        return apply_ffmpeg_ionice_args(apply_ffmpeg_nice_args(list(argv)))
    except Exception:
        return list(argv)


def _is_http_url(path: str) -> bool:
    low = str(path or "").strip().lower()
    return low.startswith("http://") or low.startswith("https://")


def _screenshot_frame_timeout(*, low_memory: bool = False) -> float:
    """Return a strictly bounded per-frame FFmpeg timeout (adaptive under active encode load)."""
    active = 0
    try:
        from bot.workers.encoders.encode import _ACTIVE_ENCODERS

        active = len(_ACTIVE_ENCODERS)
    except Exception:
        active = 0
    if active > 0:
        return 30.0
    return 25.0


async def _extract_frame(
    video_path: str,
    ts: float,
    out_jpg: str,
    *,
    low_memory: bool = False,
    timeout: float | None = None,
    stats: dict[str, int] | None = None,
) -> bool:
    """
    Execute a single fast FFmpeg frame extraction at timestamp `ts`.
    Uses subprocess_exec with explicit args to prevent shell injection,
    enforces a strictly bounded adaptive timeout with a single keyframe
    fallback seek on TimeoutError, and rejects blank/empty frames.
    """
    # A failed or empty seek must not mistake an earlier destination for a
    # fresh frame, or remove it. Publish only a newly written JPEG.
    candidate = os.path.join(
        os.path.dirname(os.path.abspath(out_jpg)),
        f".shot_{uuid.uuid4().hex}.jpg",
    )
    eff_threads = "1" if low_memory else str(max(1, int(_helper_screenshot_threads_and_conc()[0])))
    eff_timeout = float(timeout) if timeout is not None else _screenshot_frame_timeout(low_memory=low_memory)

    def _build_args(*, fast_seek: bool = False) -> list[str]:
        # Budget each process's input decoder and scaling graph as well as
        # the JPEG encoder: several frame extractions can run concurrently.
        raw_args = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            eff_threads,
            "-filter_threads",
            eff_threads,
        ]
        if _is_http_url(video_path):
            raw_args.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
        if fast_seek:
            raw_args.append("-noaccurate_seek")
        raw_args.extend([
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(video_path),
            "-map",
            "0:V:0",
            "-vframes",
            "1",
            # JPEG viewers use physical pixels rather than the video's SAR.
            # Fit within the coded dimensions so anamorphic stills are corrected
            # without upscaling or changing ordinary square-pixel screenshots.
            "-vf",
            "scale=w='if(gt(sar,0)*lt(sar,1),max(2,round(iw*sar)),iw)':"
            "h='if(gt(sar,1),max(2,round(ih/sar)),ih)':out_range=pc,setsar=1",
            # Standard MJPEG requires full-range samples. Convert the actual
            # pixels as part of scaling, then mark the encoder output full
            # range; never relax the JPEG encoder's compliance checks.
            "-color_range",
            "pc",
            "-q:v",
            "2",
            "-threads",
            eff_threads,
            candidate,
            "-y",
        ])
        return _wrap_screenshot_ffmpeg_priority(raw_args)

    from bot.utils.sample_utils import run_subprocess_exec

    async def _run_attempt(args: list[str], attempt_timeout: float) -> bool:
        # Only the JPEG on disk is useful. Bound diagnostic output and keep
        # draining pipes through cancellation/timeout before deleting it.
        rc, _, stderr_text = await run_subprocess_exec(
            args, timeout=attempt_timeout, max_stdout=0, max_stderr=65_536,
        )
        if rc != 0 or not await file_io(os.path.exists, candidate) or await file_io(os.path.getsize, candidate) == 0:
            if rc != 0 and stderr_text:
                LOGS.warning(f"[screenshot_utils] FFmpeg error at {ts:.3f}s: {stderr_text.strip()}")
            if stats is not None:
                stats["errors"] = stats.get("errors", 0) + 1
            return False

        await file_io(os.replace, candidate, out_jpg)
        return True

    try:
        try:
            return await _run_attempt(_build_args(fast_seek=False), eff_timeout)
        except TimeoutError:
            await file_io(_remove_file_quiet, candidate)
            fallback_timeout = min(eff_timeout, 15.0)
            LOGS.warning(
                "[screenshot_utils] FFmpeg timed out at %.3fs (timeout=%.1fs); attempting fast keyframe fallback seek",
                ts,
                eff_timeout,
            )
            try:
                return await _run_attempt(_build_args(fast_seek=True), fallback_timeout)
            except TimeoutError:
                if stats is not None:
                    stats["timeouts"] = stats.get("timeouts", 0) + 1
                LOGS.error(
                    "[screenshot_utils] FFmpeg fallback seek timed out at %.3fs (timeout=%.1fs)",
                    ts,
                    fallback_timeout,
                )
                return False
    except Exception as exc:
        if stats is not None:
            stats["errors"] = stats.get("errors", 0) + 1
        LOGS.error(f"[screenshot_utils] FFmpeg process error at {ts}s: {exc}")
        return False
    finally:
        await file_io(_remove_file_quiet, candidate)


_DEFAULT_EXTRACT_FRAME = _extract_frame

_OWNED_ALBUMS: dict[str, set[str]] = {}
_OWNED_FILE_TO_DIR: dict[str, str] = {}
_MAX_OWNED_ALBUMS = 500


def _canon_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def _is_protected_directory(path: str | Path) -> bool:
    """Return True if `path` is a symlink or a protected/shared root directory that must never be rmtree'd."""
    if path is None or not str(path).strip():
        return True
    raw_str = os.fspath(path)
    if os.path.islink(raw_str):
        return True

    canon = _canon_path(raw_str)
    canon_p = Path(canon)
    if canon_p == canon_p.parent:
        return True

    protected: set[str] = set()
    temp_dir = tempfile.gettempdir()
    if temp_dir:
        protected.add(_canon_path(temp_dir))
    for fixed_tmp in ("/tmp", "/var/tmp"):
        protected.add(_canon_path(fixed_tmp))

    cwd = os.getcwd()
    cwd_canon = _canon_path(cwd)
    protected.add(cwd_canon)
    for anc in Path(cwd_canon).parents:
        protected.add(os.path.normcase(str(anc)))

    if temp_dir:
        for anc in Path(_canon_path(temp_dir)).parents:
            protected.add(os.path.normcase(str(anc)))

    for sub in (
        "downloads",
        "downloads2",
        "encode",
        "mux",
        "minfo",
        "dump",
        "temp",
        "filters",
        "fonts",
        "qbit",
        "bot",
        "tests",
        ".git",
    ):
        protected.add(_canon_path(os.path.join(cwd, sub)))

    if canon in protected:
        return True

    # Reject if target contains cwd or temp_dir as a descendant
    try:
        if Path(cwd_canon).is_relative_to(canon_p):
            return True
    except (ValueError, OSError):
        pass
    if temp_dir:
        try:
            if Path(_canon_path(temp_dir)).is_relative_to(canon_p):
                return True
        except (ValueError, OSError):
            pass

    return False


def _forget_owned_album(canon_dir: str) -> None:
    """Retire both indexes even if another cleanup already removed the files."""
    for path in _OWNED_ALBUMS.pop(canon_dir, ()):
        if _OWNED_FILE_TO_DIR.get(path) == canon_dir:
            _OWNED_FILE_TO_DIR.pop(path, None)


def _register_owned_album(folder: str) -> str | None:
    """Register a dedicated screenshot directory created by this process for safe scoped cleanup."""
    if _is_protected_directory(folder):
        return None
    canon_dir = _canon_path(folder)
    if len(_OWNED_ALBUMS) >= _MAX_OWNED_ALBUMS:
        oldest = next(iter(_OWNED_ALBUMS))
        _forget_owned_album(oldest)
    _OWNED_ALBUMS.setdefault(canon_dir, set())
    return canon_dir


def _register_owned_file(canon_dir: str | None, file_path: str) -> None:
    if not canon_dir or not file_path:
        return
    canon_file = _canon_path(file_path)
    if canon_dir in _OWNED_ALBUMS:
        _OWNED_ALBUMS[canon_dir].add(canon_file)
        _OWNED_FILE_TO_DIR[canon_file] = canon_dir


async def generate_screenshots(
    video_path: str,
    title: str | None = None,
    count: int = 10,
    work_dir: str | None = None,
    *,
    overlay_timestamps: bool = True,
    duration: float | None = None,
    start_time: float = 0.0,
    low_memory: bool = False,
) -> list[tuple[float, str]]:
    """
    Extract screenshots from the final video file with guaranteed bounded fallback
    for failed positions.

    Behavior:
    1. Calculates target timestamps across video duration.
    2. Extracts frames (strictly sequential with 1 FFmpeg thread when `low_memory=True`).
    3. If any extraction fails, attempts bounded alternative timestamps near the failed
       position while preserving valid bounds, avoiding duplicates, and checking spacing.
    4. Overlays atomic visual timestamp badges.
    5. Returns chronologically sorted [(timestamp, filepath)].
    """
    is_remote = _is_http_url(video_path)
    if not is_remote and not await file_io(os.path.exists, video_path):
        LOGS.warning(
            "[screenshot_utils] Missing video file: extracted=0/%d timeouts=0 blank_rejects=0 errors=1",
            count,
        )
        return []

    start_time = max(0.0, float(start_time or 0.0))
    dur = float(duration) if (duration is not None and float(duration) > 0) else 0.0
    if not dur or dur <= 0:
        dur, _, _ = await get_video_metadata(video_path, precise_duration=True, video_track_only=True)
        if not dur or dur <= 0:
            dur = await get_stream_duration(video_path)
        elif not is_remote and not start_time:
            # The normal metadata lookup above has already primed the local profile cache.
            from bot.utils.media_profile import probe_media_profile, visual_track_seek_window

            profile = await probe_media_profile(video_path)
            start_time, picture_length = visual_track_seek_window(profile)
            if start_time or picture_length:
                dur = min(dur, picture_length)

    if not dur or dur <= 0:
        LOGS.warning(
            "[screenshot_utils] Duration probe failed: extracted=0/%d timeouts=0 blank_rejects=0 errors=1",
            count,
        )
        return []

    target_timestamps = calculate_screenshot_timestamps(dur, count=count)
    if not target_timestamps:
        LOGS.warning(
            "[screenshot_utils] No target timestamps: extracted=0/%d timeouts=0 blank_rejects=0 errors=0",
            count,
        )
        return []

    excluded: list[tuple[float, float]] = []
    if dur > 0 and bool(getattr(_bot, "chapter_skip_frames", True)):
        try:
            chapters = await extract_video_chapters(str(video_path))
            excluded = get_excluded_chapter_ranges(chapters, dur, start_time=start_time)
            if excluded:
                target_timestamps, excluded = plan_chapter_safe_timestamps(
                    target_timestamps, dur, excluded
                )
        except Exception:
            excluded = []

    extract_stats: dict[str, int] = {"timeouts": 0, "blank_rejects": 0, "errors": 0}

    def _make_slot_extractor():
        slot_hits = [0]

        async def _slot_extract(ts: float, output: str) -> bool:
            if timestamp_in_excluded_chapters(ts, excluded):
                return False
            if _extract_frame is _DEFAULT_EXTRACT_FRAME:
                ok_frame = await _extract_frame(
                    video_path,
                    ts + start_time,
                    output,
                    low_memory=low_memory,
                    stats=extract_stats,
                )
            else:
                ok_frame = await _extract_frame(video_path, ts + start_time, output)
            if ok_frame:
                slot_hits[0] += 1
            return ok_frame

        return _slot_extract, slot_hits

    if work_dir:
        folder = work_dir
    else:
        safe_stem = os.path.splitext(sanitize_filename(os.path.basename(video_path), default="video"))[0][:40]
        folder = os.path.join("downloads", f"ss_{safe_stem}_{int(dur)}_{uuid.uuid4().hex[:8]}")

    existed_before = await file_io(os.path.exists, folder)
    has_prior_contents = False
    if existed_before and await file_io(os.path.isdir, folder) and not await file_io(os.path.islink, folder):
        try:
            has_prior_contents = bool(await file_io(os.listdir, folder))
        except OSError:
            has_prior_contents = True

    await file_io(os.makedirs, folder, exist_ok=True)
    canon_owned_dir: str | None = None
    if (not existed_before or not has_prior_contents) and not _is_protected_directory(
        folder
    ):
        canon_owned_dir = _register_owned_album(folder)

    # The supplied work directory can already contain a prior gallery.
    # Give this run its own names rather than overwriting/deleting those files.
    name_suffix = f"_{uuid.uuid4().hex[:12]}" if has_prior_contents or work_dir else ""
    results: list[tuple[float, str]] = []
    planned_paths: list[str] = []
    tried_timestamps: set[float] = set(target_timestamps)
    margin = 0.05 if dur < 1.0 else 0.15
    replacement_offsets = [0.5, -0.5, 1.0, -1.0, 1.5, -1.5, 0.25, -0.25, 2.0, -2.0]
    file_counter = len(target_timestamps)
    completed = False
    max_conc = 1 if low_memory else _helper_screenshot_threads_and_conc()[1]
    # In a serial RAM budget, a badge must finish before the next decoder starts.
    frame_sem = asyncio.Semaphore(max_conc)

    try:
        async def _finalize_primary(ok, ts_val, out_jpg, slot_hits):
            if slot_hits[0] > 0:
                if not ok:
                    extract_stats["blank_rejects"] += slot_hits[0]
                elif slot_hits[0] > 1:
                    extract_stats["blank_rejects"] += slot_hits[0] - 1
            if ok:
                _register_owned_file(canon_owned_dir, out_jpg)
                if overlay_timestamps:
                    ts_str = format_timestamp(ts_val + start_time, dur + start_time)
                    await file_io(
                        overlay_timestamp_badge, out_jpg, ts_str, title=title
                    )
                return (ts_val, out_jpg)
            return (ts_val, None)

        # Phase 1: bounded parallel primary frame extraction (strictly sequential when low_memory=True)
        async def _extract_primary(
            slot_idx: int, ts_val: float
        ) -> tuple[float, str | None]:
            out_jpg = os.path.join(folder, f"screenshot_{slot_idx:03d}{name_suffix}.jpg")
            # Own the destination before a cancellation can interrupt its atomic publication.
            planned_paths.append(out_jpg)
            slot_extract, slot_hits = _make_slot_extractor()
            async with frame_sem:
                ok, ts_val = await select_frame(
                    slot_extract,
                    ts_val,
                    dur,
                    out_jpg,
                )
                if max_conc == 1:
                    return await _finalize_primary(ok, ts_val, out_jpg, slot_hits)
            # Higher-RAM parallel mode retains the existing overlap and
            # bounded badge worker pool for throughput.
            return await _finalize_primary(ok, ts_val, out_jpg, slot_hits)

        primary_tasks = [
            asyncio.create_task(_extract_primary(idx, ts))
            for idx, ts in enumerate(target_timestamps, start=1)
        ]
        primary_group = asyncio.gather(*primary_tasks)
        try:
            # Shield the group so a caller cancellation cannot interrupt
            # worker cleanup a second time. On any failure, stop and join
            # all siblings before removing their local destinations.
            primary_outcomes = await asyncio.shield(primary_group)
        except BaseException:
            for task in primary_tasks:
                if not task.done():
                    task.cancel()
            completion = asyncio.gather(primary_group, *primary_tasks, return_exceptions=True)
            while not completion.done():
                try:
                    await asyncio.shield(completion)
                except asyncio.CancelledError:
                    continue
            raise

        failed_timestamps: list[float] = []
        used_timestamps: set[float] = set()
        # A black-frame search can land on another slot's frame. Prefer the
        # slot that originally asked for that time, then retry duplicate slots.
        candidates = sorted(zip(target_timestamps, primary_outcomes), key=lambda item: item[0] != item[1][0])
        for requested_ts, (ts_val, out_path) in candidates:
            key = round(ts_val, 3)
            if out_path and key not in used_timestamps:
                used_timestamps.add(key)
                results.append((ts_val, out_path))
            else:
                if out_path:
                    await file_io(_remove_file_quiet, out_path)
                failed_timestamps.append(requested_ts)

        # Phase 2: bounded replacement fallback for any failed/blank frames
        for ts in failed_timestamps:
            LOGS.warning(
                f"[screenshot_utils] Primary extraction failed at {ts:.3f}s. Attempting replacements..."
            )
            replacement_found = False

            for delta in replacement_offsets:
                alt_ts = round(ts + delta, 3)
                if not (margin <= alt_ts <= dur - margin):
                    continue
                if alt_ts in tried_timestamps or timestamp_in_excluded_chapters(alt_ts, excluded):
                    continue
                # Ensure safe distance from already captured timestamps
                if any(abs(alt_ts - existing_ts) < 0.15 for existing_ts, _ in results):
                    continue

                tried_timestamps.add(alt_ts)
                file_counter += 1
                alt_jpg = os.path.join(folder, f"screenshot_{file_counter:03d}{name_suffix}.jpg")
                planned_paths.append(alt_jpg)

                slot_extract, slot_hits = _make_slot_extractor()
                async with frame_sem:
                    alt_success, alt_ts = await select_frame(
                        slot_extract,
                        alt_ts,
                        dur,
                        alt_jpg,
                    )
                if slot_hits[0] > 0:
                    if not alt_success:
                        extract_stats["blank_rejects"] += slot_hits[0]
                    elif slot_hits[0] > 1:
                        extract_stats["blank_rejects"] += slot_hits[0] - 1
                if alt_success:
                    # The frame picker can seek again after our pre-check.
                    if any(abs(alt_ts - existing_ts) < 0.15 for existing_ts, _ in results):
                        await file_io(_remove_file_quiet, alt_jpg)
                        continue
                    _register_owned_file(canon_owned_dir, alt_jpg)
                    LOGS.info(
                        f"[screenshot_utils] Replacement succeeded at {alt_ts:.3f}s (offset {delta:+.2f}s)"
                    )
                    if overlay_timestamps:
                        alt_ts_str = format_timestamp(alt_ts + start_time, dur + start_time)
                        await file_io(
                            overlay_timestamp_badge, alt_jpg, alt_ts_str, title=title
                        )
                    results.append((alt_ts, alt_jpg))
                    replacement_found = True
                    break

            if not replacement_found:
                LOGS.warning(f"[screenshot_utils] All replacement attempts exhausted for position {ts:.3f}s")

        # If could not reach target count after bounded attempts, log structured summary counts
        if len(results) < len(target_timestamps):
            LOGS.warning(
                "[screenshot_utils] Incomplete extraction: extracted=%d/%d timeouts=%d blank_rejects=%d errors=%d",
                len(results),
                len(target_timestamps),
                extract_stats["timeouts"],
                extract_stats["blank_rejects"],
                extract_stats["errors"],
            )

        if not results and canon_owned_dir:
            cleanup_screenshots([], owned_dir=folder)

        # Strictly guarantee chronological ordering
        results.sort(key=lambda x: x[0])
        completed = True
        return [(round(ts + start_time, 3), path) for ts, path in results] if start_time else results
    finally:
        if not completed:
            # Some workers may have published a file before their result
            # was added to the successful list. Only this run's unique local
            # destinations are eligible for failure cleanup.
            cleanup_screenshots(planned_paths, owned_dir=folder if canon_owned_dir else None)


def cleanup_screenshots(
    items: list[tuple[float, str]] | list[str],
    folder: str | None = None,
    *,
    owned_dir: str | None = None,
) -> None:
    """
    Reliably delete temporary screenshot files and, strictly when explicitly owned and verified
    non-protected, remove the dedicated screenshot directory without harming unrelated files.
    """
    paths: list[str] = []
    for item in items or []:
        if isinstance(item, tuple) and len(item) >= 2:
            paths.append(item[1])
        elif isinstance(item, str):
            paths.append(item)

    owned_dir_candidates: set[str] = set()
    for p in paths:
        if not p:
            continue
        canon_p = _canon_path(p)
        mapped_dir = _OWNED_FILE_TO_DIR.pop(canon_p, None)
        if mapped_dir:
            owned_dir_candidates.add(mapped_dir)
        try:
            if os.path.islink(p) or os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass

    for explicit_dir in (owned_dir, folder):
        if explicit_dir and not _is_protected_directory(explicit_dir):
            canon_explicit = _canon_path(explicit_dir)
            if canon_explicit in _OWNED_ALBUMS:
                owned_dir_candidates.add(canon_explicit)

    for canon_dir in owned_dir_candidates:
        if canon_dir not in _OWNED_ALBUMS:
            continue
        owned_files = _OWNED_ALBUMS.get(canon_dir, set())
        if _is_protected_directory(canon_dir):
            _forget_owned_album(canon_dir)
            continue
        if not os.path.exists(canon_dir) or not os.path.isdir(canon_dir) or os.path.islink(canon_dir):
            _forget_owned_album(canon_dir)
            continue
        try:
            entries = os.listdir(canon_dir)
        except OSError:
            continue

        # Delete any remaining owned files registered in this album directory first
        has_foreign = False
        for entry in entries:
            full_entry = os.path.join(canon_dir, entry)
            canon_entry = _canon_path(full_entry)
            if canon_entry in owned_files and (os.path.isfile(full_entry) or os.path.islink(full_entry)):
                try:
                    os.remove(full_entry)
                except OSError:
                    has_foreign = True
                _OWNED_FILE_TO_DIR.pop(canon_entry, None)
            else:
                has_foreign = True

        _forget_owned_album(canon_dir)

        if not has_foreign:
            try:
                if not os.listdir(canon_dir):
                    os.rmdir(canon_dir)
            except OSError:
                pass
