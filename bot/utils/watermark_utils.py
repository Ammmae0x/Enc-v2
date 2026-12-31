"""Optional PNG / text watermark configuration and FFmpeg filter injection (`/wm` & `-wm`)."""

from __future__ import annotations

import base64
import json
import os
import threading
from pathlib import Path
from typing import Any

from bot import LOGS
from bot.utils.bot_utils import atomic_write_bytes, atomic_write_text
from bot.utils.media_registry import looks_like_image_magic
from bot.utils.os_utils import safe_resolve_under

WATERMARK_FILE = ".watermark.json"
WATERMARK_IMG_PATH = os.path.join("fonts", "watermark.png")
_MAX_MIRROR_IMG_BYTES = 512 * 1024
_wm_lock = threading.Lock()

VALID_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")

_OVERLAY_COORDS = {
    "top-left": "16:16",
    "top-right": "main_w-overlay_w-16:16",
    "bottom-left": "16:main_h-overlay_h-16",
    "bottom-right": "main_w-overlay_w-16:main_h-overlay_h-16",
}

_DRAWTEXT_COORDS = {
    "top-left": ("18", "18"),
    "top-right": ("w-tw-18", "18"),
    "bottom-left": ("18", "h-th-18"),
    "bottom-right": ("w-tw-18", "h-th-18"),
}


def default_watermark_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "mode": "text",  # "text" | "image"
        "text": "",
        "image_path": WATERMARK_IMG_PATH,
        "position": "bottom-right",
        "opacity": 0.45,
        "scale_pct": 14,
    }


def load_watermark_config(path: str | None = None) -> dict[str, Any]:
    store = WATERMARK_FILE if path is None else path
    cfg = default_watermark_config()
    if not store or not os.path.isfile(store):
        return cfg
    with _wm_lock:
        try:
            with open(store, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception as exc:
            LOGS.warning(f"[watermark] Failed reading {store}: {exc}")
    if cfg.get("position") not in VALID_POSITIONS:
        cfg["position"] = "bottom-right"
    try:
        cfg["opacity"] = max(0.1, min(1.0, float(cfg.get("opacity", 0.45))))
    except (TypeError, ValueError):
        cfg["opacity"] = 0.45
    try:
        cfg["scale_pct"] = max(5, min(40, int(cfg.get("scale_pct", 14))))
    except (TypeError, ValueError):
        cfg["scale_pct"] = 14
    cfg["enabled"] = bool(cfg.get("enabled", False))
    return cfg


def _watermark_image_path(value) -> Path | None:
    # Reject a symlink at the root as well as escapes through children.
    fonts = Path("fonts")
    if fonts.is_symlink():
        return None
    try:
        path = safe_resolve_under(fonts, value or WATERMARK_IMG_PATH, allow_prefix_overlap=True)
    except (OSError, ValueError, RuntimeError):
        return None
    return path if path != fonts.resolve() else None


def _has_image_header(data: bytes) -> bool:
    # Only accept binary image signatures for FFmpeg inputs.
    header = data[:12]
    return not header.lstrip().startswith(b"<") and looks_like_image_magic(header)


def is_watermark_image_file(path) -> bool:
    if path is None or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as image:
            return _has_image_header(image.read(12))
    except OSError:
        return False


def restore_watermark_image_if_needed(path: str | None = None) -> bool:
    """Restore PNG logo watermark from embedded `image_b64` in `.watermark.json` after container rebuild."""
    cfg = load_watermark_config(path=path)
    img_b64 = cfg.get("image_b64")
    if not img_b64 or not isinstance(img_b64, str):
        return False
    target = _watermark_image_path(cfg.get("image_path"))
    if target is None or is_watermark_image_file(target):
        return False
    if len(img_b64) > 4 * ((_MAX_MIRROR_IMG_BYTES + 2) // 3):
        return False
    try:
        raw_bytes = base64.b64decode(img_b64.encode("ascii"), validate=True)
        if len(raw_bytes) > _MAX_MIRROR_IMG_BYTES or not _has_image_header(raw_bytes):
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(str(target), raw_bytes)
        return True
    except Exception as exc:
        LOGS.warning(f"[watermark] Failed restoring watermark image: {exc}")
        return False


def save_watermark_config(cfg: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    store = WATERMARK_FILE if path is None else path
    merged = default_watermark_config()
    merged.update(cfg or {})
    if merged.get("position") not in VALID_POSITIONS:
        merged["position"] = "bottom-right"
    merged["opacity"] = round(max(0.1, min(1.0, float(merged.get("opacity", 0.45)))), 2)
    merged["scale_pct"] = max(5, min(40, int(merged.get("scale_pct", 14))))
    merged["enabled"] = bool(merged.get("enabled", False))
    if merged.get("mode") == "image":
        img_p = _watermark_image_path(merged.get("image_path"))
        if img_p is None:
            merged["image_path"] = WATERMARK_IMG_PATH
            merged.pop("image_b64", None)
            merged["enabled"] = False
        elif img_p.is_file():
            try:
                size = os.path.getsize(img_p)
                if size <= _MAX_MIRROR_IMG_BYTES:
                    from bot.utils.file_io import read_size_limited_file

                    # A local image replacement can race the size check.
                    raw = read_size_limited_file(img_p, _MAX_MIRROR_IMG_BYTES, size)
                    if len(raw) <= _MAX_MIRROR_IMG_BYTES and _has_image_header(raw):
                        merged["image_b64"] = base64.b64encode(raw).decode("ascii")
                    else:
                        merged.pop("image_b64", None)
                    del raw
                else:
                    merged.pop("image_b64", None)
            except OSError:
                merged.pop("image_b64", None)
    else:
        merged.pop("image_b64", None)

    serialized = json.dumps(merged, indent=2, sort_keys=True) + "\n"
    with _wm_lock:
        atomic_write_text(store, serialized)
    if path is None or store == WATERMARK_FILE:
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(serialized.rstrip("\n"), "watermark")
        except Exception:
            pass
    return merged


def _escape_drawtext(text: str) -> str:
    return (
        str(text or "")
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\u2019")
        .replace(",", "\\,")
        .replace(";", "\\;")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def _find_font_file(text: str = "") -> str | None:
    has_arabic = any(
        "\u0600" <= ch <= "\u06ff" or "\u0750" <= ch <= "\u077f" or "\u08a0" <= ch <= "\u08ff"
        for ch in str(text or "")
    )
    arabic_cands = (
        "/usr/share/fonts/google-noto-sans-arabic-fonts/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/google-noto-sans-arabic-fonts/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/google-noto/NotoSansArabic-Bold.ttf",
    )
    latin_cands = (
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
        "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "fonts/Imprima_Love.ttf",
        "fonts/evolve.otf",
    )
    cands = (arabic_cands + latin_cands) if has_arabic else (latin_cands + arabic_cands)
    for cand in cands:
        if os.path.isfile(cand):
            return cand
    return None


def is_watermark_configured(cfg: dict[str, Any] | None) -> bool:
    if not isinstance(cfg, dict):
        return False
    mode = str(cfg.get("mode") or "text").lower()
    if mode == "image":
        return is_watermark_image_file(_watermark_image_path(cfg.get("image_path")))
    return bool(str(cfg.get("text") or "").strip())


def apply_watermark_to_ffmpeg_cmd(
    cmd: list[str] | str,
    cfg: dict[str, Any] | None,
    profile: dict[str, Any] | None = None,
) -> tuple[list[str] | str, str | None]:
    """Inject PNG overlay or drawtext watermark cleanly into a list-form FFmpeg command.

    Returns `(updated_cmd, applied_note_or_None)`.
    """
    if not isinstance(cmd, list) or not cmd or not isinstance(cfg, dict):
        return cmd, None
    mode = str(cfg.get("mode") or "text").lower()
    image = _watermark_image_path(cfg.get("image_path")) if mode == "image" else None
    if mode == "image":
        if not is_watermark_image_file(image):
            return cmd, None
    elif not is_watermark_configured(cfg):
        return cmd, None

    # Do not apply video filter if video stream is set to stream-copy
    from bot.utils.video_filters import _detect_cmd_video_target

    if _detect_cmd_video_target(cmd)[0] == "copy":
        return cmd, None

    pos = cfg.get("position") if cfg.get("position") in VALID_POSITIONS else "bottom-right"
    opacity = max(0.1, min(1.0, float(cfg.get("opacity", 0.45))))
    out_cmd = list(cmd)

    # Locate existing -vf / -filter:v if present
    vf_idx = None
    for i, tok in enumerate(out_cmd):
        if str(tok).lower() in ("-vf", "-filter:v") and i + 1 < len(out_cmd):
            vf_idx = i
            break

    if mode == "image":
        img_p = str(image)
        # If command already has -filter_complex, skip to avoid breaking custom graphs
        if any(str(t).lower() in ("-filter_complex", "-lavfi") for t in out_cmd):
            return cmd, None
        # Append the image after existing inputs so their -map indices stay valid.
        input_options = [
            i for i, tok in enumerate(out_cmd[:-1]) if str(tok).lower() == "-i"
        ]
        if not input_options:
            return cmd, None

        image_index = len(input_options)
        input_end = input_options[-1] + 2
        existing_vf = ""
        if vf_idx is not None:
            existing_vf = str(out_cmd[vf_idx + 1]).strip()
            del out_cmd[vf_idx : vf_idx + 2]
            if vf_idx < input_end:
                input_end -= 2

        out_cmd[input_end:input_end] = ["-i", img_p]

        # Resolve a single video map before building the overlay graph. Both
        # relative and probed absolute selectors must feed the same track
        # that the command asked to place in the output.
        video_indices = {
            str(st["index"]) for st in (profile or {}).get("video_streams", [])
            if "index" in st and not (st.get("disposition") or {}).get("attached_pic")
        }
        video_maps = []
        fallback_numeric_maps = []
        has_map_all = has_any_map = False
        for i, tok in enumerate(out_cmd[:-1]):
            if str(tok).lower() != "-map":
                continue
            has_any_map = True
            spec = str(out_cmd[i + 1]).strip().rstrip("?")
            low = spec.lower()
            if low == "0":
                has_map_all = True
            elif low == "0:v":
                if len(video_indices) > 1:
                    return cmd, None
                video_maps.append((i + 1, "0:V:0"))
            elif low.startswith("0:v:"):
                index = low.removeprefix("0:v:")
                if not index.isdecimal():
                    return cmd, None
                video_maps.append((i + 1, "0:V:0" if index == "0" else spec))
            elif spec.startswith("0:") and spec[2:] in video_indices:
                video_maps.append((i + 1, spec))
            elif not video_indices and spec == "0:0":
                # Without a probe, 0:0 may instead be audio. A typed video
                # map is more informative than the default index guess.
                fallback_numeric_maps.append((i + 1, "0:V:0"))
        video_maps = video_maps or fallback_numeric_maps

        # One overlay output cannot be mapped twice. Leave complex multi-video
        # selections untouched instead of changing their tracks or failing.
        if len(video_maps) > 1 or (video_maps and has_map_all):
            return cmd, None

        scale_frac = max(0.05, min(0.40, float(cfg.get("scale_pct", 14)) / 100.0))
        coords = _OVERLAY_COORDS[pos]
        v_in = f"[{video_maps[0][1]}]" if video_maps else "[0:V:0]"
        if existing_vf:
            fc = (
                f"{v_in}{existing_vf}[vbase];"
                f"[{image_index}:v][vbase]scale2ref=w=main_w*{scale_frac:.2f}:h=-1[wmr][vref];"
                f"[wmr]format=rgba,colorchannelmixer=aa={opacity:.2f}[wm];"
                f"[vref][wm]overlay={coords}:format=auto[vout]"
            )
        else:
            fc = (
                f"[{image_index}:v]{v_in}scale2ref=w=main_w*{scale_frac:.2f}:h=-1[wmr][vref];"
                f"[wmr]format=rgba,colorchannelmixer=aa={opacity:.2f}[wm];"
                f"[vref][wm]overlay={coords}:format=auto[vout]"
            )

        from bot.workers.encoders.encode import _find_ffmpeg_output_pos

        insert_pos = max(input_end + 2, _find_ffmpeg_output_pos(out_cmd))
        if video_maps:
            out_cmd[video_maps[0][0]] = "[vout]"
        else:
            if has_map_all:
                map_inject = ["-map", "-0:v", "-map", "[vout]"]
            elif not has_any_map:
                map_inject = ["-map", "[vout]", "-map", "0:a?", "-map", "0:s?"]
            else:
                map_inject = ["-map", "[vout]"]
            out_cmd[insert_pos:insert_pos] = map_inject
        out_cmd[input_end + 2:input_end + 2] = ["-filter_complex", fc]
        return out_cmd, f"Image ({pos}, {int(round(opacity * 100))}%)"

    # Text watermark via drawtext
    raw_txt = str(cfg.get("text") or "").strip()
    txt = _escape_drawtext(raw_txt)
    if not txt:
        return cmd, None
    dx, dy = _DRAWTEXT_COORDS[pos]
    font_p = _find_font_file(raw_txt)
    font_part = f"fontfile='{_escape_drawtext(font_p)}':" if font_p else ""
    dt_filter = (
        f"drawtext={font_part}text='{txt}':expansion=none:x={dx}:y={dy}:"
        f"fontsize=max(18\\,h/34):fontcolor=white@{opacity:.2f}:"
        f"shadowcolor=black@{min(0.85, opacity + 0.25):.2f}:shadowx=2:shadowy=2"
    )
    if any(str(t).lower() in ("-filter_complex", "-lavfi") for t in out_cmd):
        from bot.utils.video_filters import inject_vf_filter

        indices = [
            str(st["index"]) for st in (profile or {}).get("video_streams", [])
            if isinstance(st, dict) and str(st.get("index", "")).isascii()
            and str(st.get("index", "")).isdigit()
            and not (st.get("disposition") or {}).get("attached_pic")
        ]
        spliced = list(inject_vf_filter(
            out_cmd, dt_filter, before_scale=False, video_stream_indices=indices or None,
        ))
        if spliced == out_cmd:
            return cmd, None
        return spliced, f"Text '{cfg.get('text')}' ({pos})"
    if vf_idx is not None:
        out_cmd[vf_idx + 1] = f"{out_cmd[vf_idx + 1]},{dt_filter}"
    else:
        from bot.workers.encoders.encode import _find_ffmpeg_output_pos

        insert_pos = max(1, _find_ffmpeg_output_pos(out_cmd))
        out_cmd.insert(insert_pos, "-vf")
        out_cmd.insert(insert_pos + 1, dt_filter)
    return out_cmd, f"Text '{cfg.get('text')}' ({pos})"
