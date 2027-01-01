"""Final comparison warnings for the artifact that will actually be delivered.

No encoding, retry, quality threshold, memory admission or queue policy changes.
"""
from __future__ import annotations


def _bounded_number(value, low, high):
    if type(value) in (int, float) and low <= value <= high:
        return float(value)
    return None


_LOCAL_QUALITY_KEYS = ("quality_worst_ssim", "quality_sample_windows",
                       "quality_low_window_count", "quality_local_below_threshold")


def _summarize_windows(info, windows, threshold):
    """Preserve only bounded numeric evidence for the distinct measured spans."""
    if not isinstance(windows, (list, tuple)) or not 1 <= len(windows) <= 3:
        return
    scores, spans = [], set()
    for row in windows:
        if not isinstance(row, (tuple, list)) or len(row) != 3:
            return
        start = _bounded_number(row[0], 0, 31_536_000)
        length = _bounded_number(row[1], 0, 5)
        score = _bounded_number(row[2], 0, 1)
        if start is None or length is None or length <= 0 or score is None or (start, length) in spans:
            return
        spans.add((start, length))
        scores.append(score)
    count = sum(score < threshold for score in scores)
    info.update(quality_worst_ssim=min(scores), quality_sample_windows=len(scores),
                quality_low_window_count=count, quality_local_below_threshold=bool(count))


def finalize_quality_warning(info, policies):
    """Project the retained output's final measured SSIM against enabled checks.

    Keep the exact stricter active threshold, even when retries are disabled,
    skipped, exhausted, or a distinct minimum-SSIM guard is turned off.
    """
    score = _bounded_number(info.get("ssim"), -1.0, 1.0)
    windows = info.pop("ssim_windows", None)
    for key in _LOCAL_QUALITY_KEYS:
        info.pop(key, None)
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
    _summarize_windows(info, windows, threshold)


def clear_discarded_quality(info):
    """Do not attach a discarded encoded candidate's evidence to its replacement."""
    for key in ("ssim", "psnr", "ssim_windows", "quality_below_threshold",
                "quality_warning_threshold", "quality_retry", "quality_guard_attempted",
                "quality_attempts", "quality_retry_skipped", "retry_last_crf",
                "retry_old_crf", "retry_old_ssim", "retry_new_crf", "retry_new_ssim", *_LOCAL_QUALITY_KEYS):
        info.pop(key, None)


def _local_warning(info, threshold):
    worst = _bounded_number(info.get("quality_worst_ssim"), 0, 1)
    count, total = info.get("quality_low_window_count"), info.get("quality_sample_windows")
    if (info.get("quality_local_below_threshold") is True and threshold is not None
            and worst is not None and worst < threshold
            and type(count) is int and type(total) is int and 1 <= count <= total <= 3):
        detail = f"worst {worst:g} < {threshold:g}" if f"{worst:g}" != f"{threshold:g}" else "worst below threshold"
        return f"{detail}; {count}/{total} sampled windows below threshold"
    return None


def low_ssim_warning(info, policies=None):
    """Return final mean/local sampled evidence; never infer a quality pass."""
    score = _bounded_number(info.get("ssim"), -1.0, 1.0)
    threshold = _bounded_number(info.get("quality_warning_threshold"), 0.0, 1.0)
    local = _local_warning(info, threshold)
    mean_flag = info.get("quality_below_threshold") is True
    if score is not None and threshold is not None and score >= threshold:
        mean_flag = False
    if not mean_flag:
        return f"⚠️ Local SSIM ({local})" if local else None
    if threshold is None and policies:
        # Historical quality_below_threshold was written by the minimum guard.
        threshold = _bounded_number(policies.get("min_ssim_threshold", 0.93), 0.0, 1.0)
    if score is not None and threshold is not None and score < threshold and f"{score:g}" != f"{threshold:g}":
        detail = f"{score:g} < {threshold:g}"
    elif score is None and threshold is not None:
        detail = f"< {threshold:g}"
    else:
        detail = "below threshold"
    return f"⚠️ Low SSIM ({detail}{'; ' + local if local else ''})"
