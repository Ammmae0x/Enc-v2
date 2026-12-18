"""Multi-resolution ladder helpers (`/ladder 1080p,720p,480p`) for single-download sequential rung encoding."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Awaitable, Callable
from typing import Any

from bot import LOGS
from bot.utils.os_utils import s_remove
from bot.utils.video_filters import _split_top_level_commas, inject_vf_filter

_HEIGHT_TOKEN_RE = re.compile(r"^(\d{3,4})p?$", re.IGNORECASE)
_SCALE_SEG_RE = re.compile(r"^scale(?:=|[:_]|$)", re.IGNORECASE)


def parse_ladder_heights(spec: str) -> list[int]:
    """Parse 2–4 target heights (e.g. `1080p,720p,480p` or `720,480`), deduplicated & sorted descending."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("Provide 2–4 target heights, e.g. `/ladder 1080p,720p,480p`.")
    parts = [tok.strip() for tok in re.split(r"[,\s]+", raw) if tok.strip()]
    heights: set[int] = set()
    for part in parts:
        m = _HEIGHT_TOKEN_RE.fullmatch(part)
        if not m:
            raise ValueError(f"Invalid ladder height {part!r}. Use values like 1080p, 720p, 480p.")
        val = int(m.group(1))
        if val < 144 or val > 4320:
            raise ValueError(f"Height {val}p is out of supported range (144p–4320p).")
        heights.add(val)
    ordered = sorted(heights, reverse=True)
    if len(ordered) < 2 or len(ordered) > 4:
        raise ValueError(
            f"Ladder requires between 2 and 4 unique heights, got {len(ordered)} ({ordered})."
        )
    return ordered


def filter_ladder_rungs(requested: list[int], src_height: int) -> list[int]:
    """Drop rungs strictly above `src_height` (never upscale); fallback to `[src_height]` if all exceed."""
    unique_desc = sorted({int(h) for h in requested if int(h) > 0}, reverse=True)
    if not unique_desc:
        return [int(src_height)] if int(src_height or 0) > 0 else []
    src_h = int(src_height or 0)
    if src_h <= 0:
        return unique_desc
    kept = [h for h in unique_desc if h <= src_h]
    return kept if kept else [src_h]


def build_ladder_output_path(base_out: str, height: int) -> str:
    """Append `_[<height>p]` before the file extension for a ladder rung output path."""
    stem, ext = os.path.splitext(str(base_out or "output.mkv"))
    ext = ext or ".mkv"
    return f"{stem}_[{int(height)}p]{ext}"


def format_ladder_caption(base_caption: str | None, height: int, *, parse_mode: Any = None) -> str:
    """Prepend a clear `[<height>p]` badge to a ladder rung caption without duplicating it."""
    tag = f"[{int(height)}p]"
    cap = str(base_caption or "").strip()
    if not cap:
        return tag
    if tag in cap:
        return cap
    if str(parse_mode or "").lower() == "html":
        return f"<b>{tag}</b> {cap}"
    return f"{tag} {cap}"


def apply_ladder_height_to_cmd(
    cmd: Any,
    target_height: int,
    *,
    old_out: str | None = None,
    new_out: str | None = None,
) -> Any:
    """Adjust `-vf` to `scale=-2:<target_height>` (replacing existing scale or injecting cleanly)."""
    from bot.workers.encoders.encode import _cmd_tokens, _find_ffmpeg_output_pos

    h = max(144, int(target_height))
    scale_expr = f"scale=-2:{h}"
    is_list = isinstance(cmd, (list, tuple))
    tokens = list(_cmd_tokens(cmd))
    if not tokens:
        return cmd

    vf_idx = None
    for idx, tok in enumerate(tokens):
        if str(tok).strip().lower() in ("-vf", "-filter:v") and idx + 1 < len(tokens):
            vf_idx = idx
            break

    if vf_idx is not None:
        parts = _split_top_level_commas(str(tokens[vf_idx + 1]))
        replaced = False
        new_parts: list[str] = []
        for seg in parts:
            if _SCALE_SEG_RE.match(seg.strip()):
                if not replaced:
                    new_parts.append(scale_expr)
                    replaced = True
            else:
                new_parts.append(seg)
        if not replaced:
            new_parts.append(scale_expr)
        tokens[vf_idx + 1] = ",".join(new_parts)
    else:
        tokens = list(inject_vf_filter(tokens, scale_expr, before_scale=False))

    if new_out:
        if old_out and old_out in tokens:
            tokens[tokens.index(old_out)] = new_out
        else:
            out_pos = _find_ffmpeg_output_pos(tokens)
            if out_pos is not None and 0 <= out_pos < len(tokens):
                tokens[out_pos] = new_out

    if is_list:
        return tokens
    return " ".join(shlex.quote(str(t)) for t in tokens)


async def run_ladder_job(
    *,
    dl_path: str,
    requested_rungs: list[int],
    src_height: int,
    base_cmd: Any,
    base_out: str,
    base_caption: str | None,
    encode_fn: Callable[[Any, str, int], Awaitable[str]],
    deliver_fn: Callable[[str, str, int], Awaitable[bool]],
    checkpoint_fn: Callable[[list[int], int], Any] | None = None,
    completed_rungs: list[int] | set[int] | None = None,
    parse_mode: Any = None,
) -> dict[str, Any]:
    """Execute a multi-resolution ladder job sequentially over a single downloaded source.

    `encode_fn(rung_cmd, rung_out, height)` must return `"ok"`, `"cancelled"`, `"shutdown"`, or `"failed"`.
    `deliver_fn(rung_out, rung_caption, height)` must return True on successful upload.
    """
    effective_rungs = filter_ladder_rungs(requested_rungs, src_height)
    completed: set[int] = {int(h) for h in (completed_rungs or []) if int(h) > 0}
    delivered_rungs: list[int] = []

    for idx, rung_h in enumerate(effective_rungs):
        if rung_h in completed:
            LOGS.info(f"[ladder] Skipping already-completed rung {rung_h}p (checkpoint resume)")
            continue
        rung_out = build_ladder_output_path(base_out, rung_h)
        rung_cmd = apply_ladder_height_to_cmd(
            base_cmd, rung_h, old_out=base_out, new_out=rung_out
        )
        outcome = await encode_fn(rung_cmd, rung_out, rung_h)
        if outcome in ("cancelled", "shutdown"):
            if outcome == "cancelled":
                s_remove(rung_out)
            return {
                "effective_rungs": effective_rungs,
                "completed_rungs": sorted(completed),
                "delivered_rungs": delivered_rungs,
                "all_done": False,
                "status": outcome,
            }
        if outcome != "ok":
            s_remove(rung_out)
            return {
                "effective_rungs": effective_rungs,
                "completed_rungs": sorted(completed),
                "delivered_rungs": delivered_rungs,
                "all_done": False,
                "status": "failed",
                "failed_rung": rung_h,
            }

        rung_caption = format_ladder_caption(base_caption, rung_h, parse_mode=parse_mode)
        try:
            ok_del = await deliver_fn(rung_out, rung_caption, rung_h)
        finally:
            if rung_out and os.path.abspath(rung_out) != os.path.abspath(dl_path):
                s_remove(rung_out)

        if not ok_del:
            return {
                "effective_rungs": effective_rungs,
                "completed_rungs": sorted(completed),
                "delivered_rungs": delivered_rungs,
                "all_done": False,
                "status": "upload_failed",
                "failed_rung": rung_h,
            }

        completed.add(rung_h)
        delivered_rungs.append(rung_h)
        if checkpoint_fn is not None:
            checkpoint_fn(sorted(completed), idx)

    return {
        "effective_rungs": effective_rungs,
        "completed_rungs": sorted(completed),
        "delivered_rungs": delivered_rungs,
        "all_done": all(h in completed for h in effective_rungs),
        "status": "ok",
    }
