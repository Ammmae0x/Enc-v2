"""Offline exact VMAF worker comparison for explicit neutral four-second MKV fixtures.

Never performs production admission, media selection, downloads, or deployment.
Both input clips must be independently prepared, complete, source-aligned
neutral local files. The caller supplies their hashes and the pinned binary
hashes; the only tested variation is libvmaf n_threads=1 versus 2.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile

from research_av1_lp_matrix import encode_measured, verify_local
from research_av1_pts_witness import qualify_output_pts

MIB = 1024 ** 2
MAX_INPUT_BYTES = 128 * MIB
MAX_JSON_BYTES = 8 * MIB
METRICS = ("vmaf", "float_ssim", "psnr_y")
FILTERS = {
    "scale": "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos",
    "denoise": "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4",
}
THREAD_ORDERS = ((2, 1, 1, 2), (1, 2, 2, 1))


def parse_metrics(payload: dict, fps: int) -> tuple[tuple[float, ...], ...]:
    """Require every exact frame and finite numeric metrics; never skip rows."""
    if type(fps) is not int or fps not in (24, 30) or not isinstance(payload, dict):
        raise ValueError("unsupported sample cadence or metric payload")
    frames = payload.get("frames")
    if not isinstance(frames, list) or len(frames) != 4 * fps:
        raise ValueError("incomplete metric frames")
    result = []
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict) or type(frame.get("frameNum")) is not int or frame["frameNum"] != index:
            raise ValueError("non-contiguous or ambiguous metric frame")
        values = frame.get("metrics")
        if not isinstance(values, dict):
            raise ValueError("missing frame metrics")
        row = tuple(values.get(name) for name in METRICS)
        if not all(type(v) in (int, float) and math.isfinite(v) for v in row):
            raise ValueError("missing or non-finite frame metric")
        result.append(tuple(float(v) for v in row))
    return tuple(result)


def summarize(runs: list[dict], fps: int) -> dict:
    """Compare all four complete measurements; never infer production eligibility."""
    if type(fps) is not int or fps not in (24, 30) or len(runs) != 4:
        raise ValueError("incomplete mirrored measurement")
    order = tuple(r.get("threads") if isinstance(r, dict) else None for r in runs)
    if any(type(v) is not int for v in order) or order not in THREAD_ORDERS:
        raise ValueError("unqualified mirrored measurement order")
    values = []
    for run in runs:
        frames = run.get("metrics")
        if not isinstance(frames, tuple) or len(frames) != 4 * fps:
            raise ValueError("incomplete metric witness")
        if any(not isinstance(row, tuple) or len(row) != len(METRICS)
               or not all(type(v) is float and math.isfinite(v) for v in row)
               for row in frames):
            raise ValueError("invalid frame witness")
        wall = run.get("seconds")
        cpu = run.get("cpu_seconds")
        peak = run.get("peak_kib_linux")
        if (type(wall) not in (int, float) or not math.isfinite(wall) or wall <= 0
                or type(cpu) not in (int, float) or not math.isfinite(cpu) or cpu <= 0
                or type(peak) is not int or peak <= 0):
            raise ValueError("invalid measurement")
        values.append(frames)
    groups = {t: [r for r in runs if r["threads"] == t] for t in (1, 2)}
    result = {}
    for t, group in groups.items():
        result[str(t)] = {
            "median_wall_seconds": statistics.median(r["seconds"] for r in group),
            "median_cpu_seconds": statistics.median(r["cpu_seconds"] for r in group),
            "max_peak_kib_linux": max(r["peak_kib_linux"] for r in group),
        }
    return {
        "exact_metric_equivalence": all(v == values[0] for v in values[1:]),
        "metric_frames": 4 * fps,
        "measurements": result,
        "runs": [{k: r[k] for k in ("threads", "seconds", "cpu_seconds", "peak_kib_linux")} for r in runs],
        "runtime_admission": False,
    }


def _probe_mkv(ffprobe: Path, path: Path) -> tuple[tuple[Decimal, ...], dict]:
    if path.suffix.lower() != ".mkv":
        raise ValueError("only explicit local MKV fixtures")
    base = [
        str(ffprobe), "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
        "-f", "matroska", "-select_streams", "v:0",
    ]
    metadata = subprocess.check_output([
        *base, "-show_streams", "-show_format", "-show_entries",
        "stream=codec_name,width,height,pix_fmt,time_base:format=duration",
        "-of", "json", str(path),
    ], timeout=10)
    if len(metadata) > 64 * 1024:
        raise ValueError("fixture metadata exceeds bound")
    data = json.loads(metadata)
    streams = data.get("streams")
    duration = Decimal(data.get("format", {}).get("duration", "NaN"))
    if (not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict)
            or not duration.is_finite() or abs(duration - Decimal(4)) > Decimal(".05")
            or (streams[0].get("width"), streams[0].get("height")) not in ((1920, 1080), (1280, 720))
            or streams[0].get("codec_name") not in ("h264", "hevc", "av1")):
        raise ValueError("fixture is not a qualified short measured stream")
    raw = subprocess.check_output([
        *base, "-read_intervals", "%+4.2", "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time",
        "-of", "json", str(path),
    ], timeout=30)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("probe output exceeds bound")
    frames = json.loads(raw).get("frames")
    if not isinstance(frames, list) or not 0 < len(frames) <= 120:
        raise ValueError("fixture is not an exact four-second sample")
    points = tuple(Decimal(row["best_effort_timestamp_time"]) for row in frames)
    if not all(p.is_finite() for p in points) or any(a >= b for a, b in zip(points, points[1:])):
        raise ValueError("unqualified source/output cadence")
    return points, streams[0]


def qualify_clips(source_points: tuple[Decimal, ...], output_points: tuple[Decimal, ...],
                  source_stream: dict, output_stream: dict, fps: int) -> None:
    """Measured geometry, exact source witness and normalized output timebase."""
    if (type(fps) is not int or fps not in (24, 30)
            or len(source_points) != 4 * fps
            or not all(p.is_finite() for p in source_points)
            or any(a >= b for a, b in zip(source_points, source_points[1:]))):
        raise ValueError("unqualified source cadence")
    source = tuple(p - source_points[0] for p in source_points)
    if any(abs(p - Decimal(i) / fps) > Decimal(".001") for i, p in enumerate(source)):
        raise ValueError("unqualified CFR source cadence")
    if ((source_stream.get("width"), source_stream.get("height")) != (1920, 1080)
            or source_stream.get("codec_name") not in ("h264", "hevc")
            or (output_stream.get("width"), output_stream.get("height")) != (1280, 720)
            or output_stream.get("pix_fmt") != "yuv420p10le"
            or output_stream.get("codec_name") not in ("av1", "hevc")
            or output_stream.get("time_base") != "1/1000"):
        raise ValueError("fixture does not match measured geometry/timebase")
    if not qualify_output_pts(source, output_points, Decimal(".001")):
        raise ValueError("decoded output chronology differs from source")


def run_matrix(source: Path, encoded: Path, ffmpeg: Path, ffprobe: Path, fps: int,
               filter_name: str, temp_root: Path, order: tuple[int, ...]) -> dict:
    if filter_name not in FILTERS or any(type(v) is not int for v in order) or order not in THREAD_ORDERS:
        raise ValueError("unqualified metric plan")
    source_pts, source_stream = _probe_mkv(ffprobe, source)
    output_pts, output_stream = _probe_mkv(ffprobe, encoded)
    qualify_clips(source_pts, output_pts, source_stream, output_stream, fps)
    affinity = sorted(os.sched_getaffinity(0))
    if len(affinity) < 2 or not shutil.which("taskset"):
        raise ValueError("two available CPUs and taskset required")
    cpus = ",".join(str(cpu) for cpu in affinity[:2])
    if shutil.disk_usage(temp_root).free < 64 * MIB:
        raise ValueError("insufficient scratch reserve")
    runs = []
    # All scratch paths are under an isolated directory. Filter paths are
    # generated here rather than accepting caller-provided filter arguments.
    with tempfile.TemporaryDirectory(prefix="av1-metric-research-", dir=temp_root) as root:
        # Require a path that can be embedded unambiguously in FFmpeg filters.
        if any(c in root for c in ("'", ":", "\\", ",", "[", "]", ";", "\n")):
            raise ValueError("unsupported scratch path")
        for index, threads in enumerate(order):
            log = Path(root) / f"metrics-{index}.json"
            graph = (
                "[0:v]setpts=PTS-STARTPTS,format=yuv420p10le[d];"
                f"[1:v]{FILTERS[filter_name]},setpts=PTS-STARTPTS,format=yuv420p10le[r];"
                f"[d][r]libvmaf=log_fmt=json:log_path={log}:n_threads={threads}:"
                "n_subsample=1:feature='name=psnr|name=float_ssim'"
            )
            argv = [
                "taskset", "-c", cpus, str(ffmpeg), "-v", "error", "-nostdin", "-y",
                "-threads", "1", "-protocol_whitelist", "file", "-f", "matroska", "-i", str(encoded),
                "-threads", "1", "-protocol_whitelist", "file", "-f", "matroska", "-i", str(source),
                "-filter_complex_threads", "1", "-filter_complex", graph, "-an", "-f", "null", "-",
            ]
            row = encode_measured(argv, log, timeout=60)
            if log.stat().st_size > MAX_JSON_BYTES:
                raise ValueError("metric output exceeds bound")
            row["threads"] = threads
            row["metrics"] = parse_metrics(json.loads(log.read_text()), fps)
            runs.append(row)
            log.unlink()
    return summarize(runs, fps)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    for role in ("source", "encoded", "ffmpeg", "ffprobe"):
        p.add_argument(f"--{role}", required=True, type=Path)
        p.add_argument(f"--{role}-sha256", required=True)
    p.add_argument("--fps", type=int, choices=(24, 30), required=True)
    p.add_argument("--filter", choices=tuple(FILTERS), required=True)
    p.add_argument("--temp-root", type=Path, default=Path("/tmp"))
    p.add_argument("--reverse", action="store_true")
    args = p.parse_args()
    files = {role: verify_local(getattr(args, role), getattr(args, role + "_sha256"),
                                MAX_INPUT_BYTES if role in ("source", "encoded") else None)
             for role in ("source", "encoded", "ffmpeg", "ffprobe")}
    os.environ.update(MALLOC_ARENA_MAX="2", MALLOC_TRIM_THRESHOLD_="131072", MALLOC_MMAP_THRESHOLD_="131072")
    report = run_matrix(**files, fps=args.fps, filter_name=args.filter,
                        temp_root=args.temp_root.resolve(strict=True),
                        order=THREAD_ORDERS[int(args.reverse)])
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
