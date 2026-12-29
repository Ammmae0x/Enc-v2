"""Self-calibrating per-title adaptive encoding brain (opt-in: off | recommend | auto)."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Any

from bot.utils import convex_hull, history_utils, local_db_utils

MODES = ("off", "recommend", "auto")
CALIBRATION_STORE_KEY = "adaptive_calibration"
MAX_CALIBRATION_BUCKETS = 128
EWMA_ALPHA = 0.25

_lock = threading.RLock()
_calibration: dict[str, dict[str, Any]] = {}
_loaded = False


def get_mode(state: Any = None) -> str:
    from bot.utils.intel_settings import get_runtime_media_setting

    raw = str(get_runtime_media_setting("adaptive_per_title_mode", "off", state) or "off").strip().lower()
    return raw if raw in MODES else "off"


def is_enabled(state: Any = None) -> bool:
    return get_mode(state) != "off"


def _bucket_part(v: Any, fallback: str) -> str:
    s = str(v or "").strip().lower().replace("|", "_")
    return s[:24] if s else fallback


def bucket_key(
    codec: str,
    container: str,
    resolution_tier: str,
    content_class: str,
    preset: str,
) -> str:
    return "|".join(
        (
            _bucket_part(codec, "unknown"),
            _bucket_part(container, "mkv"),
            _bucket_part(resolution_tier, "unknown"),
            _bucket_part(content_class, "general"),
            _bucket_part(preset, "default"),
        )
    )


def _ensure_loaded_locked() -> bool:
    global _loaded
    if _loaded:
        return True
    try:
        from bot.utils.media_report_store import read_media_store

        configured, raw = read_media_store(CALIBRATION_STORE_KEY, None)
        if not configured:
            # In-memory-only mode; retry hydration if a backend appears later.
            return True
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("Invalid stored media collection")
        if isinstance(raw, dict):
            for k, v in islice(raw.items(), MAX_CALIBRATION_BUCKETS):
                if isinstance(k, str) and isinstance(v, dict):
                    _calibration[k] = dict(v)
        _loaded = True
        return True
    except Exception as exc:  # noqa: BLE001 - best-effort priors
        import logging
        logging.getLogger(__name__).debug("Failed to load adaptive calibration: %s", exc)
        return False


def reset_memory(*, clear_loaded: bool = True) -> None:
    """Reset in-memory calibration cache (tests/cleanup)."""
    global _loaded
    with _lock:
        _calibration.clear()
        if clear_loaded:
            _loaded = False


@dataclass(frozen=True)
class EncodeDecision:
    recommended_crf: float
    recommended_preset: str
    recommended_scale: str
    predicted_output_mb: float
    predicted_savings_pct: float
    confidence: float
    reason_summary: str
    content_class: str
    mode: str
    bucket_key: str
    complexity_score: float
    hull_points: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite_measure(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _calibration_stats(raw: Any) -> dict[str, Any] | None:
    """Normalize old calibration metrics without changing their stored data."""
    if not isinstance(raw, dict):
        return None
    count = _finite_measure(raw.get("count"))
    bias = _finite_measure(raw.get("ratio_bias"))
    mae = _finite_measure(raw.get("mae_mb"))
    mape = _finite_measure(raw.get("mape_pct"))
    ts = _finite_measure(raw.get("updated_at"))
    if count is None or count < 1 or not count.is_integer() or bias is None or bias <= 0:
        return None
    return {
        "count": int(count),
        "ratio_bias": max(0.5, min(1.8, bias)),
        "mae_mb": mae if mae is not None and mae >= 0 else None,
        "mape_pct": mape if mape is not None and mape >= 0 else None,
        "updated_at": ts if ts is not None and ts >= 0 else 0.0,
        "last_delta_mb": _finite_measure(raw.get("last_delta_mb")),
    }


def load_historical_priors(
    records: list[dict[str, Any]] | None = None, *, only_key: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Build empirical priors; a single-decision lookup aggregates only its own bucket."""
    if records is None:
        records = history_utils.history_records_snapshot()
    buckets: dict[str, dict[str, Any]] = {}
    target = only_key.split("|") if only_key is not None else None
    if target is not None and len(target) != 5:
        return {}
    for rec in records:
        # Keep adaptive estimates consistent with completed-job reporting.
        # Partial, failed and quarantined records are not measured outcomes.
        if not history_utils.is_completed_history_record(rec) or rec.get("remuxed"):
            continue
        # Reject nonmatching cheap dimensions before parsing file names or
        # numeric measurements. Use exactly the same canonical key parts as
        # the full history report, including legacy aliases and truncation.
        codec = _bucket_part(rec.get("codec"), "unknown")
        preset = _bucket_part(rec.get("preset"), "default")
        if target is not None and (codec != target[0] or preset != target[4]):
            continue
        in_b = _finite_measure(rec.get("input_bytes"))
        out_b = _finite_measure(rec.get("output_bytes"))
        if in_b is None or out_b is None or in_b <= 0 or out_b <= 0:
            continue
        ratio = max(0.05, min(2.0, out_b / in_b))
        tier = _bucket_part(convex_hull.resolution_tier(_finite_measure(rec.get("height")) or 0), "unknown")
        cls_name = _bucket_part(convex_hull.normalize_content_class(rec.get("category")), "general")
        if target is not None and (tier != target[2] or cls_name != target[3]):
            continue
        name = str(rec.get("name") or "")
        container = _bucket_part(Path(name).suffix.lstrip("."), "mkv")
        if target is not None and container != target[1]:
            continue
        key = "|".join((codec, container, tier, cls_name, preset))
        agg = buckets.setdefault(key, {"count": 0, "ratio_sum": 0.0, "crf_sum": 0.0, "crf_count": 0})
        agg["count"] += 1
        agg["ratio_sum"] += ratio
        crf = _finite_measure(rec.get("crf"))
        if crf is not None and 0 <= crf <= 51:
            agg["crf_sum"] += crf
            agg["crf_count"] += 1

    priors: dict[str, dict[str, Any]] = {}
    for key, agg in buckets.items():
        cnt = agg["count"]
        priors[key] = {
            "count": cnt,
            "avg_ratio": round(agg["ratio_sum"] / cnt, 4),
            "avg_crf": round(agg["crf_sum"] / agg["crf_count"], 2) if agg["crf_count"] else None,
        }
    return priors


def _get_calibration_entry(key: str) -> dict[str, Any] | None:
    with _lock:
        _ensure_loaded_locked()
        entry = _calibration.get(key)
        return _calibration_stats(entry)


async def probe_complexity(
    src_path: str,
    cmd_template: list[str] | None,
    out_path: str,
    duration: float,
    src_bps: float | None = None,
    *,
    slices: int = 2,
    slice_seconds: float = 4.0,
    min_free_ram_mb: int = 128,
) -> dict[str, Any]:
    """Run bounded 2–3 slice single-clip complexity probe reusing media_sampling hygiene."""
    from bot.utils.media_sampling import sample, temporary_directory
    from bot.utils.telemetry import read_container_memory

    mem = read_container_memory() or {}
    avail_b = mem.get("available_bytes")
    if isinstance(avail_b, (int, float)):
        free_mb: float | None = float(avail_b) / (1024 * 1024)
    elif isinstance(mem.get("available_mb"), (int, float)):
        free_mb = float(mem["available_mb"])
    elif isinstance(mem.get("free_bytes"), (int, float)):
        free_mb = float(mem["free_bytes"]) / (1024 * 1024)
    else:
        free_mb = None
    if free_mb is not None and free_mb < min_free_ram_mb:
        return {"probed": False, "reason": "low_ram", "complexity": 1.0, "rd_slope": 0.0}
    if not cmd_template or duration <= slice_seconds * 2 or not src_bps or src_bps <= 0:
        return {"probed": False, "reason": "ineligible", "complexity": 1.0, "rd_slope": 0.0}

    count = max(2, min(3, int(slices or 2)))
    fracs = (0.2, 0.75) if count == 2 else (0.15, 0.5, 0.82)
    length = min(float(slice_seconds), max(1.0, duration / (count + 1)))
    rates: list[float] = []
    async with temporary_directory() as tmp:
        async with asyncio.timeout(60):
            dest = Path(tmp) / ("probe" + (Path(out_path).suffix or ".mkv"))
            for frac in fracs:
                start = max(0.0, min(duration - length, duration * frac))
                rate = await sample(cmd_template, out_path, str(dest), start, length)
                if rate and rate > 0:
                    rates.append(float(rate))
    if not rates:
        return {"probed": False, "reason": "empty", "complexity": 1.0, "rd_slope": 0.0}
    avg_rate = sum(rates) / len(rates)
    ratio = avg_rate / float(src_bps)
    complexity = round(max(0.4, min(2.2, ratio * 2.0)), 3)
    spread = (max(rates) - min(rates)) / max(1.0, avg_rate)
    return {
        "probed": True,
        "slices": len(rates),
        "avg_probe_kbps": round(avg_rate / 1000.0, 1),
        "complexity": complexity,
        "rd_slope": round(spread, 3),
    }


def unmodeled_codec_reason(codec: str) -> str | None:
    """The per-title rate/quality heuristic was calibrated around H.26x CRF.

    Applying its typical CRF 22–26 recommendation to SVT-AV1 can replace
    a measured CRF 38–40 preset and invalidate its memory admission.
    """
    name = str(codec or "").strip().lower()
    if name in {"av1", "libsvtav1", "libaom-av1", "librav1e"} or name.startswith("av1_"):
        return "AV1 per-title CRF model is not calibrated; retain the selected preset."
    return None


def decide(
    *,
    name: str,
    input_bytes: int,
    duration_seconds: float,
    height: int,
    width: int = 0,
    codec: str = "libx265",
    preset: str = "",
    content_class: str = "general",
    is_hdr: bool = False,
    complexity_score: float | None = None,
    ssim_floor: float | None = None,
    records: list[dict[str, Any]] | None = None,
    mode: str | None = None,
    state: Any = None,
) -> EncodeDecision | None:
    """Produce an explainable per-title EncodeDecision. Returns None when mode is 'off'."""
    active_mode = mode if mode in MODES else get_mode(state)
    if active_mode == "off" or unmodeled_codec_reason(codec):
        return None

    cls_name = convex_hull.normalize_content_class(content_class, is_hdr=is_hdr)
    profile = convex_hull.CONTENT_PROFILES[cls_name]
    container = Path(str(name or "")).suffix.lstrip(".").lower() or "mkv"
    tier = convex_hull.resolution_tier(height)
    chosen_preset = (preset or "").strip().lower() or profile["preferred_preset"]
    chosen_codec = (codec or "").strip().lower() or profile["preferred_codec"]
    key = bucket_key(chosen_codec, container, tier, cls_name, chosen_preset)

    in_mb = max(0.01, float(input_bytes or 0) / 1_048_576.0)
    dur = max(1.0, float(duration_seconds or 1.0))
    src_kbps = (float(input_bytes or 0) * 8.0) / dur / 1000.0

    # Prior lookup (bounded snapshot, zero rebuild)
    priors = load_historical_priors(records, only_key=key)
    prior = priors.get(key)
    cal = _get_calibration_entry(key)

    comp = float(complexity_score if complexity_score is not None else 1.0)
    chosen_point, hull = convex_hull.evaluate_hull_candidates(
        src_height=int(height or 720),
        src_width=int(width or 0),
        src_kbps=src_kbps if src_kbps > 50 else None,
        codec=chosen_codec,
        content_class=cls_name,
        is_hdr=is_hdr,
        complexity=comp,
        ssim_floor=ssim_floor,
    )

    # Blend convex-hull bitrate estimate with empirical history prior & calibration factor.
    hull_mb = (chosen_point.est_kbps * 1000.0 * dur) / 8.0 / 1_048_576.0
    confidence = 0.42
    reasons: list[str] = [f"class={cls_name}", f"tier={tier}"]
    if complexity_score is not None:
        confidence += 0.20
        reasons.append(f"probe={comp:.2f}")

    if prior and prior["count"] >= 2:
        prior_mb = in_mb * prior["avg_ratio"]
        weight = min(0.65, 0.25 + 0.08 * prior["count"])
        pred_mb = (1.0 - weight) * hull_mb + weight * prior_mb
        confidence += min(0.25, 0.06 * prior["count"])
        reasons.append(f"prior_n={prior['count']}")
    else:
        pred_mb = hull_mb

    if cal and cal.get("count", 0) >= 1:
        ratio_bias = max(0.5, min(1.8, float(cal.get("ratio_bias", 1.0))))
        pred_mb *= ratio_bias
        confidence += min(0.12, 0.03 * cal["count"])
        reasons.append(f"cal={ratio_bias:.2f}x")

    pred_mb = max(0.05, round(pred_mb, 2))
    savings_pct = round(((in_mb - pred_mb) / in_mb) * 100.0, 1)
    confidence = round(max(0.2, min(0.98, confidence)), 2)

    scale_desc = "native" if chosen_point.scale == "keep" else f"downscale {chosen_point.height}p"
    reasons.append(f"crf={chosen_point.crf:g}")
    reasons.append(scale_desc)
    reasons.append(f"est_ssim={chosen_point.est_ssim:.3f}")
    if chosen_point.meets_floor:
        reasons.append("meets quality floor")
    else:
        reasons.append("held quality above floor limit")

    return EncodeDecision(
        recommended_crf=chosen_point.crf,
        recommended_preset=chosen_preset,
        recommended_scale=chosen_point.scale,
        predicted_output_mb=pred_mb,
        predicted_savings_pct=savings_pct,
        confidence=confidence,
        reason_summary="; ".join(reasons),
        content_class=cls_name,
        mode=active_mode,
        bucket_key=key,
        complexity_score=round(comp, 3),
        hull_points=[pt.to_dict() for pt in hull if pt.on_hull],
    )


def record_actual_outcome(
    decision: EncodeDecision | dict[str, Any],
    actual_output_bytes: int,
    *,
    input_bytes: int | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Log Actual vs Predicted delta and update EWMA calibration factor for the bucket."""
    d = decision.to_dict() if isinstance(decision, EncodeDecision) else dict(decision)
    key = str(d.get("bucket_key") or "unknown")
    predicted = _finite_measure(d.get("predicted_output_mb"))
    actual = _finite_measure(actual_output_bytes)
    if predicted is None or predicted <= 0 or actual is None or actual <= 0:
        raise ValueError("Calibration requires positive, finite measured sizes")
    pred_mb = max(0.01, predicted)
    actual_mb = max(0.01, actual / 1_048_576.0)
    delta_mb = round(actual_mb - pred_mb, 2)
    observed_ratio = max(0.4, min(2.2, actual_mb / pred_mb))
    abs_err_pct = round(abs(delta_mb) / actual_mb * 100.0, 1)
    if not math.isfinite(abs_err_pct):
        raise ValueError("Calibration error is not finite")

    with _lock:
        if not _ensure_loaded_locked():
            raise RuntimeError("Calibration storage could not be loaded")
        existing = _calibration_stats(_calibration.get(key))
        if existing is None or existing["mae_mb"] is None or existing["mape_pct"] is None:
            existing = {"count": 0, "ratio_bias": 1.0, "mae_mb": 0.0, "mape_pct": 0.0}
        cnt = existing["count"]
        if cnt == 0:
            new_bias = observed_ratio
            new_mae = abs(delta_mb)
            new_mape = abs_err_pct
        else:
            new_bias = (1.0 - EWMA_ALPHA) * float(existing["ratio_bias"]) + EWMA_ALPHA * observed_ratio
            new_mae = (1.0 - EWMA_ALPHA) * float(existing.get("mae_mb", 0.0)) + EWMA_ALPHA * abs(delta_mb)
            new_mape = (1.0 - EWMA_ALPHA) * float(existing.get("mape_pct", 0.0)) + EWMA_ALPHA * abs_err_pct
        updated = {
            "count": cnt + 1,
            "ratio_bias": round(max(0.5, min(1.8, new_bias)), 4),
            "mae_mb": round(new_mae, 2),
            "mape_pct": round(new_mape, 1),
            "last_delta_mb": delta_mb,
            "updated_at": round(time.time(), 1),
        }
        staged = dict(_calibration)
        staged[key] = updated
        if len(staged) > MAX_CALIBRATION_BUCKETS:
            oldest = min(staged, key=lambda k: (_calibration_stats(staged[k]) or {}).get("updated_at", 0))
            staged.pop(oldest, None)
        if persist and local_db_utils._commit(**{CALIBRATION_STORE_KEY: staged}) is False:
            # Do not publish a new in-memory calibration that was never saved.
            raise RuntimeError("Calibration storage unavailable")
        _calibration.clear()
        _calibration.update(staged)

    return {
        "bucket_key": key,
        "predicted_mb": round(pred_mb, 2),
        "actual_mb": round(actual_mb, 2),
        "delta_mb": delta_mb,
        "abs_error_pct": abs_err_pct,
        "updated_bias": updated["ratio_bias"],
        "samples": updated["count"],
    }


def calibration_snapshot() -> dict[str, Any]:
    """Return bounded summary of adaptive mode and calibration accuracy."""
    with _lock:
        _ensure_loaded_locked()
        items = [{"bucket_key": key, **stats} for key, raw in _calibration.items()
                 if (stats := _calibration_stats(raw)) is not None]
    items.sort(key=lambda r: r.get("updated_at", 0), reverse=True)
    total_samples = sum(i["count"] for i in items)
    measured = [i for i in items if i["mape_pct"] is not None]
    measured_samples = sum(i["count"] for i in measured)
    avg_mape = (
        round(sum(i["mape_pct"] * i["count"] for i in measured) / measured_samples, 1)
        if measured_samples > 0
        else None
    )
    accuracy_pct = round(max(0.0, 100.0 - avg_mape), 1) if avg_mape is not None else None
    return {
        "mode": get_mode(),
        "enabled": is_enabled(),
        "total_samples": total_samples,
        "buckets": len(items),
        "avg_error_pct": avg_mape,
        "accuracy_pct": accuracy_pct,
        "items": items[:40],
    }
