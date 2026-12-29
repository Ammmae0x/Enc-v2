"""Research-only bounded packet-byte sampling planner; not codec admission.

Run against a verified local neutral fixture. The caller must supply the
qualified video stream duration and PTS origin. No encoding or bot mutations
are performed. Packet bytes are a sampling proxy, never a quality metric.
"""

import argparse
from array import array
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import time
from typing import Iterable, Iterator

MAX_DURATION = 6 * 3600
MAX_PACKETS = 3_000_000
MAX_PACKET_BYTES = 32 * 1024 * 1024
MAX_LINE = 256


@dataclass(frozen=True)
class WindowScan:
    duration: Decimal
    origin: Decimal
    bins: array
    packets: int
    high_start: int
    high_bytes: int
    low_start: int
    low_bytes: int
    window_seconds: int


def parse_packet_lines(
    lines: Iterable[str],
    duration: Decimal,
    origin: Decimal = Decimal(0),
    window: int = 4,
) -> WindowScan:
    if type(window) is not int or not 1 <= window <= 60:
        raise ValueError("unqualified window")
    duration, origin = Decimal(duration), Decimal(origin)
    if (
        not duration.is_finite()
        or not origin.is_finite()
        or not window <= duration <= MAX_DURATION
    ):
        raise ValueError("unqualified duration/origin")
    count = int(duration.to_integral_value(rounding=ROUND_CEILING))
    bins = array("Q", [0]) * count
    packets = 0
    for line in lines:
        packets += 1
        if packets > MAX_PACKETS or len(line) > MAX_LINE:
            raise ValueError("packet scan bound exceeded")
        cells: dict[str, str] = {}
        try:
            for field in line.strip().split("|"):
                key, value = field.split("=", 1)
                if key in cells:
                    raise ValueError
                cells[key] = value
            pts = Decimal(cells["pts_time"]) - origin
            size = int(cells["size"])
            if (
                not pts.is_finite()
                or not 0 <= pts < duration
                or not 0 < size <= MAX_PACKET_BYTES
            ):
                raise ValueError
            index = int(pts.to_integral_value(rounding=ROUND_FLOOR))
        except (KeyError, InvalidOperation, ValueError, OverflowError):
            raise ValueError("missing, ambiguous or out-of-range metadata") from None
        bins[index] += size
    if not packets or any(not value for value in bins):
        raise ValueError("empty packet scan or uncertain coverage")
    full_seconds = int(duration)
    rolling = sum(bins[:window])
    high_bytes = low_bytes = rolling
    high_start = low_start = 0
    for index in range(window, full_seconds):
        rolling += bins[index] - bins[index - window]
        if rolling > high_bytes:
            high_bytes = rolling
            high_start = index - window + 1
        if rolling < low_bytes:
            low_bytes = rolling
            low_start = index - window + 1
    return WindowScan(
        duration, origin, bins, packets, high_start, high_bytes,
        low_start, low_bytes, window
    )


def study_offsets(scan: WindowScan) -> tuple[int, ...]:
    """Three research anchors plus both extrema; no acceptance claim.

    Partial tails are intentionally unqualified rather than omitted silently.
    The anchors reproduce the 10/50/90% study (four-second windows).
    """
    if scan.window_seconds != 4 or scan.duration != int(scan.duration):
        raise ValueError("study requires integer duration and four-second windows")
    duration = int(scan.duration)
    limit = duration - scan.window_seconds
    anchors = (duration // 10, duration // 2 - 2, duration * 9 // 10 - 3)
    offsets = [max(0, min(limit, anchor)) for anchor in anchors]
    offsets.extend((scan.high_start, scan.low_start))
    return tuple(dict.fromkeys(offsets))


def _bounded_lines(
    proc: subprocess.Popen[bytes], deadline: float
) -> Iterator[str]:
    assert proc.stdout is not None and proc.stderr is not None
    pending = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ, "out")
        selector.register(proc.stderr, selectors.EVENT_READ, "err")
        while selector.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("packet scan deadline")
            events = selector.select(left)
            if not events:
                raise TimeoutError("packet scan deadline")
            for key, _ in events:
                data = os.read(key.fd, 8192)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                if key.data == "err":
                    # ffprobe uses -v error: do not qualify partial output.
                    raise ValueError("demuxer reported an error")
                pending.extend(data)
                while True:
                    index = pending.find(b"\n")
                    if index < 0:
                        break
                    if index > MAX_LINE:
                        raise ValueError("packet row too long")
                    raw = bytes(pending[:index])
                    del pending[: index + 1]
                    yield raw.decode("ascii", errors="strict")
                if len(pending) > MAX_LINE:
                    raise ValueError("packet row too long")
        if pending:
            yield pending.decode("ascii", errors="strict")


def scan_local(
    source: Path,
    duration: Decimal,
    ffprobe: Path,
    origin: Decimal = Decimal(0),
    timeout: float = 20.0,
) -> tuple[WindowScan, float]:
    source = Path(source).resolve(strict=True)
    if not stat.S_ISREG(source.stat().st_mode):
        raise ValueError("not a regular local file")
    if not 0 < timeout <= 20.0:
        raise ValueError("unqualified timeout")
    start = time.monotonic()
    deadline = start + timeout
    command = [
        str(ffprobe), "-v", "error", "-select_streams", "v:0",
        "-show_packets", "-show_entries", "packet=pts_time,size",
        "-of", "compact=p=0:nk=0", str(source),
    ]
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, bufsize=0
    ) as proc:
        try:
            result = parse_packet_lines(
                _bounded_lines(proc, deadline), duration, origin
            )
            left = deadline - time.monotonic()
            if left <= 0 or proc.wait(timeout=left) != 0:
                raise ValueError("scan failed or timed out")
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
    return result, (time.monotonic() - start) * 1000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--duration", type=Decimal, required=True)
    parser.add_argument("--origin", type=Decimal, required=True)
    parser.add_argument("--ffprobe", type=Path, required=True)
    args = parser.parse_args()
    scan, elapsed_ms = scan_local(
        args.source, args.duration, args.ffprobe, args.origin
    )
    print(json.dumps({
        "packets": scan.packets,
        "numeric_bin_bytes": len(scan.bins) * scan.bins.itemsize,
        "peak_start_seconds": scan.high_start,
        "peak_bytes": scan.high_bytes,
        "minimum_start_seconds": scan.low_start,
        "minimum_bytes": scan.low_bytes,
        "study_offsets_seconds": study_offsets(scan),
        "scan_ms": round(elapsed_ms, 3),
        "runtime_admission": False,
    }))


if __name__ == "__main__":
    main()
