"""Compact bounded history storyboard strip generator and smart auto-tagger (opt-in)."""

from __future__ import annotations

import hashlib
import io
import math
import re
import threading
import time
from collections import OrderedDict
from contextlib import closing
from itertools import islice
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

from bot.utils import local_db_utils

MAX_CACHE_ITEMS = 32
MAX_CACHE_BYTES = 4 * 1024 * 1024  # 4 MiB RAM cap for storyboard strips
MAX_TAGS_PER_ITEM = 12
TAG_RE = re.compile(r"^#?[a-z0-9][a-z0-9_-]{0,23}$")
TAGS_STORE_KEY = "history_manual_tags"

_lock = threading.RLock()
_commit_lock = threading.Lock()
# Fixed stripes coalesce identical cache misses without retaining a lock per ID.
_render_locks = tuple(threading.Lock() for _ in range(8))
# Payload, insertion timestamp, and whether it is a generated fallback.
_strips: OrderedDict[str, tuple[bytes, float, bool]] = OrderedDict()
_manual_tags: dict[str, list[str]] = {}
_loaded = False


def is_enabled(state: Any = None) -> bool:
    if state is None:
        from bot.config import _bot, conf

        # Live settings are stored on _bot. Only fall back to the startup
        # configuration until the runtime flag has been initialized.
        return bool(getattr(_bot, "storyboard_enabled", getattr(conf, "storyboard_enabled", False)))
    return bool(getattr(state, "storyboard_enabled", False))


def _ensure_loaded_locked() -> bool:
    global _loaded
    if _loaded:
        return True
    try:
        from bot.utils.media_report_store import read_media_store

        configured, raw = read_media_store(TAGS_STORE_KEY, None)
        if not configured:
            # In-memory-only mode; retry hydration if a backend appears later.
            return True
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("Invalid stored media collection")
        if isinstance(raw, dict):
            for k, v in islice(raw.items(), 500):
                if isinstance(k, str) and isinstance(v, list):
                    _manual_tags[k] = [str(t) for t in v[:MAX_TAGS_PER_ITEM]]
        _loaded = True
        return True
    except Exception as exc:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).debug("Failed to load storyboard manual tags: %s", exc)
        return False


def reset_memory(*, clear_loaded: bool = True) -> None:
    global _loaded
    with _lock:
        _strips.clear()
        _manual_tags.clear()
        if clear_loaded:
            _loaded = False


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def compute_auto_tags(record: dict[str, Any]) -> list[str]:
    """Derive deterministic smart tags from a history record."""
    if not isinstance(record, dict):
        return []
    tags: list[str] = []
    saved = _finite_number(record.get("saved_pct"))
    if saved is None:
        in_b = _finite_number(record.get("input_bytes"))
        out_b = _finite_number(record.get("output_bytes"))
        if in_b is not None and out_b is not None and in_b > 0 and out_b > 0:
            saved = ((in_b - out_b) / in_b) * 100.0
    if isinstance(saved, (int, float)) and saved >= 50.0:
        tags.append("#huge-saving")
    if record.get("hdr") or record.get("is_hdr") or str(record.get("category") or "").lower() == "hdr_10bit":
        tags.append("#hdr")
    height = _finite_number(record.get("height"))
    if isinstance(height, (int, float)) and height >= 1800:
        tags.append("#4k")
    media_s = _finite_number(record.get("media_seconds"))
    enc_s = _finite_number(record.get("encode_seconds"))
    if media_s is not None and enc_s is not None and media_s > 0 and enc_s > 0 and (enc_s / media_s) >= 2.0:
        tags.append("#slow")
    if record.get("remuxed"):
        tags.append("#remuxed")
    if record.get("adaptive_mode") in ("auto", "recommend") or record.get("adaptive_decision"):
        tags.append("#adaptive")
    return tags


def normalize_tag(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s or not TAG_RE.fullmatch(s):
        raise ValueError("Invalid tag (use letters, digits, '-' or '_', max 24 chars)")
    return s if s.startswith("#") else f"#{s}"


def set_manual_tags(history_id: str, tags: list[str]) -> list[str]:
    hid = str(history_id or "").strip()
    if not hid or len(hid) > 64:
        raise ValueError("Invalid history_id")
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        raise ValueError("tags must be a list of strings")
    cleaned = list(dict.fromkeys(normalize_tag(t) for t in tags))[:MAX_TAGS_PER_ITEM]
    with _commit_lock:
        with _lock:
            if not _ensure_loaded_locked():
                raise RuntimeError("Tag storage could not be loaded")
            updated = dict(_manual_tags)
            if cleaned:
                updated[hid] = cleaned
            else:
                updated.pop(hid, None)
            if len(updated) > 500:
                oldest = next(iter(updated))
                updated.pop(oldest, None)
        if local_db_utils._commit(**{TAGS_STORE_KEY: updated}) is False:
            raise RuntimeError("Tag storage unavailable")
        with _lock:
            _manual_tags.clear()
            _manual_tags.update(updated)
    return cleaned


def tags_for_record(history_id: str, record: dict[str, Any]) -> list[str]:
    auto = compute_auto_tags(record)
    with _lock:
        _ensure_loaded_locked()
        manual = list(_manual_tags.get(str(history_id or ""), ()))
    return list(dict.fromkeys([*auto, *manual]))


def compose_strip_jpeg(frames: list[Image.Image], *, tile_w: int = 160, tile_h: int = 90) -> bytes:
    """Stitch up to 8 PIL frames into a compact horizontal JPEG storyboard strip."""
    selected = frames[:8]
    if not selected:
        raise ValueError("At least one frame is required")
    with closing(Image.new("RGB", (tile_w * len(selected), tile_h), (14, 21, 35))) as sheet:
        for idx, frame in enumerate(selected):
            # Avoid a full decoded-frame copy when the caller already has RGB.
            rgb = frame if frame.mode == "RGB" else frame.convert("RGB")
            tile = None
            try:
                # Fit the complete frame without stretching its geometry.
                tile = ImageOps.contain(rgb, (tile_w, tile_h), Image.Resampling.LANCZOS)
                sheet.paste(tile, (idx * tile_w + (tile_w - tile.width) // 2, (tile_h - tile.height) // 2))
            finally:
                if tile is not None and tile is not rgb and tile is not frame:
                    tile.close()
                if rgb is not frame:
                    rgb.close()
        with io.BytesIO() as buf:
            sheet.save(buf, format="JPEG", quality=72, optimize=True)
            return buf.getvalue()


def generate_placeholder_strip(seed: str, *, tiles: int = 6, tile_w: int = 160, tile_h: int = 90) -> bytes:
    """Render a labelled fallback, not a timeline of measured video frames."""
    digest = hashlib.sha256(seed.encode("utf-8", errors="replace")).digest()
    frames: list[Image.Image] = []
    try:
        font = ImageFont.load_default(size=max(10, min(16, tile_w // 10, tile_h // 4)))
    except TypeError:  # Pillow 10.0 uses the fixed-size bundled font.
        font = ImageFont.load_default()
    try:
        for idx in range(max(2, min(8, tiles))):
            r = 16 + (digest[(idx * 3) % len(digest)] % 90)
            g = 24 + (digest[(idx * 3 + 1) % len(digest)] % 110)
            b = 42 + (digest[(idx * 3 + 2) % len(digest)] % 130)
            im = Image.new("RGB", (tile_w, tile_h), (r, g, b))
            frames.append(im)
            draw = ImageDraw.Draw(im)
            # A generated tile is not footage or evidence of sampled positions.
            # Put the missing-data message in the image itself, even if the
            # caller shows only the JPEG and no surrounding explanatory UI.
            draw.rectangle([0, tile_h // 3, tile_w - 1, tile_h * 2 // 3], fill=(10, 15, 25))
            draw.text((tile_w // 2, tile_h // 2), "No cached frame", font=font, anchor="mm", fill=(226, 232, 240))
        return compose_strip_jpeg(frames, tile_w=tile_w, tile_h=tile_h)
    finally:
        for frame in frames:
            frame.close()


def _cache_limits() -> tuple[int, int]:
    try:
        from bot.utils.telemetry import is_low_ram_container

        if is_low_ram_container():
            return min(MAX_CACHE_BYTES, 1 * 1024 * 1024), min(MAX_CACHE_ITEMS, 16)
    except Exception:
        pass
    return MAX_CACHE_BYTES, MAX_CACHE_ITEMS


def cache_strip(history_id: str, jpeg_bytes: bytes) -> bool:
    return _cache_strip(history_id, jpeg_bytes, placeholder=False)


def _cache_strip(history_id: str, jpeg_bytes: bytes, *, placeholder: bool) -> bool:
    hid = str(history_id or "").strip()
    max_bytes, max_items = _cache_limits()
    if (
        not hid
        or not isinstance(jpeg_bytes, (bytes, bytearray))
        or len(jpeg_bytes) < 4
        or len(jpeg_bytes) > max_bytes
        or not bytes(jpeg_bytes[:2]) == b"\xff\xd8"
    ):
        return False
    payload = bytes(jpeg_bytes)
    with _lock:
        _strips[hid] = (payload, time.time(), placeholder)
        _strips.move_to_end(hid)
        total = sum(len(v[0]) for v in _strips.values())
        while len(_strips) > max_items or total > max_bytes:
            # A generated fallback must not push out a useful supplied strip
            # just because someone browses uncached rows. Prefer the oldest
            # fallback (possibly the new one), then preserve ordinary LRU
            # among supplied entries if the actual budget requires eviction.
            victim = next((key for key, entry in _strips.items() if entry[2]), None)
            if victim is None:
                victim = next(iter(_strips))
            total -= len(_strips.pop(victim)[0])
        return hid in _strips


def get_cached_strip(history_id: str) -> bytes | None:
    with _lock:
        entry = _strips.get(str(history_id or "").strip())
        if entry is None:
            return None
        _strips.move_to_end(str(history_id).strip())
        return entry[0]


def get_or_render_strip(history_id: str, *, is_known) -> bytes:
    """Reuse an existing strip; render a cacheable missing strip only once."""
    cached = get_cached_strip(history_id)
    if cached is not None:
        return cached
    with _render_locks[hash(history_id) % len(_render_locks)]:
        cached = get_cached_strip(history_id)
        if cached is not None:
            return cached
        known = is_known(history_id)
        jpeg = generate_placeholder_strip(history_id)
        if known:
            # A real strip may have appeared during placeholder generation.
            with _lock:
                cached = get_cached_strip(history_id)
                if cached is not None:
                    return cached
                _cache_strip(history_id, jpeg, placeholder=True)
        return jpeg


def tag_summary(records: list[dict[str, Any]]) -> dict[str, int]:
    from bot.web.media import history_id as _compute_history_id

    counts: dict[str, int] = {}
    manual_snapshot: dict[str, tuple[str, ...]] | None = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if manual_snapshot is None:
            # Hydrate once and count against one coherent set of manual tags.
            # Do not hold the storage lock during record parsing and counting.
            with _lock:
                _ensure_loaded_locked()
                manual_snapshot = {key: tuple(tags) for key, tags in _manual_tags.items()}
        # Automatic tags use only the record's measurements. Synthesize a
        # legacy history ID only if there are manual tags to look up.
        manual = ()
        if manual_snapshot:
            hid = str(rec.get("history_id") or "").strip()
            if not hid:
                hid = str(_compute_history_id(rec) or "")
            manual = manual_snapshot.get(hid, ())
        auto = compute_auto_tags(rec)
        for tag in dict.fromkeys([*auto, *manual]):
            counts[tag] = counts.get(tag, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
