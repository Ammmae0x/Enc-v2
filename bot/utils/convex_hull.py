"""Convex-hull resolution/bitrate selector and content-class encoding profiles."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

STANDARD_RUNGS: tuple[int, ...] = (2160, 1440, 1080, 720, 540, 480, 360)


def is_enabled(state: Any = None) -> bool:
    """Return True when adaptive per-title convex-hull mode is active on runtime `_bot` (or `conf`)."""
    from bot.utils.intel_settings import get_runtime_media_setting

    mode = str(get_runtime_media_setting("adaptive_per_title_mode", "off", state) or "off").strip().lower()
    return mode in ("recommend", "auto")

CONTENT_PROFILES: dict[str, dict[str, Any]] = {
    "anime": {
        "base_crf": 24.0,
        "crf_bias": -1.0,
        "preferred_preset": "medium",
        "preferred_codec": "libx265",
        "min_ssim_floor": 0.94,
        "min_psnr_floor": 38.0,
        "downscale_penalty": 0.012,
        "complexity_scale": 0.82,
    },
    "live_action": {
        "base_crf": 24.0,
        "crf_bias": 0.0,
        "preferred_preset": "medium",
        "preferred_codec": "libx265",
        "min_ssim_floor": 0.93,
        "min_psnr_floor": 36.5,
        "downscale_penalty": 0.008,
        "complexity_scale": 1.0,
    },
    "film_grain": {
        "base_crf": 23.0,
        "crf_bias": 1.0,
        "preferred_preset": "medium",
        "preferred_codec": "libx265",
        "min_ssim_floor": 0.92,
        "min_psnr_floor": 35.5,
        "downscale_penalty": 0.006,
        "complexity_scale": 1.28,
    },
    "screencast": {
        "base_crf": 26.0,
        "crf_bias": 1.5,
        "preferred_preset": "fast",
        "preferred_codec": "libx264",
        "min_ssim_floor": 0.96,
        "min_psnr_floor": 41.0,
        "downscale_penalty": 0.030,
        "complexity_scale": 0.45,
    },
    "hdr_10bit": {
        "base_crf": 22.5,
        "crf_bias": -1.0,
        "preferred_preset": "medium",
        "preferred_codec": "libx265",
        "min_ssim_floor": 0.945,
        "min_psnr_floor": 38.5,
        "downscale_penalty": 0.010,
        "complexity_scale": 1.12,
    },
    "sports": {
        "base_crf": 23.0,
        "crf_bias": 0.5,
        "preferred_preset": "fast",
        "preferred_codec": "libx264",
        "min_ssim_floor": 0.925,
        "min_psnr_floor": 35.5,
        "downscale_penalty": 0.009,
        "complexity_scale": 1.35,
    },
    "mobile_vertical": {
        "base_crf": 24.5,
        "crf_bias": 0.0,
        "preferred_preset": "fast",
        "preferred_codec": "libx264",
        "min_ssim_floor": 0.93,
        "min_psnr_floor": 36.0,
        "downscale_penalty": 0.012,
        "complexity_scale": 0.95,
    },
    "general": {
        "base_crf": 24.0,
        "crf_bias": 0.0,
        "preferred_preset": "medium",
        "preferred_codec": "libx265",
        "min_ssim_floor": 0.93,
        "min_psnr_floor": 36.5,
        "downscale_penalty": 0.010,
        "complexity_scale": 1.0,
    },
}

_CODEC_EFFICIENCY: dict[str, float] = {
    "av1": 0.62,
    "libsvtav1": 0.62,
    "hevc": 0.72,
    "libx265": 0.72,
    "h265": 0.72,
    "vp9": 0.78,
    "h264": 1.0,
    "libx264": 1.0,
}


def normalize_content_class(raw: Any, *, is_hdr: bool = False) -> str:
    if is_hdr:
        return "hdr_10bit"
    low = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "movie": "live_action",
        "cinema": "film_grain",
        "grain": "film_grain",
        "screen": "screencast",
        "tutorial": "screencast",
        "hdr": "hdr_10bit",
        "hdr10": "hdr_10bit",
        "hlg": "hdr_10bit",
        "pq": "hdr_10bit",
        "other": "general",
    }
    low = aliases.get(low, low)
    return low if low in CONTENT_PROFILES else "general"


def resolution_tier(height: float | None) -> str:
    h = int(height or 0)
    if h >= 1800:
        return "2160p"
    if h >= 1300:
        return "1440p"
    if h >= 900:
        return "1080p"
    if h >= 640:
        return "720p"
    if h >= 420:
        return "480p"
    return "360p" if h > 0 else "unknown"


@dataclass(frozen=True)
class HullPoint:
    height: int
    scale: str
    crf: float
    est_kbps: float
    est_ssim: float
    est_psnr: float
    meets_floor: bool
    on_hull: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_pareto_hull(points: list[HullPoint]) -> list[HullPoint]:
    """Mark non-dominated points in bitrate, SSIM and PSNR."""
    ordered = sorted(
        points, key=lambda p: (p.est_kbps, -p.est_ssim, -p.est_psnr, not p.meets_floor)
    )
    frontier: list[HullPoint] = []
    result: list[HullPoint] = []
    for pt in ordered:
        # SSIM and PSNR can disagree for measured candidates. An SSIM-only
        # frontier can discard the cheapest candidate satisfying both floors.
        # Preserve measured floor eligibility even when rounded metrics tie.
        is_hull = not any(
            prev.est_ssim >= pt.est_ssim
            and prev.est_psnr >= pt.est_psnr
            and (prev.meets_floor or not pt.meets_floor)
            for prev in frontier
        )
        if is_hull:
            frontier.append(pt)
        result.append(
            HullPoint(
                height=pt.height,
                scale=pt.scale,
                crf=pt.crf,
                est_kbps=pt.est_kbps,
                est_ssim=pt.est_ssim,
                est_psnr=pt.est_psnr,
                meets_floor=pt.meets_floor,
                on_hull=is_hull,
            )
        )
    return result


def estimate_point_quality(
    *,
    src_height: int,
    target_height: int,
    crf: float,
    complexity: float,
    codec: str,
    profile: dict[str, Any],
    src_kbps: float | None = None,
) -> tuple[float, float, float]:
    """Estimate (kbps, ssim, psnr) for a candidate rung using monotonic RD heuristics."""
    src_h = max(240, int(src_height or 720))
    tgt_h = max(240, min(src_h, int(target_height or src_h)))
    area_ratio = (tgt_h / src_h) ** 2
    codec_factor = _CODEC_EFFICIENCY.get(str(codec or "libx265").lower(), 0.78)
    comp = max(0.35, min(2.4, float(complexity or 1.0))) * float(profile["complexity_scale"])

    # Anchor bitrate around source bitrate when known, otherwise pixel-proportional baseline.
    base_pixels_kbps = (src_h / 720.0) ** 1.75 * 1600.0 * comp * codec_factor
    if src_kbps and src_kbps > 50:
        ref = min(float(src_kbps) * 0.85, base_pixels_kbps * 1.45)
        anchor = 0.55 * ref + 0.45 * base_pixels_kbps
    else:
        anchor = base_pixels_kbps

    # Standard ~6 CRF doubling rule
    crf_factor = 2.0 ** ((23.0 - float(crf)) / 6.0)
    est_kbps = max(80.0, anchor * area_ratio * crf_factor)

    # Quality decays gently with CRF and sharper with downscaling on sharp content classes.
    downscale_loss = (1.0 - (tgt_h / src_h)) * float(profile["downscale_penalty"]) * 2.2
    crf_loss = max(0.0, float(crf) - 16.0) * 0.0042 * (1.0 + 0.18 * (comp - 1.0))
    # Cap realistic SSIM range
    est_ssim = max(0.75, min(0.996, 0.992 - crf_loss - downscale_loss))
    # PSNR proxy monotonic with SSIM
    est_psnr = max(24.0, min(52.0, 20.0 + 18.0 * math.log10(max(1.01, 1.0 / max(0.002, 1.0 - est_ssim)))))
    return round(est_kbps, 1), round(est_ssim, 4), round(est_psnr, 2)


def evaluate_hull_candidates(
    *,
    src_height: int,
    src_width: int = 0,
    src_kbps: float | None = None,
    codec: str = "libx265",
    content_class: str = "general",
    is_hdr: bool = False,
    complexity: float = 1.0,
    ssim_floor: float | None = None,
    psnr_floor: float | None = None,
    candidate_heights: tuple[int, ...] | None = None,
    candidate_crfs: tuple[float, ...] | None = None,
    measured_points: list[dict[str, Any]] | None = None,
) -> tuple[HullPoint, list[HullPoint]]:
    """Build convex hull and choose the lowest-bitrate rung satisfying quality floors."""
    cls_name = normalize_content_class(content_class, is_hdr=is_hdr)
    profile = CONTENT_PROFILES[cls_name]
    min_ssim = float(ssim_floor if ssim_floor is not None else profile["min_ssim_floor"])
    min_psnr = float(psnr_floor if psnr_floor is not None else profile["min_psnr_floor"])
    src_h = max(240, int(src_height or 720))

    if measured_points:
        raw_points = [
            HullPoint(
                height=int(pt.get("height", src_h)),
                scale="keep" if int(pt.get("height", src_h)) >= src_h else f"-2:{int(pt['height'])}",
                crf=float(pt["crf"]),
                est_kbps=round(float(pt["kbps"]), 1),
                est_ssim=round(float(pt["ssim"]), 4),
                est_psnr=round(float(pt.get("psnr", min_psnr)), 2),
                meets_floor=(float(pt["ssim"]) >= min_ssim and float(pt.get("psnr", min_psnr)) >= min_psnr),
            )
            for pt in measured_points
        ]
    else:
        heights = candidate_heights or tuple(
            dict.fromkeys([src_h, *(h for h in STANDARD_RUNGS if h < src_h and h >= 480)])
        )
        # Keep candidate count compact (<= 3 heights x 3 CRFs) for clarity and determinism
        heights = tuple(sorted(set(heights), reverse=True)[:3])
        base_crf = float(profile["base_crf"]) + float(profile["crf_bias"])
        crfs = candidate_crfs or (round(base_crf - 2.0, 1), round(base_crf, 1), round(base_crf + 2.0, 1))
        raw_points = []
        for h in heights:
            scale_str = "keep" if h >= src_h else f"-2:{h}"
            for crf in crfs:
                kbps, ssim, psnr = estimate_point_quality(
                    src_height=src_h,
                    target_height=h,
                    crf=crf,
                    complexity=complexity,
                    codec=codec,
                    profile=profile,
                    src_kbps=src_kbps,
                )
                raw_points.append(
                    HullPoint(
                        height=h,
                        scale=scale_str,
                        crf=float(crf),
                        est_kbps=kbps,
                        est_ssim=ssim,
                        est_psnr=psnr,
                        meets_floor=(ssim >= min_ssim and psnr >= min_psnr),
                    )
                )

    hull = compute_pareto_hull(raw_points)
    feasible = [p for p in hull if p.on_hull and p.meets_floor]
    if feasible:
        chosen = min(feasible, key=lambda p: p.est_kbps)
    else:
        # Never crush below quality floor silently: pick highest-quality point on hull.
        chosen = max(hull, key=lambda p: (p.est_ssim, -p.est_kbps))
    return chosen, hull
