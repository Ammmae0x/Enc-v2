"""Offline summary of neutral FFmpeg child-memory soak evidence.

Never interprets a child RSS as whole-container headroom. Partial checkpoints
are intentionally distinguished from encode-complete records; neither proves
codec quality, no OOM on Railway, or a long-term memory plateau.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path
from typing import Any

_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_SAMPLES = 5000
_TEARDOWN_SECONDS = 5.0


def _finite_nonnegative(value: object, label: str) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 86400 or not math.isfinite(value):
        raise ValueError(f"invalid {label}")
    return float(value)


def _kib(value: object, label: str) -> int:
    if type(value) is not int or not 0 <= value <= 2**40:
        raise ValueError(f"invalid {label}")
    return value


def _window(samples: list[tuple[float, int]], start: float, stop: float) -> dict[str, Any] | None:
    vals = [rss for t, rss in samples if start <= t < stop]
    if not vals:
        return None
    return {"samples": len(vals), "median_kib": statistics.median(vals), "peak_kib": max(vals)}


def _slope(samples: list[tuple[float, int]]) -> float | None:
    if len(samples) < 3:
        return None
    tbar = statistics.mean(t for t, _ in samples)
    ybar = statistics.mean(y for _, y in samples)
    divisor = sum((t - tbar) ** 2 for t, _ in samples)
    if not divisor:
        return None
    return sum((t - tbar) * (y - ybar) for t, y in samples) / divisor


def summarize(record: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("record must be an object")
    if record.get("stage") not in (None, "encode"):
        raise ValueError("unknown record stage")
    partial = record.get("stage") == "encode"
    if partial:
        if "seconds" in record or "peak_kib" in record:
            raise ValueError("partial checkpoint has contradictory completion fields")
        span = _finite_nonnegative(record.get("elapsed"), "checkpoint elapsed")
        peak = None
    else:
        span = _finite_nonnegative(record.get("seconds"), "encode duration")
        peak = _kib(record.get("peak_kib"), "child peak")
    if span <= 0:
        raise ValueError("empty measurement duration")
    supplied = record.get("rss_samples")
    if not isinstance(supplied, list) or not 3 <= len(supplied) <= _MAX_SAMPLES:
        raise ValueError("invalid sample count")
    points: list[tuple[float, int]] = []
    last = -1.0
    for item in supplied:
        if not isinstance(item, dict):
            raise ValueError("invalid sample")
        t = _finite_nonnegative(item.get("seconds"), "sample time")
        if t <= last or t > span + 0.1:
            raise ValueError("non-monotonic or out-of-range sample time")
        last = t
        # A disappearing /proc process may leave a sample without RssAnon.
        if "RssAnon" in item:
            points.append((t, _kib(item["RssAnon"], "anonymous RSS")))
    cutoff = span if partial else max(0.0, span - _TEARDOWN_SECONDS)
    usable = [p for p in points if p[0] < cutoff]
    if len(usable) < 3:
        raise ValueError("insufficient anonymous RSS measurements before teardown")
    postwarm = [p for p in usable if p[0] >= span / 4]
    second_half = [p for p in usable if p[0] >= span / 2]
    quarters = [_window(usable, span * q / 4, min(cutoff, span * (q + 1) / 4)) for q in range(4)]
    fixed = {f"{left}-{left + 30}": _window(usable, left, left + 30)
             for left in (30, 60, 120, 240, 360, 480)}
    return {
        "encode_complete": not partial,
        "scope": "ffmpeg_child_process_only",
        "runtime_admission": False,
        "duration_seconds": span,
        "reported_child_peak_kib": peak,
        "sampled_anon_peak_kib": max(y for _, y in usable),
        "usable_samples": len(usable),
        "quarter_windows": quarters,
        "fixed_30s_windows": fixed,
        "last_30s": _window(usable, max(0.0, cutoff - 30), cutoff),
        "postwarm_slope_kib_per_second": _slope(postwarm),
        "second_half_slope_kib_per_second": _slope(second_half),
        "postwarm_endpoint_delta_kib": postwarm[-1][1] - postwarm[0][1] if len(postwarm) >= 2 else None,
    }


def load_result(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        raw = handle.read(_MAX_FILE_BYTES + 1)
    if len(raw) > _MAX_FILE_BYTES:
        raise ValueError("research input exceeds size bound")
    value = json.loads(raw)
    if isinstance(value, list):
        if len(value) != 1:
            raise ValueError("select one explicitly measured soak result")
        value = value[0]
    return summarize(value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path, help="explicit local neutral-soak result/checkpoint JSON")
    args = parser.parse_args()
    print(json.dumps(load_result(args.result), indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
