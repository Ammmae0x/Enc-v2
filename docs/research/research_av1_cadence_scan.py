"""Research-only bounded streaming packet PTS cadence observation.

Use a local ffprobe pts_time-only stream. Detect observed irregularity; absence
of an outlier does not certify decoded CFR or final-frame duration, and never
authorizes a runtime codec or memory setting.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import heapq
import json
import re
import sys
from typing import BinaryIO

MAX_PACKET_COUNT = 500_000
MAX_REORDER = 64
MAX_LINE_BYTES = 128
MAX_PTS_SECONDS = Decimal("86400")


def scan_packet_pts(
    source: BinaryIO, *, fps_num: int, fps_den: int = 1,
    tolerance_ms: Decimal = Decimal("1"), reorder: int = 32,
    packet_limit: int = MAX_PACKET_COUNT,
) -> dict:
    if type(fps_num) is not int or type(fps_den) is not int or not (0 < fps_num <= 120_000 and 0 < fps_den <= 10_000):
        raise ValueError("invalid nominal rate")
    if not isinstance(tolerance_ms, Decimal) or not tolerance_ms.is_finite() or not Decimal("0") < tolerance_ms <= Decimal("1"):
        raise ValueError("invalid timestamp tolerance")
    if type(reorder) is not int or not 1 <= reorder <= MAX_REORDER:
        raise ValueError("invalid reorder bound")
    if type(packet_limit) is not int or not 2 <= packet_limit <= MAX_PACKET_COUNT:
        raise ValueError("invalid packet bound")
    expected = Decimal(fps_den) / fps_num
    tol = tolerance_ms / 1000
    heap: list[Decimal] = []
    previous: Decimal | None = None
    packets = points = outliers = peak_buffer = 0
    max_delta = Decimal(0)
    reason: str | None = None

    def emit(pts: Decimal) -> None:
        nonlocal previous, points, outliers, max_delta, reason
        if previous is not None:
            delta = pts - previous
            if delta <= 0:
                reason = "non_monotonic_or_duplicate"
                return
            diff = abs(delta - expected)
            max_delta = max(max_delta, diff)
            if diff > tol:
                outliers += 1
        previous = pts
        points += 1

    while reason is None:
        line = source.readline(MAX_LINE_BYTES + 1)
        if not line:
            break
        packets += 1
        if packets > packet_limit:
            reason = "packet_limit"
            break
        if len(line) > MAX_LINE_BYTES:
            reason = "line_limit"
            break
        try:
            raw = line.decode("ascii").strip()
            if not re.fullmatch(r"[+-]?(?:[0-9]{1,6}(?:\.[0-9]{1,9})?|\.[0-9]{1,9})", raw):
                raise ValueError("fixed decimal required")
            pts = Decimal(raw)
        except (InvalidOperation, UnicodeDecodeError, ValueError):
            reason = "missing_or_malformed_pts"
            break
        if not pts.is_finite() or abs(pts) > MAX_PTS_SECONDS:
            reason = "pts_out_of_range"
            break
        heapq.heappush(heap, pts)
        peak_buffer = max(peak_buffer, len(heap))
        if len(heap) > reorder:
            emit(heapq.heappop(heap))
    while reason is None and heap:
        emit(heapq.heappop(heap))
    if reason is None and points < 2:
        reason = "insufficient_points"
    status = "inconclusive" if reason else "irregular" if outliers else "no_irregularity_observed"
    return {
        "status": status, "reason": reason, "packet_count": min(packets, packet_limit),
        "observed_points": points, "outlier_count": outliers,
        "max_delta_ms": float(max_delta * 1000), "peak_reorder_buffer": peak_buffer,
        "runtime_admission": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fps-num", type=int, required=True)
    parser.add_argument("--fps-den", type=int, default=1)
    args = parser.parse_args()
    print(json.dumps(scan_packet_pts(sys.stdin.buffer, fps_num=args.fps_num, fps_den=args.fps_den),
                     sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
