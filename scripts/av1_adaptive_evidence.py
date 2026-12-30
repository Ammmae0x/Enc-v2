"""Conservative offline AV1 candidate gate; never a production admission decision."""
from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Mapping, Sequence

METRICS = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr")
SAMPLE_SECONDS = 4

@dataclass(frozen=True)
class PairedEvidence:
    offset: int
    source_pts: tuple[Decimal, ...]
    reference_pts_ok: bool
    candidate_pts_ok: bool
    reference_metrics: tuple[Mapping[str, float], ...]
    candidate_metrics: tuple[Mapping[str, float], ...]
    reference_bytes: int
    candidate_bytes: int
    reference_seconds: float
    candidate_seconds: float


def _positive_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def evaluate_window(sample: PairedEvidence, fps: int):
    if (
        type(fps) is not int or fps not in (24, 30, 60)
        or type(sample.offset) is not int or sample.offset < 0
        or sample.reference_pts_ok is not True or sample.candidate_pts_ok is not True
        or len(sample.source_pts) != SAMPLE_SECONDS * fps
        or len(sample.reference_metrics) != len(sample.source_pts)
        or len(sample.candidate_metrics) != len(sample.source_pts)
        or type(sample.reference_bytes) is not int or sample.reference_bytes <= 0
        or type(sample.candidate_bytes) is not int or sample.candidate_bytes <= 0
        or not _positive_number(sample.reference_seconds)
        or not _positive_number(sample.candidate_seconds)
    ):
        raise ValueError("incomplete paired evidence")
    if sample.source_pts[0] != 0:
        raise ValueError("unnormalized source timestamps")
    for i, pts in enumerate(sample.source_pts):
        if not isinstance(pts, Decimal) or not pts.is_finite() or abs(pts - Decimal(i) / Decimal(fps)) > Decimal(".001"):
            raise ValueError("unqualified source cadence")
    d = {k: [] for k in METRICS}
    for a, b in zip(sample.reference_metrics, sample.candidate_metrics):
        for k in METRICS:
            x, y = a.get(k), b.get(k)
            if type(x) not in (int, float) or type(y) not in (int, float) or not math.isfinite(x) or not math.isfinite(y):
                raise ValueError("missing/non-finite metric")
            d[k].append(y - x)
    worst = {k: min(sum(x[i:i + fps]) / fps for i in range(0, len(x), fps)) for k, x in d.items()}
    weak = sum(x < -2.0 for x in d["vmaf"])
    return {
        "offset": sample.offset, "weak_frames": weak,
        "worst_second_delta": worst,
        "quality_ok": weak == 0 and all(v >= 0 for v in worst.values()),
        "bytes_ok": sample.candidate_bytes <= sample.reference_bytes,
        "speed_ok": sample.candidate_seconds < sample.reference_seconds,
    }


def project_candidate(
    duration: float, fps: int, expected_offsets: Sequence[int],
    samples: Sequence[PairedEvidence], total_probe_wall_seconds: float,
):
    """Reject weak, incomplete, unrepresentative, or non-amortizing evidence.

    Project with the worst observed window's encode-time difference, including
    the complete measured cost of all disposable probes and planning. This
    remains an observed projection, not a bound on unseen video. A positive
    result requires a separate independent full-video holdout.
    """
    offsets = list(expected_offsets)
    if (
        not _positive_number(duration)
        or not 3 <= len(offsets) <= 5
        or any(type(x) is not int or x < 0 or x + SAMPLE_SECONDS > duration for x in offsets)
        or len(set(offsets)) != len(offsets)
        or any(b - a < SAMPLE_SECONDS for a, b in zip(sorted(offsets), sorted(offsets)[1:]))
        or not _positive_number(total_probe_wall_seconds)
        or type(fps) is not int or fps not in (24, 30, 60)
    ):
        raise ValueError("invalid adaptive evidence plan")
    # Three distinct thirds of the picture timeline need witnesses.
    thirds = {min(2, int((x + SAMPLE_SECONDS / 2) * 3 / duration)) for x in offsets}
    if thirds != {0, 1, 2}:
        raise ValueError("sample plan does not cover all timeline thirds")
    if any(not _positive_number(s.reference_seconds) or not _positive_number(s.candidate_seconds)
           for s in samples):
        raise ValueError("invalid paired encode time")
    pair_encode_cost = sum(s.reference_seconds + s.candidate_seconds for s in samples)
    if total_probe_wall_seconds + .001 < pair_encode_cost:
        raise ValueError("total probe wall time omits encode cost")
    charged = {"total_probe_wall_seconds": total_probe_wall_seconds,
               "observed_net_time_if_rejected_seconds": -total_probe_wall_seconds}
    expected = set(offsets)
    seen = set()
    findings = []
    for s in samples:
        if s.offset not in expected or s.offset in seen:
            raise ValueError("unexpected or duplicate sample")
        seen.add(s.offset)
        result = evaluate_window(s, fps)
        findings.append(result)
        for flag, reason in (("quality_ok", "local_quality"), ("bytes_ok", "local_size"), ("speed_ok", "local_speed")):
            if not result[flag]:
                return {"status": "rejected", "reason": reason, "findings": findings, **charged}
    if seen != expected:
        return {"status": "inconclusive", "reason": "missing_samples", "findings": findings, **charged}
    minimum_observed_saving_per_second = min(
        (s.reference_seconds - s.candidate_seconds) / SAMPLE_SECONDS for s in samples
    )
    observed_projected_savings = duration * minimum_observed_saving_per_second - total_probe_wall_seconds
    report = {
        "findings": findings,
        **charged,
        "observed_projected_net_saving_seconds": observed_projected_savings,
        "minimum_observed_saving_per_video_second": minimum_observed_saving_per_second,
    }
    if observed_projected_savings <= 0:
        return {"status": "rejected", "reason": "probe_overhead", **report}
    return {"status": "holdout_required_not_admitted", **report}


def scout_psnr_reject(reference: Sequence[Mapping[str, float]],
                      candidate: Sequence[Mapping[str, float]], fps: int):
    """Cheap PSNR-only rejection; never qualify a sample before full metrics.

    FFmpeg psnr stats are rounded to 0.01 dB. Reject only a local loss
    beyond 0.05 dB; a non-rejection still needs every full witness metric.
    """
    if (type(fps) is not int or fps not in (24, 30, 60)
            or len(reference) != SAMPLE_SECONDS * fps or len(candidate) != len(reference)):
        raise ValueError("incomplete scout evidence")
    keys = ("psnr_y", "psnr_u", "psnr_v")
    deltas = {k: [] for k in keys}
    for ref, cand in zip(reference, candidate):
        for k in keys:
            x, y = ref.get(k), cand.get(k)
            if type(x) not in (int, float) or type(y) not in (int, float) or not math.isfinite(x) or not math.isfinite(y):
                raise ValueError("unqualified scout metric")
            deltas[k].append(y - x)
    worst = {k: min(sum(v[i:i + fps]) / fps for i in range(0, len(v), fps)) for k, v in deltas.items()}
    return {
        "status": "rejected" if min(worst.values()) < -0.05 else "full_evidence_required",
        "worst_second_psnr_delta": worst,
    }
