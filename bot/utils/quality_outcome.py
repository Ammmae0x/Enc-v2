"""Final comparison warnings for the artifact that will actually be delivered.

No encoding, retry, quality threshold, memory admission or queue policy changes.
"""
from __future__ import annotations


def _bounded_number(value, low, high):
    if type(value) in (int, float) and low <= value <= high:
        return float(value)
    return None


def finalize_quality_warning(info, policies):
    """Project the retained output's final measured SSIM against enabled checks.

    Keep the exact stricter active threshold, even when retries are disabled,
    skipped, exhausted, or a distinct minimum-SSIM guard is turned off.
    """
    score = _bounded_number(info.get("ssim"), -1.0, 1.0)
    thresholds = []
    for enabled, key in (("auto_quality_check", "quality_ssim_threshold"),
                         ("quality_guard_enabled", "min_ssim_threshold")):
        if policies.get(enabled):
            threshold = _bounded_number(policies.get(key, 0.93), 0.0, 1.0)
            if threshold is not None:
                thresholds.append(threshold)
    if score is None or not thresholds:
        info.pop("quality_below_threshold", None)
        info.pop("quality_warning_threshold", None)
        return
    threshold = max(thresholds)
    info["quality_below_threshold"] = score < threshold
    info["quality_warning_threshold"] = threshold


def clear_discarded_quality(info):
    """Do not attach a discarded encoded candidate's evidence to its replacement."""
    for key in ("ssim", "psnr", "ssim_windows", "quality_below_threshold",
                "quality_warning_threshold", "quality_retry", "quality_guard_attempted",
                "quality_attempts", "quality_retry_skipped", "retry_last_crf",
                "retry_old_crf", "retry_old_ssim", "retry_new_crf", "retry_new_ssim"):
        info.pop(key, None)


def low_ssim_warning(info, policies=None):
    """Return a compact, truthful warning; legacy records may lack the threshold."""
    if info.get("quality_below_threshold") is not True:
        return None
    score = _bounded_number(info.get("ssim"), -1.0, 1.0)
    threshold = _bounded_number(info.get("quality_warning_threshold"), 0.0, 1.0)
    if score is not None and threshold is not None and score >= threshold:
        return None
    if threshold is None and policies:
        # Historical quality_below_threshold was written by the minimum guard.
        threshold = _bounded_number(policies.get("min_ssim_threshold", 0.93), 0.0, 1.0)
    if score is not None and threshold is not None and score < threshold:
        return f"⚠️ Low SSIM ({score:g} < {threshold:g})" if f"{score:g}" != f"{threshold:g}" else "⚠️ Low SSIM (below threshold)"
    if score is None and threshold is not None:
        return f"⚠️ Low SSIM (< {threshold:g})"
    return "⚠️ Low SSIM"
