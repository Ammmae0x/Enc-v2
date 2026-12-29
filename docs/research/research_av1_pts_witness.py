"""Research-only independent, bounded decoded PTS witness for sample ranges.

This qualifies only timestamp coverage, not codec choice or image quality.
Requires a known source PTS origin and a complete bracket around the sample.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import os
import signal
import stat
import subprocess
import time
from typing import Iterable

from research_av1_packet_windows import _bounded_lines

MAX_FRAMES = 4096
MAX_SPAN_SECONDS = Decimal(30)
SAMPLE_SECONDS = Decimal(4)
MARGIN_SECONDS = Decimal(2)


def collect_witness(lines: Iterable[str], lo: Decimal, hi: Decimal) -> tuple[Decimal, ...]:
    if not lo.is_finite() or not hi.is_finite() or hi - lo != SAMPLE_SECONDS:
        raise ValueError("unqualified sample interval")
    selected = []
    first = previous = None
    count = 0
    for line in lines:
        count += 1
        if count > MAX_FRAMES or len(line) > 256:
            raise ValueError("decoded witness exceeded bounds")
        fields = line.strip().rstrip("|").split("|")
        if len(fields) != 1 or not fields[0].startswith("best_effort_timestamp_time="):
            raise ValueError("ambiguous decoded frame row")
        try:
            pts = Decimal(fields[0].split("=", 1)[1])
        except InvalidOperation:
            raise ValueError("invalid decoded frame timestamp") from None
        if not pts.is_finite() or (previous is not None and pts <= previous):
            raise ValueError("missing or non-increasing decoded timestamps")
        if first is None:
            first = pts
        if pts - first > MAX_SPAN_SECONDS:
            raise ValueError("decoded witness span exceeded bounds")
        if lo <= pts < hi:
            selected.append(pts)
        previous = pts
    if first is None or first > lo or previous is None or previous < hi or not selected:
        raise ValueError("sample lacks independently decoded coverage bracket")
    # Normalize after selecting absolute source timestamps.
    return tuple(v - selected[0] for v in selected)


def witness_local(
    source: Path, ffprobe: Path, origin: Decimal, seek: Decimal, timeout: float = 8.0
) -> tuple[tuple[Decimal, ...], float]:
    source = Path(source).resolve(strict=True)
    if not stat.S_ISREG(source.stat().st_mode):
        raise ValueError("not a regular local file")
    if not origin.is_finite() or not seek.is_finite() or seek < 0 or not 0 < timeout <= 8:
        raise ValueError("unqualified origin/seek/deadline")
    lo = origin + seek
    hi = lo + SAMPLE_SECONDS
    start = max(origin, lo - MARGIN_SECONDS)
    end = hi + MARGIN_SECONDS
    # Use fixed decimal notation: FFmpeg interval start and end are absolute timestamps.
    interval = f"{start:f}%{end:f}"
    command = [
        str(ffprobe), "-v", "error", "-select_streams", "v:0",
        "-threads", "1", "-read_intervals", interval, "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time:frame_side_data=",
        "-of", "compact=p=0:nk=0", str(source),
    ]
    started = time.monotonic()
    deadline = started + timeout
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          bufsize=0, start_new_session=True) as proc:
        try:
            pts = collect_witness(_bounded_lines(proc, deadline), lo, hi)
            remaining = deadline - time.monotonic()
            if remaining <= 0 or proc.wait(timeout=remaining) != 0:
                raise ValueError("decoded witness failed or timed out")
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
    return pts, (time.monotonic() - started) * 1000

def qualify_output_pts(
    source_pts: tuple[Decimal, ...],
    output_pts: tuple[Decimal, ...],
    output_tick: Decimal,
) -> bool:
    """Strict count/cadence gate for an independently qualified output time base.

    The source witness is normalized at its first selected frame. The caller
    supplies actual output stream tick (e.g. .001 for the tested MKV). A
    quantization collision or unmatched timestamp fails closed. Matching this
    gate alone cannot establish image identity or quality.
    """
    if (
        not output_tick.is_finite()
        or output_tick <= 0
        or not source_pts
        or len(source_pts) != len(output_pts)
        or not all(p.is_finite() for p in (*source_pts, *output_pts))
        or source_pts[0] != 0
        or any(a >= b for a, b in zip(source_pts, source_pts[1:]))
        or any(a >= b for a, b in zip(output_pts, output_pts[1:]))
    ):
        return False
    expected = tuple(
        (p / output_tick).to_integral_value(rounding=ROUND_HALF_UP) * output_tick
        for p in source_pts
    )
    actual = tuple(p - output_pts[0] for p in output_pts)
    return (
        all(a < b for a, b in zip(expected, expected[1:]))
        and expected == actual
    )
