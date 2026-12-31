"""Objective (SSIM/PSNR/VMAF) + Pillow 2x2 1:1 visual crop quality comparison (`P12`: `/compare`)."""

from __future__ import annotations

from bot.utils.file_io import await_worker_completion, file_io
import math
import os
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from bot import LOGS
from bot.utils.bot_utils import hbs, sync_to_async
from bot.utils.os_utils import sanitize_filename
from bot.utils.sample_utils import (
    _visual_sampling_interval,
    format_hms,
    get_media_tool_semaphore,
    is_http_url,
    probe_media_details,
    run_subprocess_exec,
)
from bot.utils.ui_utils import clamp_telegram_caption, html_escape, utf16_len

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = None
    ImageDraw = None
    ImageFont = None

DEFAULT_CLIP_SECONDS = 4.0
DEFAULT_SAMPLE_FRACTIONS = (0.20, 0.50, 0.80)

_SSIM_RE = re.compile(r"\bSSIM\b[^\n]*?\bAll:\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_PSNR_RE = re.compile(r"\bPSNR\b[^\n]*?\baverage:\s*(inf|[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_VMAF_RE = re.compile(r"\bVMAF\s+score\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_LIBVMAF_FILTER_RE = re.compile(r"\blibvmaf\b", re.IGNORECASE)

_LIBVMAF_AVAILABLE: bool | None = None
_COMPARE_PAIRS: OrderedDict[tuple[Any, Any], dict[str, Any]] = OrderedDict()
_COMPARE_PAIRS_CAP = 64
_PENDING_COMPARE_SRC: OrderedDict[tuple[Any, Any], dict[str, Any]] = OrderedDict()
_PENDING_COMPARE_CAP = 32
_PENDING_COMPARE_TTL = 900.0


def reset_compare_state() -> None:
    """Reset cached libvmaf detection and in-memory compare session registries (for tests)."""
    global _LIBVMAF_AVAILABLE
    _LIBVMAF_AVAILABLE = None
    _COMPARE_PAIRS.clear()
    _PENDING_COMPARE_SRC.clear()


def record_compare_pair(
    chat_id: Any,
    encoded_msg_id: Any,
    *,
    src_chat_id: Any,
    src_msg_id: Any,
    src_path: str | None = None,
    src_name: str | None = None,
    enc_name: str | None = None,
    src_uri: str | None = None,
) -> None:
    """Record `(chat_id, encoded_msg_id) -> source reference` for one-reply auto `/compare`."""
    if not chat_id or not encoded_msg_id:
        return
    key = (int(chat_id), int(encoded_msg_id))
    _COMPARE_PAIRS[key] = {
        "src_chat_id": src_chat_id,
        "src_msg_id": src_msg_id,
        "src_path": str(src_path) if src_path else None,
        "src_uri": str(src_uri) if src_uri else None,
        "src_name": str(src_name or ""),
        "enc_name": str(enc_name or ""),
        "ts": time.time(),
    }
    _COMPARE_PAIRS.move_to_end(key)
    while len(_COMPARE_PAIRS) > _COMPARE_PAIRS_CAP:
        _COMPARE_PAIRS.popitem(last=False)


def lookup_compare_source(chat_id: Any, encoded_msg_id: Any) -> dict[str, Any] | None:
    """Look up recorded source message or cached file for a bot-uploaded encoded message."""
    if not chat_id or not encoded_msg_id:
        return None
    try:
        key = (int(chat_id), int(encoded_msg_id))
    except (ValueError, TypeError):
        return None
    entry = _COMPARE_PAIRS.get(key)
    return dict(entry) if isinstance(entry, dict) else None


def set_pending_compare_source(
    user_id: Any,
    chat_id: Any,
    msg_id: Any,
    *,
    display_name: str | None = None,
    local_path: str | None = None,
) -> None:
    """Store a user's first selected Source media for 2-step `/compare` workflow."""
    now = time.time()
    for k in list(_PENDING_COMPARE_SRC.keys()):
        if (now - float(_PENDING_COMPARE_SRC[k].get("ts", 0.0))) > _PENDING_COMPARE_TTL:
            _PENDING_COMPARE_SRC.pop(k, None)
    key = (user_id, chat_id)
    _PENDING_COMPARE_SRC[key] = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "display_name": str(display_name or ""),
        "local_path": str(local_path) if local_path else None,
        "ts": now,
    }
    _PENDING_COMPARE_SRC.move_to_end(key)
    while len(_PENDING_COMPARE_SRC) > _PENDING_COMPARE_CAP:
        _PENDING_COMPARE_SRC.popitem(last=False)


def pop_pending_compare_source(
    user_id: Any,
    chat_id: Any,
    *,
    ttl_s: float = _PENDING_COMPARE_TTL,
) -> dict[str, Any] | None:
    """Pop unexpired pending Source media for `(user_id, chat_id)`, or None."""
    key = (user_id, chat_id)
    entry = _PENDING_COMPARE_SRC.pop(key, None)
    if not entry:
        return None
    if (time.time() - float(entry.get("ts", 0.0))) > ttl_s:
        return None
    return entry


async def check_libvmaf_available(timeout: float = 10.0, *, force_refresh: bool = False) -> bool:
    """Detect whether the installed FFmpeg binary exposes the `libvmaf` filter."""
    global _LIBVMAF_AVAILABLE
    if _LIBVMAF_AVAILABLE is not None and not force_refresh:
        return _LIBVMAF_AVAILABLE
    try:
        rc, stdout_txt, stderr_txt = await run_subprocess_exec(
            ["ffmpeg", "-hide_banner", "-filters"],
            timeout=timeout,
            max_stdout=524_288,
        )
        combined = f"{stdout_txt}\n{stderr_txt}"
        _LIBVMAF_AVAILABLE = bool(rc == 0 and _LIBVMAF_FILTER_RE.search(combined))
    except Exception as exc:
        LOGS.debug(f"[compare] libvmaf probe failed: {exc}")
        _LIBVMAF_AVAILABLE = False
    return _LIBVMAF_AVAILABLE


def parse_ssim_stderr(stderr_text: str) -> float | None:
    """Extract aggregate `SSIM ... All:<val>` score from FFmpeg stderr."""
    matches = _SSIM_RE.findall(str(stderr_text or ""))
    if not matches:
        return None
    try:
        val = float(matches[-1])
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(1.0, val))


def parse_psnr_stderr(stderr_text: str) -> float | None:
    """Extract aggregate `PSNR ... average:<val>` dB score from FFmpeg stderr."""
    matches = _PSNR_RE.findall(str(stderr_text or ""))
    if not matches:
        return None
    raw = matches[-1].strip().lower()
    if raw == "inf":
        return float("inf")
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def parse_vmaf_stderr(stderr_text: str) -> float | None:
    """Extract aggregate `VMAF score: <val>` from FFmpeg `libvmaf` stderr."""
    matches = _VMAF_RE.findall(str(stderr_text or ""))
    if not matches:
        return None
    try:
        val = float(matches[-1])
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(100.0, val))


def compute_compare_timestamps(
    duration: float,
    *,
    clip_seconds: float = DEFAULT_CLIP_SECONDS,
    fractions: tuple[float, ...] = DEFAULT_SAMPLE_FRACTIONS,
) -> list[tuple[float, float, int]]:
    """Compute aligned `(start_s, clip_s, pct)` sample windows at 20%, 50%, 80%."""
    dur = float(duration or 0.0)
    if dur <= 0.0:
        raise ValueError("Cannot sample comparison clips from a zero-duration video.")
    target_clip = max(0.5, float(clip_seconds or DEFAULT_CLIP_SECONDS))

    if dur <= target_clip * 1.25:
        return [(0.0, min(dur, target_clip), 50)]

    eff_clip = min(target_clip, max(1.0, dur / (len(fractions) + 0.5)))
    max_start = max(0.0, dur - eff_clip)
    windows: list[tuple[float, float, int]] = []
    for frac in fractions:
        raw_start = dur * float(frac) - (eff_clip * 0.5)
        start_s = max(0.0, min(max_start, raw_start))
        windows.append((round(start_s, 3), round(eff_clip, 3), int(round(frac * 100))))
    return windows


def _default_libvmaf_threads() -> int:
    try:
        from bot.utils.telemetry import read_container_vcpus

        vcpus = max(1, int(round(float(read_container_vcpus()))))
    except Exception:
        vcpus = max(1, int(os.cpu_count() or 2))
    return max(1, min(4, vcpus))


def _is_permanent_libvmaf_error(stderr_text: str) -> bool:
    low = str(stderr_text or "").lower()
    if "no such filter" in low and "vmaf" in low:
        return True
    if "libvmaf" in low or "vmaf" in low:
        return any(
            kw in low
            for kw in (
                "error initializing",
                "failed to",
                "could not open",
                "cannot open",
                "model",
                "not found",
                "invalid argument",
                "no such",
            )
        )
    return False


def build_metrics_filtergraph(
    *,
    src_width: int,
    src_height: int,
    enc_width: int,
    enc_height: int,
    use_vmaf: bool = False,
    vmaf_threads: int | None = None,
    src_meta: dict[str, Any] | None = None,
    enc_meta: dict[str, Any] | None = None,
) -> str:
    """Build single-pass aligned FFmpeg filtergraph computing SSIM + PSNR (+ optional libvmaf)."""
    def _parse_sar_ratio(meta: dict[str, Any] | None) -> float:
        if not isinstance(meta, dict):
            return 1.0
        raw_sar = str(meta.get("sample_aspect_ratio") or "").strip()
        if not raw_sar or raw_sar in ("0:1", "1:1", "N/A"):
            streams = meta.get("video_streams") or []
            for st in streams:
                if isinstance(st, dict) and not (st.get("disposition") or {}).get("attached_pic"):
                    raw_sar = str(st.get("sample_aspect_ratio") or "").strip()
                    break
        if ":" in raw_sar:
            parts = raw_sar.split(":", 1)
            try:
                num, den = float(parts[0]), float(parts[1])
                if num > 0 and den > 0:
                    return num / den
            except ValueError:
                pass
        return 1.0

    src_sar = _parse_sar_ratio(src_meta)
    enc_sar = _parse_sar_ratio(enc_meta)
    src_crop_prefix = ""
    enc_scale_prefix = ""
    sar_norm = "setsar=1," if (abs(src_sar - 1.0) > 0.01 or abs(enc_sar - 1.0) > 0.01) else ""
    if src_width > 0 and src_height > 0 and enc_width > 0 and enc_height > 0:
        src_ar = (src_width * src_sar) / float(src_height)
        enc_ar = (enc_width * enc_sar) / float(enc_height)
        ar_diff = abs(src_ar - enc_ar) / max(src_ar, enc_ar)
        if ar_diff > 0.03:
            # Aspect ratio diverged (e.g. -autocrop removed letterbox/pillarbox bars):
            # center-crop source to match encoded AR instead of stretching encoded frames.
            if enc_ar > src_ar:
                target_w = int(src_width)
                target_h = max(2, min(int(src_height), (int(round((src_width * src_sar) / enc_ar)) // 2) * 2))
                crop_x = 0
                crop_y = max(0, ((int(src_height) - target_h) // 4) * 2)
            else:
                target_h = int(src_height)
                target_w = max(2, min(int(src_width), (int(round((src_height * enc_ar) / max(src_sar, 1e-6))) // 2) * 2))
                crop_x = max(0, ((int(src_width) - target_w) // 4) * 2)
                crop_y = 0
            src_crop_prefix = f"crop={target_w}:{target_h}:{crop_x}:{crop_y},"
            if enc_width != target_w or enc_height != target_h or sar_norm:
                enc_scale_prefix = f"scale={target_w}:{target_h}:flags=bicubic,{sar_norm}"
        elif enc_width != src_width or enc_height != src_height or sar_norm:
            enc_scale_prefix = f"scale={int(src_width)}:{int(src_height)}:flags=bicubic,{sar_norm}"
    elif src_width > 0 and src_height > 0 and (enc_width != src_width or enc_height != src_height or sar_norm):
        enc_scale_prefix = f"scale={int(src_width)}:{int(src_height)}:flags=bicubic,{sar_norm}"

    src_fmt_chain = f"{src_crop_prefix}{sar_norm}format=yuv420p,"
    if src_meta:
        from bot.utils.video_filters import build_hdr_tonemap_filter, is_hdr_profile

        if is_hdr_profile(src_meta) and not is_hdr_profile(enc_meta):
            tm_flt = build_hdr_tonemap_filter("hable", src_profile=src_meta)
            src_fmt_chain = f"{src_crop_prefix}{sar_norm}{tm_flt},"

    # End each metric with the shorter decoded stream instead of freezing a tail.
    if use_vmaf:
        eff_threads = _default_libvmaf_threads() if vmaf_threads is None else max(1, min(4, int(vmaf_threads)))
        return (
            f"[0:V]{enc_scale_prefix}format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS,split=3[e0][e1][e2];"
            f"[1:V]{src_fmt_chain}settb=AVTB,setpts=PTS-STARTPTS,split=3[s0][s1][s2];"
            f"[e0][s0]ssim=shortest=1[out_ssim];"
            f"[e1][s1]psnr=shortest=1,nullsink;"
            f"[e2][s2]libvmaf=n_threads={eff_threads}:shortest=1,nullsink"
        )
    return (
        f"[0:V]{enc_scale_prefix}format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS,split=2[e0][e1];"
        f"[1:V]{src_fmt_chain}settb=AVTB,setpts=PTS-STARTPTS,split=2[s0][s1];"
        f"[e0][s0]ssim=shortest=1[out_ssim];"
        f"[e1][s1]psnr=shortest=1,nullsink"
    )


def build_metrics_argv(
    src_path: str,
    enc_path: str,
    *,
    start_s: float,
    clip_s: float,
    src_width: int,
    src_height: int,
    enc_width: int,
    enc_height: int,
    use_vmaf: bool = False,
    enc_start_s: float | None = None,
    vmaf_threads: int | None = None,
    src_meta: dict[str, Any] | None = None,
    enc_meta: dict[str, Any] | None = None,
) -> list[str]:
    """Build FFmpeg argv comparing aligned 4s clip from `enc_path` against `src_path`."""
    fc = build_metrics_filtergraph(
        src_width=src_width,
        src_height=src_height,
        enc_width=enc_width,
        enc_height=enc_height,
        use_vmaf=use_vmaf,
        vmaf_threads=vmaf_threads if vmaf_threads is not None else 1,
        src_meta=src_meta,
        enc_meta=enc_meta,
    )
    ht = "1"
    argv: list[str] = ["ffmpeg", "-hide_banner", "-nostats"]
    enc_start_s = start_s if enc_start_s is None else enc_start_s
    if is_http_url(enc_path):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend(["-threads", ht, "-ss", f"{max(0.0, float(enc_start_s)):.3f}", "-t", f"{float(clip_s):.3f}", "-i", str(enc_path)])
    if is_http_url(src_path):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    argv.extend(["-threads", ht, "-ss", f"{max(0.0, float(start_s)):.3f}", "-t", f"{float(clip_s):.3f}", "-i", str(src_path)])
    argv.extend(["-filter_complex_threads", ht, "-an", "-sn", "-dn", "-filter_complex", fc, "-map", "[out_ssim]", "-f", "null", "-"])
    return argv


async def _extract_single_frame_png(
    video_path: str,
    ts_sec: float,
    out_png: str,
    *,
    vf: str | None = None,
    timeout: float = 45.0,
) -> bool:
    """Extract one accurate lossless PNG frame at `ts_sec`."""
    argv: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if is_http_url(video_path):
        argv.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
    from .os_utils import _wrap_helper_ffmpeg_priority

    threads = "1"
    argv.extend([
        "-threads", threads, "-filter_threads", threads,
        "-ss", f"{max(0.0, float(ts_sec)):.3f}",
        "-i", str(video_path),
        "-map", "0:V:0",
        "-frames:v", "1",
        "-threads", threads,
        "-an", "-sn", "-dn",
    ])
    if vf:
        argv.extend(["-vf", vf])
    argv.extend(["-pix_fmt", "rgb24", out_png])
    rc, _, _ = await run_subprocess_exec(_wrap_helper_ffmpeg_priority(argv), timeout=timeout)
    return rc == 0 and await file_io(os.path.isfile, out_png) and await file_io(os.path.getsize, out_png) > 0


def _load_compare_font(size: int):
    if ImageFont is None:
        return None
    for candidate in (
        "/usr/share/fonts/google-noto-sans-arabic-fonts/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/google-noto-sans-arabic-fonts/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/google-noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
        "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "fonts/Imprima_Love.ttf",
        "fonts/evolve.otf",
    ):
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size)
            except Exception:
                pass
    return ImageFont.load_default()


def quality_verdict_label(
    *,
    ssim: float | None = None,
    psnr: float | None = None,
    vmaf: float | None = None,
) -> str:
    """Return a concise perceptual quality verdict from VMAF/SSIM/PSNR metrics."""
    if vmaf is not None:
        if vmaf >= 93.0:
            return "Transparent"
        if vmaf >= 85.0:
            return "Very High"
        if vmaf >= 75.0:
            return "Good"
        return "Noticeable Loss"
    if ssim is not None:
        if ssim >= 0.985:
            return "Transparent"
        if ssim >= 0.965:
            return "Very High"
        if ssim >= 0.935:
            return "Good"
        return "Noticeable Loss"
    if psnr is not None:
        if math.isinf(psnr) or psnr >= 42.0:
            return "Transparent"
        if psnr >= 37.0:
            return "Very High"
        if psnr >= 32.0:
            return "Good"
        return "Noticeable Loss"
    return "N/A"


def _format_psnr_val(val: float | None) -> str:
    if val is None:
        return "N/A"
    if math.isinf(val):
        return "∞ dB"
    return f"{val:.2f} dB"


def _aligned_compare_crop(image, size, box, resample):
    """Return exactly the resize-then-crop pixels without a full integer upscale."""
    if image.size == size:
        return image.crop(box)
    iw, ih = image.size
    ow, oh = size
    factor = ow // iw if iw else 0
    # Bicubic needs two input pixels of support on either side. An exact
    # integer scale keeps the interpolation phase identical after translating
    # by whole input pixels; arbitrary ratios retain the full resize path.
    if (factor in (2, 3, 4) and (iw * factor, ih * factor) == size
            and resample == getattr(Image, "Resampling", Image).BICUBIC):
        left, top, right, bottom = box
        x0 = max(0, left // factor - 2)
        y0 = max(0, top // factor - 2)
        x1 = min(iw, (right + factor - 1) // factor + 2)
        y1 = min(ih, (bottom + factor - 1) // factor + 2)
        if (x1 - x0) * (y1 - y0) < iw * ih:
            with image.crop((x0, y0, x1, y1)) as region:
                with region.resize(((x1 - x0) * factor, (y1 - y0) * factor), resample=resample) as aligned:
                    return aligned.crop((left - x0 * factor, top - y0 * factor,
                                         right - x0 * factor, bottom - y0 * factor))
    with image.resize(size, resample=resample) as aligned:
        return aligned.crop(box)


def _composite_compare_overlay(canvas, overlay):
    """Composite in-place in bounded horizontal bands, preserving exact RGBA pixels."""
    # The rest of the canvas is already opaque and unchanged. A full-frame
    # composite would allocate another full RGBA canvas before RGB conversion.
    width, height = canvas.size
    for top in range(0, height, 128):
        box = (0, top, width, min(top + 128, height))
        with closing(overlay.crop(box)) as band:
            if not band.getbbox():
                continue
            with closing(canvas.crop(box)) as background:
                with closing(Image.alpha_composite(background, band)) as merged:
                    canvas.paste(merged, (0, top))


def render_compare_png(
    frame_pairs: list[tuple[float, int, str, str]],
    out_path: str,
    *,
    metrics: dict[str, Any],
    src_name: str = "Source",
    enc_name: str = "Encoded",
    src_meta: dict[str, Any] | None = None,
    enc_meta: dict[str, Any] | None = None,
    crop_size: tuple[int, int] = (320, 180),
    zoom_factor: int = 2,
) -> str:
    """Render a 2x2 zoomed 1:1 pixel-crop comparison PNG (`Source` vs `Encoded`) with metrics header.

    Explicitly closes every Pillow `Image` instance in `finally:` blocks to keep RAM bounded.
    """
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow is required for /compare visual rendering.")

    valid_pairs = [
        (ts, pct, sp, ep)
        for ts, pct, sp, ep in (frame_pairs or [])
        if sp and ep and os.path.isfile(sp) and os.path.isfile(ep)
    ]
    if not valid_pairs:
        raise ValueError("No valid aligned frame pairs available to render comparison PNG.")

    # Select 2 rows for the 2x2 grid (Row 0 = first sample, Row 1 = last sample; if 1 pair, use 2 crop offsets)
    if len(valid_pairs) >= 2:
        row_specs = [
            (valid_pairs[0], "center"),
            (valid_pairs[-1], "center"),
        ]
    else:
        row_specs = [
            (valid_pairs[0], "center"),
            (valid_pairs[0], "upper_left"),
        ]

    nearest_resample = getattr(Image, "Resampling", Image).NEAREST
    bicubic_resample = getattr(Image, "Resampling", Image).BICUBIC

    zoom = max(1, min(4, int(zoom_factor or 2)))
    base_cw = max(80, int(crop_size[0]))
    base_ch = max(60, int(crop_size[1]))
    tile_w = base_cw * zoom
    tile_h = base_ch * zoom

    pad = 14
    header_h = 112
    canvas_w = 2 * tile_w + 3 * pad
    canvas_h = header_h + 2 * tile_h + 3 * pad

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (16, 18, 24, 255))
    overlay = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    final_img = None
    tmp_out = f"{out_path}.{uuid.uuid4().hex[:8]}.tmp"

    try:
        draw = ImageDraw.Draw(canvas)
        ov_draw = ImageDraw.Draw(overlay)

        # Header banner
        draw.rectangle([0, 0, canvas_w, header_h], fill=(24, 28, 38, 255))
        draw.line([(0, header_h - 1), (canvas_w, header_h - 1)], fill=(54, 62, 84, 255), width=2)

        title_font = _load_compare_font(22)
        sub_font = _load_compare_font(15)
        metric_font = _load_compare_font(17)
        pill_font = _load_compare_font(15)

        draw.text(
            (pad + 2, 12),
            f"Visual Quality Comparison — Source vs Encoded ({zoom}x 1:1 Pixel Crop)",
            font=title_font,
            fill=(242, 246, 252, 255),
        )

        s_sz = int((src_meta or {}).get("size_bytes") or 0)
        e_sz = int((enc_meta or {}).get("size_bytes") or 0)
        s_res = f"{int((src_meta or {}).get('width') or 0)}x{int((src_meta or {}).get('height') or 0)}"
        e_res = f"{int((enc_meta or {}).get('width') or 0)}x{int((enc_meta or {}).get('height') or 0)}"
        delta_txt = ""
        if s_sz > 0 and e_sz > 0:
            saved_pct = (1.0 - (e_sz / float(s_sz))) * 100.0
            delta_txt = f" ({saved_pct:+.1f}% saved)"
        s_codec = str((src_meta or {}).get("vcodec") or "unknown")[:12].upper()
        e_codec = str((enc_meta or {}).get("vcodec") or "unknown")[:12].upper()
        s_rate = float((src_meta or {}).get("bitrate_bps") or 0) / 1000
        e_rate = float((enc_meta or {}).get("bitrate_bps") or 0) / 1000
        rate_delta = f" ({100 * (e_rate / s_rate - 1):+.1f}%)" if s_rate and e_rate else ""
        s_short = str(src_name or "Source")[:22]
        e_short = str(enc_name or "Encoded")[:22]
        info_line = (
            f"Original · {s_short} [{s_codec} {s_res}, {hbs(s_sz) if s_sz else '-'}]   →   "
            f"Encoded · {e_short} [{e_codec} {e_res}, {hbs(e_sz) if e_sz else '-'}]{delta_txt}"
        )
        draw.text((pad + 2, 44), info_line, font=sub_font, fill=(168, 180, 204, 255))

        draw.text(
            (pad + 2, 65), f"Bitrate {s_rate:.0f} → {e_rate:.0f} kb/s{rate_delta}",
            font=sub_font, fill=(168, 180, 204, 255),
        )
        ssim_v = metrics.get("ssim")
        psnr_v = metrics.get("psnr")
        vmaf_v = metrics.get("vmaf")
        verdict = str(metrics.get("verdict") or quality_verdict_label(ssim=ssim_v, psnr=psnr_v, vmaf=vmaf_v))
        metric_parts = [
            f"SSIM: {ssim_v:.4f}" if ssim_v is not None else "SSIM: N/A",
            f"PSNR: {_format_psnr_val(psnr_v)}",
        ]
        if vmaf_v is not None:
            metric_parts.append(f"VMAF: {vmaf_v:.2f}")
        metric_parts.append(f"Verdict: {verdict}")
        draw.text((pad + 2, 88), "   |   ".join(metric_parts), font=metric_font, fill=(116, 226, 178, 255))

        # Render 2x2 grid rows
        for row_idx, ((ts, pct, sp, ep), region_mode) in enumerate(row_specs):
            src_im = None
            enc_im = None
            src_rgb = None
            enc_rgb = None
            src_crop = None
            enc_crop = None
            src_zoom = None
            enc_zoom = None
            try:
                src_im = Image.open(sp)
                enc_im = Image.open(ep)
                # Determine alignment from image dimensions before decoding pixels.
                sw, sh = src_im.size
                ew, eh = enc_im.size
                # Keep the source alignment as a rectangle, not a large
                # intermediate image. The final crop needs only its translated coordinates.
                ax0 = ay0 = 0
                if sw > 0 and sh > 0 and ew > 0 and eh > 0:
                    s_ar = sw / float(sh)
                    e_ar = ew / float(eh)
                    if abs(s_ar - e_ar) / max(s_ar, e_ar) > 0.03:
                        if e_ar > s_ar:
                            ch_ar = max(2, min(sh, (int(round(sw / e_ar)) // 2) * 2))
                            ay0 = max(0, (sh - ch_ar) // 2)
                            sh = ch_ar
                        else:
                            cw_ar = max(2, min(sw, (int(round(sh * e_ar)) // 2) * 2))
                            ax0 = max(0, (sw - cw_ar) // 2)
                            sw = cw_ar
                cw = min(base_cw, sw)
                ch = min(base_ch, sh)
                if region_mode == "upper_left":
                    x0 = max(0, (sw - cw) // 4)
                    y0 = max(0, (sh - ch) // 4)
                else:
                    x0 = max(0, (sw - cw) // 2)
                    y0 = max(0, (sh - ch) // 2)
                box = (x0, y0, x0 + cw, y0 + ch)

                # The source crop is small. Release the full decoded source
                # before decoding and aligning the encoded frame at full size.
                src_rgb = src_im if src_im.mode == "RGB" else src_im.convert("RGB")
                src_crop = src_rgb.crop((ax0 + x0, ay0 + y0, ax0 + x0 + cw, ay0 + y0 + ch))
                if src_rgb is not src_im:
                    src_rgb.close()
                src_rgb = None
                src_im.close()
                src_im = None
                src_zoom = src_crop.resize((tile_w, tile_h), resample=nearest_resample)

                enc_rgb = enc_im if enc_im.mode == "RGB" else enc_im.convert("RGB")
                enc_crop = _aligned_compare_crop(enc_rgb, (sw, sh), box, bicubic_resample)
                enc_zoom = enc_crop.resize((tile_w, tile_h), resample=nearest_resample)

                y_pos = header_h + pad + row_idx * (tile_h + pad)
                x_left = pad
                x_right = pad * 2 + tile_w

                draw.rectangle([x_left - 1, y_pos - 1, x_left + tile_w + 1, y_pos + tile_h + 1], outline=(58, 68, 92, 255), width=1)
                draw.rectangle([x_right - 1, y_pos - 1, x_right + tile_w + 1, y_pos + tile_h + 1], outline=(58, 68, 92, 255), width=1)
                canvas.paste(src_zoom, (x_left, y_pos))
                canvas.paste(enc_zoom, (x_right, y_pos))

                ts_lbl = f"{format_hms(ts)} ({pct}%)"
                for x_tile, lbl, pill_bg in (
                    (x_left, f"SOURCE · {ts_lbl}", (24, 96, 62, 215)),
                    (x_right, f"ENCODED · {ts_lbl}", (118, 64, 18, 215)),
                ):
                    try:
                        bb = ov_draw.textbbox((0, 0), lbl, font=pill_font)
                        tw, th = bb[2] - bb[0], bb[3] - bb[1]
                    except Exception:
                        tw, th = len(lbl) * 8, 16
                    px1, py1 = x_tile + 10, y_pos + 10
                    px2, py2 = px1 + tw + 16, py1 + th + 10
                    ov_draw.rounded_rectangle([px1, py1, px2, py2], radius=6, fill=pill_bg)
                    ov_draw.text((px1 + 8, py1 + 5), lbl, font=pill_font, fill=(255, 255, 255, 252))
            finally:
                for img_obj in (src_zoom, enc_zoom, src_crop, enc_crop):
                    if img_obj is not None:
                        img_obj.close()
                if src_rgb is not None and src_rgb is not src_im:
                    src_rgb.close()
                if enc_rgb is not None and enc_rgb is not enc_im:
                    enc_rgb.close()
                for img_obj in (src_im, enc_im):
                    if img_obj is not None:
                        img_obj.close()

        _composite_compare_overlay(canvas, overlay)
        overlay.close()
        overlay = None
        final_img = canvas.convert("RGB")
        canvas.close()
        canvas = None
        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        final_img.save(tmp_out, "PNG", optimize=True)
        os.replace(tmp_out, out_path)
        return out_path
    finally:
        for img_obj in (final_img, overlay, canvas):
            if img_obj is not None:
                try:
                    img_obj.close()
                except Exception:
                    pass
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


def _mean_finite(vals: list[float]) -> float | None:
    if not vals:
        return None
    if any(math.isinf(v) for v in vals):
        finite = [v for v in vals if math.isfinite(v)]
        return float("inf") if not finite else (sum(finite) / len(finite))
    return sum(vals) / len(vals)


async def run_quality_comparison(
    src_path: str,
    enc_path: str,
    work_dir: str,
    *,
    src_name: str | None = None,
    enc_name: str | None = None,
    clip_seconds: float = DEFAULT_CLIP_SECONDS,
    on_status: Callable[[str], Any] | None = None,
    timeout_per_clip: float = 180.0,
    source_trim: float = 0,
    measure: bool = True,
    existing_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run 3x 4s objective comparison (SSIM/PSNR/+libvmaf) and render 2x2 1:1 crop PNG.

    All temporary frame PNGs/clips are created in a private temp subdirectory and
    always removed in `finally:`.
    """
    from bot.workers.encoders.encode import apply_ffmpeg_nice_args

    await file_io(os.makedirs, work_dir, exist_ok=True)
    clips_dir = os.path.join(work_dir, f"cmp_clips_{uuid.uuid4().hex[:8]}")
    try:
        await file_io(os.makedirs, clips_dir, exist_ok=True)
        src_meta = await probe_media_details(src_path)
        enc_meta = await probe_media_details(enc_path)

        src_offset, src_dur = _visual_sampling_interval(src_meta)
        enc_offset, enc_dur = _visual_sampling_interval(enc_meta)
        if source_trim > src_offset:
            src_dur = max(0, src_dur - (source_trim - src_offset))
            src_offset = source_trim
            if src_dur <= 0:
                raise ValueError("No source picture remains after the comparison offset.")
        eff_dur = min(src_dur, enc_dur) if (src_dur > 0 and enc_dur > 0) else max(src_dur, enc_dur)
        if eff_dur <= 0.0:
            raise ValueError("Could not determine video duration for comparison.")

        windows = compute_compare_timestamps(eff_dur, clip_seconds=clip_seconds)
        use_vmaf = measure and await check_libvmaf_available()

        src_w = int(src_meta.get("width") or 0)
        src_h = int(src_meta.get("height") or 0)
        enc_w = int(enc_meta.get("width") or 0)
        enc_h = int(enc_meta.get("height") or 0)

        from bot.utils.video_filters import build_hdr_tonemap_filter, is_hdr_profile

        src_frame_vf: str | None = None
        if is_hdr_profile(src_meta) and not is_hdr_profile(enc_meta):
            src_frame_vf = build_hdr_tonemap_filter("hable", src_profile=src_meta)

        clip_results: list[dict[str, Any]] = []
        frame_pairs: list[tuple[float, int, str, str]] = []

        async with get_media_tool_semaphore():
            for idx, (start_s, dur_s, pct) in enumerate(windows, start=1):
                if on_status:
                    res = on_status(
                        f"Comparing clip {idx}/{len(windows)} ({pct}% @ {format_hms(src_offset + start_s)})…"
                    )
                    if hasattr(res, "__await__"):
                        await res

                if measure:
                    argv = build_metrics_argv(
                        src_path,
                        enc_path,
                        start_s=src_offset + start_s,
                        enc_start_s=enc_offset + start_s,
                        clip_s=dur_s,
                        src_width=src_w,
                        src_height=src_h,
                        enc_width=enc_w,
                        enc_height=enc_h,
                        use_vmaf=use_vmaf,
                        src_meta=src_meta,
                        enc_meta=enc_meta,
                    )
                    rc, _, stderr_txt = await run_subprocess_exec(
                        apply_ffmpeg_nice_args(argv),
                        timeout=timeout_per_clip,
                        max_stderr=131_072,
                    )

                    # If libvmaf failed (e.g. missing model file), gracefully retry clip with SSIM + PSNR only
                    if use_vmaf and (rc != 0 or parse_ssim_stderr(stderr_txt) is None):
                        LOGS.debug(f"[compare] libvmaf pass failed (rc={rc}); falling back to SSIM+PSNR.")
                        vmaf_err_txt = stderr_txt
                        use_vmaf = False
                        fb_argv = build_metrics_argv(
                            src_path,
                            enc_path,
                            start_s=src_offset + start_s,
                            enc_start_s=enc_offset + start_s,
                            clip_s=dur_s,
                            src_width=src_w,
                            src_height=src_h,
                            enc_width=enc_w,
                            enc_height=enc_h,
                            use_vmaf=False,
                            src_meta=src_meta,
                            enc_meta=enc_meta,
                        )
                        rc, _, stderr_txt = await run_subprocess_exec(
                            apply_ffmpeg_nice_args(fb_argv),
                            timeout=timeout_per_clip,
                            max_stderr=131_072,
                        )
                        if _is_permanent_libvmaf_error(vmaf_err_txt):
                            global _LIBVMAF_AVAILABLE
                            _LIBVMAF_AVAILABLE = False

                    if rc != 0:
                        raise RuntimeError(
                            f"FFmpeg comparison failed at {pct}% (rc={rc})."
                        )

                    ssim_val = parse_ssim_stderr(stderr_txt)
                    psnr_val = parse_psnr_stderr(stderr_txt)
                    vmaf_val = parse_vmaf_stderr(stderr_txt) if use_vmaf else None
                    clip_results.append(
                        {
                            "pct": pct,
                            "start_s": round(src_offset + start_s, 3),
                            "duration_s": dur_s,
                            "ssim": ssim_val,
                            "psnr": psnr_val,
                            "vmaf": vmaf_val,
                        }
                    )

                # Extract aligned midpoint frame PNGs only for visual grid endpoints
                # (render_compare_png displays at most 2 frames: first & last; middle is only
                # extracted as a fallback if one endpoint fails).
                if idx == 1 or idx == len(windows):
                    mid_ts = start_s + (dur_s * 0.5)
                    # If the midpoint has no matching frames, retry both inputs
                    # at the same start time. Paths are unique to each attempt.
                    for attempt, frame_ts in enumerate((mid_ts, start_s)):
                        suffix = "_retry" if attempt else ""
                        src_png = os.path.join(clips_dir, f"src_{idx}{suffix}.png")
                        enc_png = os.path.join(clips_dir, f"enc_{idx}{suffix}.png")
                        ok_s = await _extract_single_frame_png(src_path, src_offset + frame_ts, src_png, vf=src_frame_vf)
                        ok_e = await _extract_single_frame_png(enc_path, enc_offset + frame_ts, enc_png)
                        if ok_s and ok_e:
                            frame_pairs.append((src_offset + frame_ts, pct, src_png, enc_png))
                            break

            if len(frame_pairs) < 2 and len(windows) >= 3:
                fb_start, fb_dur, fb_pct = windows[1]
                fb_mid = fb_start + (fb_dur * 0.5)
                src_png = os.path.join(clips_dir, "src_2.png")
                enc_png = os.path.join(clips_dir, "enc_2.png")
                ok_s = await _extract_single_frame_png(src_path, src_offset + fb_mid, src_png, vf=src_frame_vf)
                ok_e = await _extract_single_frame_png(enc_path, enc_offset + fb_mid, enc_png)
                if ok_s and ok_e:
                    frame_pairs.append((src_offset + fb_mid, fb_pct, src_png, enc_png))
                    frame_pairs.sort(key=lambda item: item[0])

        ssim_vals = [c["ssim"] for c in clip_results if c["ssim"] is not None]
        psnr_vals = [c["psnr"] for c in clip_results if c["psnr"] is not None]
        vmaf_vals = [c["vmaf"] for c in clip_results if c["vmaf"] is not None]

        avg_ssim = _mean_finite(ssim_vals) if measure else (existing_metrics or {}).get("ssim")
        avg_psnr = _mean_finite(psnr_vals) if measure else (existing_metrics or {}).get("psnr")
        avg_vmaf = _mean_finite(vmaf_vals)
        verdict = quality_verdict_label(ssim=avg_ssim, psnr=avg_psnr, vmaf=avg_vmaf)

        metrics_summary = {
            "ssim": avg_ssim,
            "psnr": avg_psnr,
            "vmaf": avg_vmaf,
            "vmaf_available": bool(avg_vmaf is not None),
            "verdict": verdict,
            "clips": clip_results,
        }

        disp_src = sanitize_filename(src_name or os.path.basename(src_path) or "source")
        disp_enc = sanitize_filename(enc_name or os.path.basename(enc_path) or "encoded")
        out_png = os.path.join(work_dir, f"{Path(disp_enc).stem[:48]}_compare.png")

        if frame_pairs:
            await await_worker_completion(sync_to_async(
                render_compare_png,
                frame_pairs,
                out_png,
                metrics=metrics_summary,
                src_name=disp_src,
                enc_name=disp_enc,
                src_meta=src_meta,
                enc_meta=enc_meta,
            ))
        else:
            out_png = None

        return {
            "png_path": out_png,
            "metrics": metrics_summary,
            "src_meta": src_meta,
            "enc_meta": enc_meta,
            "src_name": disp_src,
            "enc_name": disp_enc,
        }
    finally:
        from .os_utils import async_rmtree

        await await_worker_completion(async_rmtree(clips_dir))


def format_compare_caption_html(result: dict[str, Any]) -> str:
    """Format a concise Telegram HTML caption accompanying the `/compare` PNG (never slices mid-tag)."""
    m = result.get("metrics") or {}
    src_meta = result.get("src_meta") or {}
    enc_meta = result.get("enc_meta") or {}
    raw_src = str(result.get("src_name") or "Source")
    raw_enc = str(result.get("enc_name") or "Encoded")

    s_sz = int(src_meta.get("size_bytes") or 0)
    e_sz = int(enc_meta.get("size_bytes") or 0)
    sz_line = ""
    if s_sz > 0 and e_sz > 0:
        saved_pct = (1.0 - (e_sz / float(s_sz))) * 100.0
        sz_line = (
            f"\n• <b>Size:</b> <code>{html_escape(hbs(s_sz))}</code> → "
            f"<code>{html_escape(hbs(e_sz))}</code> (<code>{saved_pct:+.1f}%</code>)"
        )

    ssim_v = m.get("ssim")
    psnr_v = m.get("psnr")
    vmaf_v = m.get("vmaf")
    ssim_str = f"{ssim_v:.4f}" if ssim_v is not None else "N/A"
    psnr_str = _format_psnr_val(psnr_v)
    vmaf_bit = f" | <b>VMAF:</b> <code>{vmaf_v:.2f}</code>" if vmaf_v is not None else ""
    verdict = html_escape(str(m.get("verdict") or "N/A"))

    clips = (m.get("clips") or [])[:3]
    clip_bits = []
    for c in clips:
        cs = f"{c['ssim']:.4f}" if c.get("ssim") is not None else "-"
        cp = _format_psnr_val(c.get("psnr"))
        cv = f"/{c['vmaf']:.1f}" if c.get("vmaf") is not None else ""
        clip_bits.append(f"{c['pct']}%: {cs}/{cp}{cv}")
    samples_label = "Samples"
    if clips:
        seconds = clips[0].get("duration_s")
        if (
            type(seconds) in (int, float)
            and 0 < seconds < math.inf
            and all(c.get("duration_s") == seconds for c in clips)
        ):
            samples_label += f" ({len(clips)}×{seconds:g}s)"
    clips_line = f"\n• <b>{samples_label}:</b> <code>{html_escape(' · '.join(clip_bits))}</code>" if clip_bits else ""

    def _assemble(name_limit: int, include_clips: bool) -> str:
        s_txt = raw_src if len(raw_src) <= name_limit else raw_src[: max(1, name_limit - 1)] + "…"
        e_txt = raw_enc if len(raw_enc) <= name_limit else raw_enc[: max(1, name_limit - 1)] + "…"
        return (
            f"<b>🔬 Quality Comparison — {verdict}</b>\n"
            f"• <b>Source:</b> <code>{html_escape(s_txt)}</code>\n"
            f"• <b>Encoded:</b> <code>{html_escape(e_txt)}</code>"
            f"{sz_line}\n"
            f"• <b>SSIM:</b> <code>{html_escape(ssim_str)}</code> | "
            f"<b>PSNR:</b> <code>{html_escape(psnr_str)}</code>{vmaf_bit}"
            f"{clips_line if include_clips else ''}"
        )

    for limit, inc_clips in ((90, True), (90, False), (60, False), (36, False), (20, False)):
        cap = _assemble(limit, inc_clips)
        if utf16_len(cap) <= 1020:
            return cap
    return clamp_telegram_caption(_assemble(12, False), 1020, parse_mode="html")
