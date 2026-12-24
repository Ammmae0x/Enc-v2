"""Experimental offline English transcription for explicitly selected local media.

No model download, bot import, network input, or queue activity. A separate
worker decodes bounded PCM windows and returns SRT/TXT only on success.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

RATE = 16000
WINDOW = 45
OVERLAP = 3
MAX_CHARS = 2_000_000
MAX_DURATION = 4 * 3600
MAX_TIMEOUT = 4 * 3600
PROFILES = {"balanced": (45, 3), "accurate": (24, 5)}


def windows(duration, core=WINDOW):
    """Read a little context on both sides of each non-overlapping core."""
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Invalid media duration")
    if core not in (p[0] for p in PROFILES.values()):
        raise ValueError("Unknown transcription window size")
    count = math.ceil(duration / core)
    for i in range(count):
        left, right = i * core, min(duration, (i + 1) * core)
        start, end = max(0, left - OVERLAP), min(duration, right + OVERLAP)
        yield start, end, left, right


def probe_duration(source, audio_track, max_duration):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams",
         f"a:{audio_track}", "-show_entries", "format=duration:stream=index",
         "-of", "json", str(source)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True,
    )
    data = json.loads(result.stdout)
    if not data.get("streams"):
        raise ValueError("Selected audio track is missing")
    duration = float(data.get("format", {}).get("duration", 0))
    if not math.isfinite(duration) or not 0 < duration <= max_duration:
        raise ValueError("Duration unknown or exceeds the configured limit; no partial transcript")
    return duration


def decode_pcm(source, track, start, end):
    import numpy as np

    # Decode only independently bounded local PCM, not the whole movie into RAM.
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
         "-threads", "1", "-ss", f"{start:.6f}", "-i", str(source), "-map", f"0:a:{track}",
         "-vn", "-sn", "-dn", "-t", f"{end - start:.6f}",
         "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(RATE),
         "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40, check=True,
    )
    if len(result.stdout) > 2 * RATE * (end - start + 1):
        raise ValueError("Decoded audio exceeded its window")
    return np.frombuffer(result.stdout, dtype="<i2").astype(np.float32) / 32768


def owned_cues(segments, start, end, left, right):
    """Keep words by midpoint; context-only words are not emitted twice."""
    for segment in segments:
        kept = []
        for word in segment.words or ():
            try:
                a, b = start + float(word.start), start + float(word.end)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(a) or not math.isfinite(b) or b <= a:
                continue
            if a < start - .05 or b > end + .05:
                continue
            if left <= (a + b) / 2 < right:
                kept.append((max(left, a), min(right, b), str(word.word)))
        if kept:
            text = re.sub(r"[\x00-\x1f\x7f]+", " ", "".join(w[2] for w in kept)).strip()
            # Whisper words carry leading spaces and punctuation.
            if text:
                yield kept[0][0], kept[-1][1], text


def timestamp(seconds):
    ms = max(0, round(seconds * 1000))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"


def write_cues(cues, srt, txt):
    """Stream ordered SRT and TXT to private files without storing the transcript."""
    previous_ms = 0
    chars = 0
    count = 0
    for a, b, text in cues:
        first = max(previous_ms, round(a * 1000))
        last = round(b * 1000)
        if last <= first or not text:
            continue
        chars += len(text)
        if chars > MAX_CHARS:
            raise ValueError("Transcript exceeds its output limit")
        if count:
            srt.write("\n")
        count += 1
        srt.write(f"{count}\n{timestamp(first / 1000)} --> {timestamp(last / 1000)}\n{text}\n")
        txt.write(text + "\n")
        previous_ms = last
    return count


def render_cues(cues):
    """Small in-memory adapter used by regression tests."""
    srt, txt = io.StringIO(), io.StringIO()
    count = write_cues(cues, srt, txt)
    return srt.getvalue(), txt.getvalue(), count


def time_budget(duration):
    """Scale a default local-only deadline with the input; never unbounded."""
    if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION:
        raise ValueError("Invalid media duration")
    return min(MAX_TIMEOUT, max(900, math.ceil(duration + 120)))


def worker(args, output):
    # Pre-provisioned tokenizer is required: the SDK otherwise can request it.
    required = ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")
    model_path = Path(args.model).resolve()
    if not model_path.is_dir() or any(not (model_path / name).is_file() for name in required):
        raise ValueError("A complete local CTranslate2 model is required")
    source = Path(args.source).resolve(strict=True)
    if not source.is_file():
        raise ValueError("Choose a regular local media file")
    duration = probe_duration(source, args.audio_track, args.max_duration)
    from faster_whisper import WhisperModel

    model = WhisperModel(str(model_path), device="cpu", compute_type="int8",
                         cpu_threads=1, num_workers=1, local_files_only=True)
    if list(model.supported_languages) != ["en"]:
        raise ValueError("Use an English-only model (base.en recommended)")

    core, beam = PROFILES[args.profile]

    def collect():
        for start, end, left, right in windows(duration, core):
            samples = decode_pcm(source, args.audio_track, start, end)
            if not samples.size:
                continue
            segments, _ = model.transcribe(
                samples, language="en", task="transcribe", beam_size=beam,
                vad_filter=True, word_timestamps=True, temperature=0,
                condition_on_previous_text=False, no_speech_threshold=0.6,
                log_prob_threshold=-1.0, compression_ratio_threshold=2.4,
            )
            yield from owned_cues(segments, start, end, left, right)

    # Files remain hidden in the temporary workspace until the supervisor
    # verifies success. A timeout/overflow never publishes partial sidecars.
    with (output / "captions.srt").open("w", encoding="utf-8") as srt, \
         (output / "transcript.txt").open("w", encoding="utf-8") as txt:
        count = write_cues(collect(), srt, txt)
    # Use a private metrics file; native libraries may write arbitrary console warnings.
    import resource
    (output / "metrics.json").write_text(json.dumps({"duration": duration, "cues": count,
                      "worker_peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)}), encoding="utf-8")


def terminate(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def cgroup_available_mib(root=Path("/sys/fs/cgroup")):
    """Read a visible finite v2/v1 memory budget when available."""
    for limit, used in (("memory.max", "memory.current"),
                        ("memory/memory.limit_in_bytes", "memory/memory.usage_in_bytes")):
        try:
            cap = int((root / limit).read_text())
            usage = int((root / used).read_text())
            if 0 < cap < 2**60 and usage >= 0:
                return max(0, cap - usage) / 1024**2
        except (OSError, ValueError):
            pass
    return None


def supervise(args, output):
    import psutil

    env = dict(os.environ, HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
               ORT_DISABLE_TELEMETRY="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    command = [sys.executable, str(Path(__file__).resolve()), str(Path(args.source).resolve()),
               "--model", str(Path(args.model).resolve()), "--audio-track", str(args.audio_track),
               "--max-duration", str(args.max_duration), "--profile", args.profile, "--worker-output", str(output)]
    # A sampled RSS watchdog is not a kernel hard limit. Leave headroom for
    # other processes on an explicitly limited container, and fail closed.
    available = cgroup_available_mib()
    if available is not None and available < args.memory_mib + 128:
        raise RuntimeError("Insufficient container memory headroom")
    if available is None and any(os.environ.get(k) for k in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_ID", "RAILWAY_SERVICE_ID")):
        raise RuntimeError("Unable to establish container memory headroom")
    duration = probe_duration(Path(args.source).resolve(), args.audio_track, args.max_duration)
    timeout = args.timeout if args.timeout is not None else time_budget(duration)
    start = time.monotonic()
    peak = 0
    p = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        root = psutil.Process(p.pid)
        while p.poll() is None:
            if time.monotonic() - start >= timeout:
                raise RuntimeError("Transcription timed out; no outputs published")
            try:
                children = root.children(recursive=True)
                rss = root.memory_info().rss
                for child in children:
                    try:
                        rss += child.memory_info().rss
                    except psutil.NoSuchProcess:
                        continue
            except psutil.NoSuchProcess:
                continue
            peak = max(peak, rss)
            available = cgroup_available_mib()
            if available is not None and available < 128:
                raise RuntimeError("Transcription stopped to preserve container memory headroom")
            if rss > args.memory_mib * 1024 ** 2:
                raise RuntimeError("Transcription stopped at configured memory threshold")
            time.sleep(.05)
        if p.returncode:
            raise RuntimeError("Offline transcription worker failed; confirm local model, audio track and dependencies")
        with (output / "metrics.json").open("rb") as stream:
            report = json.loads(stream.read(4096))
        if report["worker_peak_mib"] > args.memory_mib:
            raise RuntimeError("Worker exceeded configured memory threshold")
        report["sampled_tree_peak_mib"] = round(peak / 1024**2, 1)
        report["wall_seconds"] = round(time.monotonic() - start, 2)
        return report
    finally:
        terminate(p)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Authorized local audio/video file")
    parser.add_argument("--model", required=True, help="Pre-provisioned local English-only CTranslate2 model")
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    parser.add_argument("--audio-track", type=int, default=0)
    parser.add_argument("--profile", choices=PROFILES, default="balanced",
                        help="Accurate uses shorter context cores and a wider decoding beam")
    parser.add_argument("--max-duration", type=int, default=3600, help="Reject inputs exceeding this many seconds (up to 4 hours)")
    parser.add_argument("--timeout", type=int, help="Override the duration-aware wall deadline (seconds)")
    parser.add_argument("--memory-mib", type=int, default=512)
    parser.add_argument("--worker-output", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not (0 <= args.audio_track <= 100 and 1 <= args.max_duration <= MAX_DURATION
            and (args.timeout is None or 1 <= args.timeout <= MAX_TIMEOUT) and 128 <= args.memory_mib <= 2048):
        parser.error("Invalid resource or audio track bounds")
    if sys.platform != "linux":
        parser.error("Experimental memory-supervised transcription currently requires Linux")
    try:
        if args.worker_output is not None:
            worker(args, args.worker_output)
            return 0
        source = Path(args.source).resolve(strict=True)
        if not source.is_file():
            raise ValueError("Choose a regular local media file")
        dest = args.output_dir.resolve(strict=True)
        if not dest.is_dir():
            raise ValueError("Choose an existing output directory")
        targets = [dest / (source.stem + ".srt"), dest / (source.stem + ".txt")]
        if any(t.exists() for t in targets):
            raise ValueError("Transcript already exists; refusing to overwrite")
        with tempfile.TemporaryDirectory(prefix=".enc-stt-", dir=dest) as tmp:
            path = Path(tmp)
            report = supervise(args, path)
            # Exclusive links prevent silently overwriting an existing sidecar.
            created = []
            try:
                for src, target in zip(("captions.srt", "transcript.txt"), targets):
                    os.link(path / src, target)
                    created.append(target)
            except OSError:
                for target in created:
                    target.unlink(missing_ok=True)
                raise
        print(json.dumps(report))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, ImportError) as exc:
        # Expected diagnostics only; do not include arbitrary media names.
        print(f"Transcription failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
