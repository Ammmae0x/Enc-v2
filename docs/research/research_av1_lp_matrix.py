"""Offline LP1/LP2 exact-bitstream research on a verified short neutral fixture.

No bot imports, network calls, production admission decision, or deployment.
Explicit source and binary hashes are required; outputs remain temporary.
"""
import argparse
from decimal import Decimal
from research_av1_pts_witness import qualify_output_pts
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile
import time

MIB = 1024 ** 2
MAX_SOURCE_BYTES = 256 * MIB
MAX_DURATION = 120
MAX_OUTPUT_BYTES = 512 * MIB
FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_local(path: Path, expected: str, max_bytes: int | None = None) -> Path:
    path = path.resolve(strict=True)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise ValueError("verified regular local file required")
    if max_bytes is not None and info.st_size > max_bytes:
        raise ValueError("source exceeds research bound")
    if sha256(path) != expected.lower():
        raise ValueError("file hash mismatch")
    return path


def encode_measured(argv: list[str], output: Path, timeout: float = 180.0) -> dict:
    started = time.monotonic()
    pid = 0
    with subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True
    ) as proc:
        try:
            while True:
                pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
                if pid:
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    break
                if time.monotonic() - started > timeout:
                    raise TimeoutError("research encode exceeded time bound")
                if output.exists() and output.stat().st_size > MAX_OUTPUT_BYTES:
                    raise ValueError("research output too large")
                time.sleep(.1)
        except BaseException:
            if not pid:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            raise
        if proc.returncode or not output.is_file():
            raise ValueError("research encode failed")
    size = output.stat().st_size
    if not 0 < size <= MAX_OUTPUT_BYTES:
        raise ValueError("research output exceeds bound")
    return {
        "seconds": round(time.monotonic() - started, 3),
        "cpu_seconds": round(usage.ru_utime + usage.ru_stime, 3),
        "peak_kib_linux": usage.ru_maxrss,
        "bytes": size,
    }


def probe_json(ffprobe: Path, source: Path, args: list[str]) -> dict:
    raw = subprocess.check_output(
        [str(ffprobe), "-v", "error", "-threads", "1", "-select_streams", "v:0",
         *args, "-of", "json", str(source)], timeout=30
    )
    # Input/output duration and size are already bounded; reject abnormal metadata.
    if len(raw) > 8 * MIB:
        raise ValueError("probe output exceeds research bound")
    return json.loads(raw)


def video_packet_fingerprint(ffprobe: Path, source: Path, count: int) -> str:
    rows = probe_json(ffprobe, source, [
        "-show_packets", "-show_data_hash", "sha256",
        "-show_entries", "packet=pts,dts,duration,size,flags,data_hash",
    ])["packets"]
    if len(rows) != count or any(not row.get("data_hash") for row in rows):
        raise ValueError("unexpected packet count/hash")
    blob = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


def stream_signature(ffprobe: Path, source: Path) -> dict:
    fields = (
        "codec_name,profile,width,height,pix_fmt,color_range,color_space,"
        "color_transfer,color_primaries,chroma_location,time_base,"
        "avg_frame_rate,field_order,extradata_hash"
    )
    streams = probe_json(ffprobe, source, [
        "-show_streams", "-show_data_hash", "sha256",
        "-show_entries", f"stream={fields}",
    ])["streams"]
    if len(streams) != 1:
        raise ValueError("unexpected stream count")
    return streams[0]


def frame_fingerprint(ffmpeg: Path, source: Path, expected_pts: tuple[Decimal, ...]) -> str:
    raw = subprocess.check_output(
        [str(ffmpeg), "-v", "error", "-nostdin", "-threads", "1", "-i",
         str(source), "-map", "0:v:0", "-an", "-fps_mode", "passthrough",
         "-enc_time_base", "1:1000", "-c:v", "rawvideo", "-threads", "1",
         "-f", "framemd5", "-"], timeout=60
    )
    records = [line for line in raw.splitlines() if line and not line.startswith(b"#")]
    return qualify_frame_records(records, expected_pts)


def qualify_frame_records(records: list[bytes], expected_pts: tuple[Decimal, ...]) -> str:
    """Compare both outputs individually with the intended decoded source cadence."""
    try:
        actual = tuple(Decimal(line.split(b",")[2].strip().decode("ascii")) / 1000
                       for line in records)
    except (IndexError, ValueError, ArithmeticError, UnicodeError):
        raise ValueError("invalid decoded frame record") from None
    if not qualify_output_pts(expected_pts, actual, Decimal(".001")):
        raise ValueError("decoded output cadence differs from source witness")
    return hashlib.sha256(b"\n".join(records)).hexdigest()


def run_matrix(source: Path, ffmpeg: Path, ffprobe: Path, duration: int, fps: int,
               temp_root: Path) -> dict:
    if not 1 <= duration <= MAX_DURATION or fps not in (24, 30):
        raise ValueError("only short qualified CFR research fixtures")
    metadata = probe_json(ffprobe, source, ["-show_format", "-show_entries", "format=duration"])
    actual_duration = Decimal(metadata["format"]["duration"])
    if not actual_duration.is_finite() or abs(actual_duration - Decimal(duration)) > Decimal(".01"):
        raise ValueError("source duration not independently qualified")
    decoded = probe_json(ffprobe, source, [
        "-show_frames", "-show_entries", "frame=best_effort_timestamp_time",
    ])["frames"]
    pts = [Decimal(row["best_effort_timestamp_time"]) for row in decoded]
    if len(pts) != duration * fps or not all(p.is_finite() for p in pts):
        raise ValueError("unexpected source frame count")
    if any(a >= b for a, b in zip(pts, pts[1:])) or any(
        abs(p - pts[0] - Decimal(i) / fps) > Decimal(".001")
        for i, p in enumerate(pts)
    ):
        raise ValueError("unqualified source cadence")
    source_pts = tuple(p - pts[0] for p in pts)
    # The guard limits temporary write size, not total process/cgroup memory.
    if shutil.disk_usage(temp_root).free < MAX_OUTPUT_BYTES + 100 * MIB:
        raise ValueError("insufficient verified scratch reserve")
    output = {}
    with tempfile.TemporaryDirectory(prefix="av1-lp-research-", dir=temp_root) as root:
        for lp in (1, 2):
            dst = Path(root) / f"lp{lp}.mkv"
            command = [
                str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                "-threads:v", "2", "-thread_queue_size", "256", "-i", str(source),
                "-an", "-vf", FILTER, "-filter_threads", "2", "-pix_fmt", "yuv420p10le",
                "-g", "96", "-threads", "2", "-c:v", "libsvtav1", "-preset", "9",
                "-crf", "36", "-svtav1-params",
                f"lp={lp}:lookahead=8:hierarchical-levels=4:tune=4", str(dst),
            ]
            row = encode_measured(command, dst)
            row["packet_fingerprint"] = video_packet_fingerprint(ffprobe, dst, duration * fps)
            row["stream_signature"] = stream_signature(ffprobe, dst)
            row["decoded_frame_fingerprint"] = frame_fingerprint(ffmpeg, dst, source_pts)
            output[f"lp{lp}"] = row
            dst.unlink()
    one, two = output["lp1"], output["lp2"]
    return {
        "duration": duration,
        "fps": fps,
        "measurements": output,
        "exact_video_equivalence": all(
            one[key] == two[key] for key in (
                "bytes", "packet_fingerprint", "stream_signature", "decoded_frame_fingerprint"
            )
        ),
        "runtime_admission": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--ffmpeg", type=Path, required=True)
    parser.add_argument("--ffmpeg-sha256", required=True)
    parser.add_argument("--ffprobe", type=Path, required=True)
    parser.add_argument("--ffprobe-sha256", required=True)
    parser.add_argument("--duration", type=int, required=True)
    parser.add_argument("--fps", type=int, required=True)
    parser.add_argument("--temp-root", type=Path, required=True)
    args = parser.parse_args()
    source = verify_local(args.source, args.source_sha256, MAX_SOURCE_BYTES)
    ffmpeg = verify_local(args.ffmpeg, args.ffmpeg_sha256)
    ffprobe = verify_local(args.ffprobe, args.ffprobe_sha256)
    result = run_matrix(source, ffmpeg, ffprobe, args.duration, args.fps, args.temp_root)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
