"""Multi-resolution ladder helpers (`/ladder 1080p,720p,480p`) for single-download sequential rung encoding."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
from collections.abc import Awaitable, Callable, Collection
from typing import Any

from bot import LOGS
from bot.utils.os_utils import s_remove
from bot.utils.video_filters import _split_top_level_commas, inject_vf_filter
from bot.workers.encoders.encode_fallback import _split_top_level_semicolons

_HEIGHT_TOKEN_RE = re.compile(r"^(\d{3,4})p?$", re.IGNORECASE)
_SCALE_SEG_RE = re.compile(r"^scale(?:=|:|$)", re.IGNORECASE)
_TYPED_VIDEO_PAD_RE = re.compile(r"\[0:[vV](?::\d+)?\]")
_SIMPLE_VIDEO_FILTER_RE = re.compile(r"(?:-vf|-filter:v)(?::\d+)?")


def _is_resolution_scale_segment(seg: str) -> bool:
    s = seg.strip()
    if not _SCALE_SEG_RE.match(s):
        return False
    low = s.lower()
    # Preserve SAR normalization filters like scale=trunc(iw*sar/2)*2:ih
    if "iw*sar" in low or "ih*sar" in low or "sar*" in low:
        return False
    return True


_NON_VIDEO_SOURCE_RE = re.compile(
    r"^\s*(?:a?movie|anullsrc|aevalsrc|sine|anoisesrc|color|nullsrc|testsrc|smptebars|rgbtestsrc|lavfi)\b",
    re.IGNORECASE,
)
_AUDIO_FILTER_MARKERS = (
    "aresample", "loudnorm", "aformat", "amix", "amerge", "pan=", "atempo",
    "volume=", "dynaudnorm", "acompressor", "anull", "apad", "asplit", "channelmap",
)


def _scale_video_graph(
    graph,
    scale_expr,
    mapped,
    *,
    video_stream_indices: Any | None = None,
):
    """Follow the main video through scale2ref and overlays, leaving side inputs intact."""
    chains = _split_top_level_semicolons(graph)
    pads = set()
    if video_stream_indices is not None:
        for idx in video_stream_indices:
            if not isinstance(idx, bool):
                pads.add(f"[0:{int(idx)}]")
    else:
        pads.add("[0:0]")
    label = r"(?<!\\)\[[^\[\]\\]+\]"
    active = None
    for i, chain in enumerate(chains):
        inputs = re.match(rf"^(?:\s*{label})*", chain).group()
        outputs = re.search(rf"(?:\s*{label})*\s*$", chain).group()
        core = chain[len(inputs):len(chain) - len(outputs)]
        sources = re.findall(label, inputs)
        targets = re.findall(label, outputs)
        low_core = core.lower()
        if not sources:
            if _NON_VIDEO_SOURCE_RE.match(core) or any(ak in low_core for ak in _AUDIO_FILTER_MARKERS):
                continue
        elif not (pads.intersection(sources) or any(_TYPED_VIDEO_PAD_RE.fullmatch(pad) for pad in sources)):
            if not (
                video_stream_indices is None
                and re.fullmatch(r"\[0:\d+\]", sources[-1])
                and ("scale2ref" in low_core or len(sources) == 1)
                and not any(ak in low_core for ak in _AUDIO_FILTER_MARKERS)
            ):
                continue
        elif any(ak in low_core for ak in _AUDIO_FILTER_MARKERS) and "overlay" not in low_core and "scale" not in low_core:
            continue
        if "scale2ref" in low_core and len(targets) > 1:
            pads.add(targets[-1])
            continue
        pads.update(targets)
        active = (i, inputs, outputs)
        if mapped.intersection(targets):
            break
    if active is None:
        return graph
    i, inputs, outputs = active
    core = chains[i][len(inputs):len(chains[i]) - len(outputs)]
    parts = _split_top_level_commas(core)
    scales = [j for j, part in enumerate(parts) if _is_resolution_scale_segment(part)]
    if scales:
        parts[scales[-1]] = scale_expr
    else:
        parts.append(scale_expr)
    chains[i] = inputs + ",".join(parts) + outputs
    return ";".join(chains)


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


def _even_height(h: int) -> int:
    val = int(h or 0)
    if val < 2:
        return val
    return val - (val % 2)


def filter_ladder_rungs(requested: list[int], src_height: int) -> list[int]:
    """Drop rungs strictly above `src_height` (never upscale); fallback to even `[src_height]` if all exceed."""
    unique_desc = sorted({_even_height(int(h)) for h in requested if int(h) >= 2}, reverse=True)
    src_h = _even_height(int(src_height or 0))
    if not unique_desc:
        return [src_h] if src_h >= 2 else []
    if src_h < 2:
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
    video_stream_indices: Any | None = None,
) -> Any:
    """Adjust `-vf` to `scale=-2:<target_height>` (replacing existing scale or injecting cleanly)."""
    from bot.workers.encoders.encode import _cmd_tokens, _find_ffmpeg_output_pos

    h = max(2, _even_height(int(target_height)))
    scale_expr = f"scale=-2:{h}"
    is_list = isinstance(cmd, (list, tuple))
    tokens = list(_cmd_tokens(cmd))
    if not tokens:
        return cmd

    vf_indices = []
    fc_idx = None
    for idx, tok in enumerate(tokens):
        low = str(tok).strip().lower()
        if _SIMPLE_VIDEO_FILTER_RE.fullmatch(low) and idx + 1 < len(tokens):
            vf_indices.append(idx)
        elif low in ("-filter_complex", "-lavfi") and idx + 1 < len(tokens) and fc_idx is None:
            fc_idx = idx

    if vf_indices:
        for vf_idx in vf_indices:
            parts = _split_top_level_commas(str(tokens[vf_idx + 1]))
            replaced = False
            new_parts: list[str] = []
            for seg in parts:
                if _is_resolution_scale_segment(seg):
                    if not replaced:
                        new_parts.append(scale_expr)
                        replaced = True
                else:
                    new_parts.append(seg)
            if not replaced:
                new_parts.append(scale_expr)
            tokens[vf_idx + 1] = ",".join(new_parts)
    elif fc_idx is not None:
        mapped = {tokens[i + 1] for i, token in enumerate(tokens[:-1]) if token == "-map"}
        tokens[fc_idx + 1] = _scale_video_graph(
            tokens[fc_idx + 1],
            scale_expr,
            mapped,
            video_stream_indices=video_stream_indices,
        )
    else:
        tokens = list(
            inject_vf_filter(
                tokens,
                scale_expr,
                before_scale=False,
                video_stream_indices=video_stream_indices,
            )
        )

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


def ladder_delivery_status(stage: Any) -> str:
    """Use each destination's retry flag; the stage itself has no such flag."""
    if stage.overall_status == "SUCCESS":
        return "ok"
    telegram = stage.telegram
    if telegram is not None and telegram.state == "CANCELLED":
        return "cancelled"
    if any(result is not None and result.retryable for result in (telegram, stage.turbo)):
        return "upload_retryable"
    return "upload_partial" if stage.overall_success else "upload_failed"


def _output_size(path: str) -> int | None:
    try:
        return os.path.getsize(path) or None
    except OSError:
        return None


async def run_ladder_job(
    *,
    dl_path: str,
    requested_rungs: list[int],
    src_height: int,
    base_cmd: Any,
    base_out: str,
    base_caption: str | None,
    encode_fn: Callable[[Any, str, int], Awaitable[str]],
    deliver_fn: Callable[[str, str, int], Awaitable[bool | str]],
    checkpoint_fn: Callable[[list[int], int, dict[int, int]], Any] | None = None,
    completed_rungs: list[int] | set[int] | None = None,
    completed_rung_bytes: dict[int | str, int] | None = None,
    video_stream_indices: Collection[int] | None = None,
    parse_mode: Any = None,
    caption_fn: Callable[[str, int], Awaitable[str | tuple[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Execute a multi-resolution ladder job sequentially over a single downloaded source.

    `encode_fn(rung_cmd, rung_out, height)` returns `"ok"`, `"cancelled"`, `"shutdown"`,
    `"failed"`, or `"preflight_stopped"` when admission already handled retry/failure.
    `deliver_fn(rung_out, rung_caption, height)` may return `True`, `False`, or a status string
    (`"ok"`, `"shutdown"`, `"cancelled"`, `"upload_retryable"`, `"upload_failed"`).
    """
    effective_rungs = filter_ladder_rungs(requested_rungs, src_height)
    completed: set[int] = {int(h) for h in (completed_rungs or []) if int(h) > 0}
    delivered_rungs: list[int] = []
    saved_sizes = completed_rung_bytes if isinstance(completed_rung_bytes, dict) else {}
    rung_bytes = {}
    for height in completed:
        size = saved_sizes.get(height, saved_sizes.get(str(height)))
        if type(size) is int and size > 0:
            rung_bytes[height] = size

    for idx, rung_h in enumerate(effective_rungs):
        if rung_h in completed:
            LOGS.info(f"[ladder] Skipping already-completed rung {rung_h}p (checkpoint resume)")
            continue
        rung_out = build_ladder_output_path(base_out, rung_h)
        rung_cmd = apply_ladder_height_to_cmd(
            base_cmd, rung_h, old_out=base_out, new_out=rung_out,
            video_stream_indices=video_stream_indices,
        )
        try:
            outcome = await encode_fn(rung_cmd, rung_out, rung_h)
            if outcome in ("cancelled", "shutdown", "preflight_stopped"):
                return {
                    "effective_rungs": effective_rungs,
                    "completed_rungs": sorted(completed),
                    "delivered_rungs": delivered_rungs,
                    "all_done": False,
                    "status": outcome,
                }
            if outcome != "ok":
                return {
                    "effective_rungs": effective_rungs,
                    "completed_rungs": sorted(completed),
                    "delivered_rungs": delivered_rungs,
                    "all_done": False,
                    "status": "failed",
                    "failed_rung": rung_h,
                }

            rung_size = await asyncio.to_thread(_output_size, rung_out)
            eff_base_cap = await caption_fn(rung_out, rung_h) if caption_fn is not None else base_caption
            mode = parse_mode
            if isinstance(eff_base_cap, tuple):
                eff_base_cap, mode = eff_base_cap
            rung_caption = format_ladder_caption(eff_base_cap, rung_h, parse_mode=mode)
            del_res = await deliver_fn(rung_out, rung_caption, rung_h)
        finally:
            if rung_out and os.path.abspath(rung_out) != os.path.abspath(dl_path):
                await asyncio.to_thread(s_remove, rung_out)

        if del_res is not True and del_res != "ok":
            return {
                "effective_rungs": effective_rungs,
                "completed_rungs": sorted(completed),
                "delivered_rungs": delivered_rungs,
                "all_done": False,
                "status": "upload_failed",
                "delivery_status": del_res,
                "failed_rung": rung_h,
            }

        completed.add(rung_h)
        delivered_rungs.append(rung_h)
        if rung_size is not None:
            rung_bytes[rung_h] = rung_size
        if checkpoint_fn is not None:
            await asyncio.to_thread(checkpoint_fn, sorted(completed), idx, dict(rung_bytes))

    return {
        "effective_rungs": effective_rungs,
        "completed_rungs": sorted(completed),
        "delivered_rungs": delivered_rungs,
        "all_done": all(h in completed for h in effective_rungs),
        "total_output_bytes": (
            sum(rung_bytes[h] for h in effective_rungs)
            if effective_rungs and all(h in rung_bytes for h in effective_rungs)
            else None
        ),
        "status": "ok",
    }
