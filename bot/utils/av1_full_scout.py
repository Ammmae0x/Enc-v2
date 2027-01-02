"""Bounded aligned full-fidelity sample metrics; never production admission."""
from __future__ import annotations

import json
import math
from decimal import Decimal, localcontext

from bot.utils.av1_shared_scout import _FILTER, sample_cadence

FULL_VMAF_MODEL = "vmaf_v0.6.1"
SECONDARY_VMAF_MODEL = "vmaf_v1.0.16_3d0h"
_DUAL_VMAF_MODELS = (
    rf"version={FULL_VMAF_MODEL}\:name=vmaf|"
    rf"version={SECONDARY_VMAF_MODEL}\:name=vmaf_v1"
)
FULL_METRICS = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr")
_BANDING_METRICS = ("cambi", "cambi_source", "cambi_full_reference")
MAX_FULL_STATS_BYTES = 1024 * 1024
MAX_WEAK_FRAME_EXAMPLES = 3
_SCALE_ONLY = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos"


def full_vmaf_stats_name(*, candidate=False, original_detail=False):
    stem = "candidate" if candidate else "reference"
    return stem + ("-original-vmaf.json" if original_detail else "-vmaf.json")


def full_vmaf_argv(source, encoded, *, prefiltered=False, candidate=False, source_window_offset=None,
                   original_detail=False, banding=False, dual_model=False):
    """Use fixed local paths and a fixed stats basename inside the workspace."""
    if source_window_offset is not None and (
            type(source_window_offset) is not int or source_window_offset < 0 or prefiltered):
        raise ValueError("Unqualified direct full-fidelity window")
    if original_detail and (prefiltered or source_window_offset is not None):
        raise ValueError("Original-detail metrics require an unfiltered lossless stage")
    if banding and not original_detail:
        raise ValueError("Full-reference banding requires the original-detail target")
    model = f"'{_DUAL_VMAF_MODELS}'" if dual_model else f"version={FULL_VMAF_MODEL}"
    feature = "name=psnr|name=float_ssim"
    if banding:
        feature += r"|name=cambi\:full_ref=true"
    prefix = "" if prefiltered else (_SCALE_ONLY if original_detail else _FILTER) + ","
    stats = full_vmaf_stats_name(candidate=candidate, original_detail=original_detail)
    graph = (
        f"[0:V:0]{prefix}setpts=PTS-STARTPTS,format=yuv420p10le[r];"
        "[1:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[d];"
        f"[d][r]libvmaf=model={model}:log_fmt=json:log_path={stats}:n_threads=2:n_subsample=1:"
        f"feature='{feature}'"
    )
    argv = [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        "-threads", "1", "-protocol_whitelist", "file",
    ]
    if source_window_offset is not None:
        argv.extend(["-ss", str(source_window_offset), "-t", "4"])
    return argv + [
        "-i", str(source),
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(encoded),
        "-filter_complex_threads", "2", "-filter_complex", graph,
        "-an", "-threads", "1", "-f", "null", "-",
    ]


def _unique_stats_object(pairs):
    """Do not let a later duplicate JSON field overwrite evidence."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Ambiguous full fidelity stats")
        obj[key] = value
    return obj


def parse_full_scout_stats(text, fps, *, banding=False, dual_model=False):
    """Fail closed on missing, malformed, misordered or non-finite metrics."""
    if sample_cadence(fps) is None or not isinstance(text, str) or len(text) > MAX_FULL_STATS_BYTES:
        raise ValueError("Invalid full fidelity stats")
    payload = json.loads(text, object_pairs_hook=_unique_stats_object)
    frames = payload.get("frames") if isinstance(payload, dict) else None
    if not isinstance(frames, list) or len(frames) != 4 * fps:
        raise ValueError("Incomplete full fidelity stats")
    result = []
    for index, frame in enumerate(frames):
        if (not isinstance(frame, dict) or type(frame.get("frameNum")) is not int
                or frame["frameNum"] != index or not isinstance(frame.get("metrics"), dict)):
            raise ValueError("Misordered full fidelity stats")
        metrics = frame["metrics"]
        row = {}
        for key in FULL_METRICS + (("vmaf_v1",) if dual_model else ()):
            value = metrics.get(key)
            if type(value) not in (int, float) or abs(value) > 1_000_000 or not math.isfinite(value):
                raise ValueError("Unqualified full fidelity metric")
            # This graph uses pinned clipped libvmaf models and bounded
            # 10-bit pixel planes. libvmaf caps 10-bit PSNR at 72 dB;
            # float_ssim is dimensionless (not dB). Reject impossible values rather
            # than letting them manufacture a quality gain or loss.
            if ((key in ("vmaf", "vmaf_v1") and not 0 <= value <= 100)
                    or (key == "float_ssim" and not -1 <= value <= 1)
                    or (key.startswith("psnr_") and not 0 <= value <= 72)):
                raise ValueError("Unqualified full fidelity metric")
            row[key] = value
        if banding:
            for key in _BANDING_METRICS:
                value = metrics.get(key)
                if (type(value) not in (int, float) or not 0 <= value <= 1_000_000
                        or not math.isfinite(value)):
                    raise ValueError("Unqualified full-reference banding metric")
                row[key] = value
            # Full-reference CAMBI is max(0, distorted - source). Some
            # libvmaf versions cap each reported value independently (standalone
            # CAMBI default 1000, no model-specific cap in this graph). Enforce
            # the identity below that cap and safe inequalities at/above it.
            # Allow only six-decimal JSON rounding error, not a quality margin.
            distortion = row["cambi"]
            source = row["cambi_source"]
            full_reference = row["cambi_full_reference"]
            expected = max(0.0, distortion - source)
            rounding = 2e-6
            if (full_reference + rounding < expected
                    or full_reference > distortion + rounding
                    or (distortion < 1000 - rounding
                        and full_reference > expected + rounding)):
                raise ValueError("Inconsistent full-reference banding metric")
        result.append(row)
    return result


def _metric_deltas(reference, candidate, key):
    # libvmaf reports decimal numbers. The validated JSON numbers round-trip
    # through str(float) without binary subtraction noise for its decimal
    # precision. Keep their exact decimal differences for the decision:
    # exact -2 is not a weak frame and an exact zero block cannot be negative.
    # Convert only the finished report to its existing JSON-friendly floats.
    return [Decimal(str(b[key])) - Decimal(str(a[key]))
            for a, b in zip(reference, candidate)]


def full_scout_decision(reference_text, candidate_text, fps, *, banding=False, dual_model=False,
                        relative_banding=False):
    """Same strict five-metric/paired weak-frame criteria as offline research.

    The caller must separately verify exact source/reference/candidate PTS.
    Positive evidence is limited to these sampled frames, never the full video.
    """
    if relative_banding and not banding:
        raise ValueError("Relative banding requires original-source evidence")
    reference = parse_full_scout_stats(reference_text, fps, banding=banding, dual_model=dual_model)
    candidate = parse_full_scout_stats(candidate_text, fps, banding=banding, dual_model=dual_model)
    # Validated finite floats are at most 1e6 and round-trip decimal strings
    # extend no lower than the binary64 subnormal range. 400 digits covers
    # the full range, including summing 240 frames, without gate rounding.
    with localcontext() as ctx:
        ctx.prec = 400
        return _decimal_scout_decision(reference, candidate, fps, banding=banding,
                                       dual_model=dual_model, relative_banding=relative_banding)


def _decimal_scout_decision(reference, candidate, fps, *, banding, dual_model, relative_banding=False):
    worst = {}
    mean = {}
    negative = {}
    negative_indices = {}
    weak = 0
    weak_examples = []
    secondary_weak = 0
    secondary_examples = []
    for key in FULL_METRICS + (("vmaf_v1",) if dual_model else ()):
        deltas = _metric_deltas(reference, candidate, key)
        if not all(math.isfinite(d) for d in deltas):
            raise ValueError("Unqualified full fidelity delta")
        windows = [sum(deltas[i:i + fps]) for i in range(0, len(deltas), fps)]
        worst[key] = float(min(windows) / fps)
        mean[key] = float(sum(deltas) / len(deltas))
        negative_indices[key] = [i for i, value in enumerate(windows) if value < 0]
        negative[key] = len(negative_indices[key])
        if key in ("vmaf", "vmaf_v1"):
            # Preserve the exact rejection count. Report only the three
            # worst paired frames, ordered by loss then decoded frame index.
            losses = [(d, i) for i, d in enumerate(deltas) if d < -2]
            examples = [{"frame": i, "delta": float(d)}
                        for d, i in sorted(losses)[:MAX_WEAK_FRAME_EXAMPLES]]
            if key == "vmaf":
                weak, weak_examples = len(losses), examples
            else:
                secondary_weak, secondary_examples = len(losses), examples
    ok = weak == secondary_weak == 0 and not any(negative.values())
    report = {"status": "full_sample_passed" if ok else "rejected",
              "weak_frames": weak, "worst_second_delta": worst,
              "mean_delta": mean, "negative_second_windows": negative,
              "weak_frame_examples": weak_examples, "negative_window_indices": negative_indices}
    if dual_model:
        report["secondary_vmaf"] = {"model": SECONDARY_VMAF_MODEL, "weak_frames": secondary_weak,
                                    "weak_frame_examples": secondary_examples}
    if banding:
        # Both decoded outputs must have been measured against the same
        # native original target; do not compare unrelated source banding.
        if any(a["cambi_source"] != b["cambi_source"] for a, b in zip(reference, candidate)):
            raise ValueError("Mismatched original-source banding evidence")
        deltas = _metric_deltas(reference, candidate, "cambi_full_reference")
        windows = [sum(deltas[i:i + fps]) for i in range(0, len(deltas), fps)]
        total_delta = sum(deltas)
        max_window_delta = max(windows)
        no_ref_delta = sum(_metric_deltas(reference, candidate, "cambi")) / len(deltas)
        band_ok = total_delta <= 0 and max_window_delta <= 0
        # Keep the legacy key as the combined non-banding fidelity status.
        report["five_metric_status"] = report["status"]
        report["banding"] = {
            "status": "passed" if band_ok else "rejected",
            "mean_delta": float(total_delta / len(deltas)), "worst_second_delta": float(max_window_delta / fps),
            "positive_window_indices": [i for i, value in enumerate(windows) if value > 0],
            "no_reference_mean_delta": float(no_ref_delta),
        }
        if not band_ok:
            report["status"] = "rejected"
        if relative_banding:
            # FR CAMBI clamps both outputs to zero when each is below the
            # original's banding. A worse candidate can therefore pass FR.
            # Compare the raw estimator against the encoded x265 reference
            # too, with the same exact one-second gate and a worst-frame
            # peak guard (not an assertion of subjective visual quality).
            raw = _metric_deltas(reference, candidate, "cambi")
            raw_windows = [sum(raw[i:i + fps]) for i in range(0, len(raw), fps)]
            peak_delta = (max(Decimal(str(row["cambi"])) for row in candidate)
                          - max(Decimal(str(row["cambi"])) for row in reference))
            positive = [i for i, value in enumerate(raw_windows) if value > 0]
            relative_ok = not positive and peak_delta <= 0
            report["relative_banding"] = {
                "status": "passed" if relative_ok else "rejected",
                "mean_delta": float(sum(raw) / len(raw)),
                "worst_second_delta": float(max(raw_windows) / fps),
                "positive_window_indices": positive,
                "peak_delta": float(peak_delta),
                "peak_increased": peak_delta > 0,
            }
            if not relative_ok:
                report["status"] = "rejected"
    return report
