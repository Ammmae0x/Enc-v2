"""Offline evidence gate for AV1 research; never admits a production codec.

Inputs must be independently qualified against the source timestamp witness.
This module intentionally supports only exact four-second integer 24/30fps
CFR study samples; VFR/unknown cadence remains unqualified for quality gates.
"""
from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Mapping, Sequence

METRICS = ("vmaf", "float_ssim", "psnr_y")
MAX_WEAK_VMAF_LOSS = 2.0


@dataclass(frozen=True)
class SampleEvidence:
    offset: int
    source_pts: tuple[Decimal, ...]
    reference_pts_ok: bool
    candidate_pts_ok: bool
    reference_metrics: tuple[Mapping[str, float], ...]
    candidate_metrics: tuple[Mapping[str, float], ...]
    reference_bytes: int
    candidate_bytes: int
    reference_encode_seconds: float
    candidate_encode_seconds: float


def evaluate_sample(sample: SampleEvidence, fps: int) -> dict:
    if (
        type(fps) is not int or fps not in (24, 30)
        or type(sample.offset) is not int or sample.offset < 0
        or sample.reference_pts_ok is not True or sample.candidate_pts_ok is not True
        or len(sample.source_pts) != 4 * fps
        or len(sample.reference_metrics) != len(sample.source_pts)
        or len(sample.candidate_metrics) != len(sample.source_pts)
        or type(sample.reference_bytes) is not int or sample.reference_bytes <= 0
        or type(sample.candidate_bytes) is not int or sample.candidate_bytes <= 0
        or type(sample.reference_encode_seconds) not in (int, float)
        or type(sample.candidate_encode_seconds) not in (int, float)
        or not math.isfinite(sample.reference_encode_seconds)
        or not math.isfinite(sample.candidate_encode_seconds)
        or min(sample.reference_encode_seconds, sample.candidate_encode_seconds) <= 0
    ):
        raise ValueError("incomplete or unqualified sample evidence")
    # Allow source timestamp representation error <= 1ms, never a missing frame.
    # Exact output qualification remains a separate mandatory check.
    for i, p in enumerate(sample.source_pts):
        if not isinstance(p, Decimal) or not p.is_finite() or abs(p - Decimal(i) / Decimal(fps)) > Decimal(".001"):
            raise ValueError("non-CFR or unqualified sample cadence")
    if sample.source_pts[0] != 0:
        raise ValueError("source witness not normalized")
    deltas = {k: [] for k in METRICS}
    for reference, candidate in zip(sample.reference_metrics, sample.candidate_metrics):
        for k in METRICS:
            a, b = reference.get(k), candidate.get(k)
            if (
                type(a) not in (int, float) or type(b) not in (int, float)
                or not math.isfinite(a) or not math.isfinite(b)
            ):
                raise ValueError("missing or non-finite sample metric")
            deltas[k].append(b - a)
    weak = sum(v < -MAX_WEAK_VMAF_LOSS for v in deltas["vmaf"])
    worst = {
        k: min(sum(v[i:i + fps]) / fps for i in range(0, len(v), fps))
        for k, v in deltas.items()
    }
    return {
        "offset": sample.offset,
        "weak_frames": weak,
        "worst_second_delta": worst,
        "reference_bytes": sample.reference_bytes,
        "candidate_bytes": sample.candidate_bytes,
        "sample_bytes_grew": sample.candidate_bytes > sample.reference_bytes,
        "quality_thresholds_passed": weak == 0 and all(v >= 0 for v in worst.values()),
    }


def summarize(expected_offsets: Sequence[int], samples: Sequence[SampleEvidence],
              fps: int) -> dict:
    if (
        not expected_offsets or len(expected_offsets) > 5
        or any(type(offset) is not int or offset < 0 for offset in expected_offsets)
    ):
        raise ValueError("unqualified sample plan")
    expected = set(expected_offsets)
    if len(expected) != len(expected_offsets):
        raise ValueError("duplicate planned offset")
    seen = set()
    findings = []
    for sample in samples:
        if sample.offset not in expected or sample.offset in seen:
            raise ValueError("unexpected or duplicate sample evidence")
        seen.add(sample.offset)
        finding = evaluate_sample(sample,fps)
        findings.append(finding)
        if not finding["quality_thresholds_passed"]:
            return {"status": "rejected", "reason": "local_quality_threshold", "findings": findings}
    if seen != expected:
        return {"status": "inconclusive", "reason": "missing_samples", "findings": findings}
    ref_bytes = sum(s.reference_bytes for s in samples)
    candidate_bytes = sum(s.candidate_bytes for s in samples)
    ref_seconds = sum(s.reference_encode_seconds for s in samples)
    candidate_seconds = sum(s.candidate_encode_seconds for s in samples)
    if not math.isfinite(ref_seconds) or not math.isfinite(candidate_seconds):
        raise ValueError("non-finite aggregate sample time")
    # Sample windows may overlap; they are not independent coverage. Keep
    # aggregate byte/time comparison, but expose local growth and redundancy.
    sampled_seconds = 4 * len(seen)
    coverage_seconds = len({second for offset in seen for second in range(offset, offset + 4)})
    report = {
        "sampled_seconds": sampled_seconds,
        "unique_coverage_seconds": coverage_seconds,
        "overlap_seconds": sampled_seconds - coverage_seconds,
        "local_size_growth_offsets": sorted(f["offset"] for f in findings if f["sample_bytes_grew"]),
        "reference_bytes": ref_bytes,
        "candidate_bytes": candidate_bytes,
        "reference_encode_seconds": ref_seconds,
        "candidate_encode_seconds": candidate_seconds,
        "findings": findings,
    }
    if candidate_bytes > ref_bytes:
        return {"status": "rejected", "reason": "sample_bytes", **report}
    if candidate_seconds >= ref_seconds:
        return {"status": "rejected", "reason": "sample_encode_time", **report}
    # This is an illustrative encode-only projection using aggregate sample
    # speed. It excludes probes/quality checks, overlapping-window bias and
    # full-run speed variation. It is not an admission or elapsed-time claim.
    projected = (ref_seconds + candidate_seconds) * sampled_seconds / (ref_seconds - candidate_seconds)
    report["optimistic_encode_only_break_even_seconds"] = (
        round(projected, 3) if math.isfinite(projected) else None
    )
    return {"status": "sampled_thresholds_passed_not_admitted", **report}
