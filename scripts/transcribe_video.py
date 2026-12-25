"""Experimental offline English transcription for explicitly selected local media.

No model download, bot import, network input, or queue activity. A separate
worker decodes bounded PCM windows and returns SRT/TXT only on success.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import io
import json
import math
import os
import operator
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import wave
from array import array
from contextlib import nullcontext
from pathlib import Path

RATE = 16000
WINDOW = 45
OVERLAP = 3
MAX_CHARS = 2_000_000
MAX_DURATION = 4 * 3600
MAX_TIMEOUT = 12 * 3600
STAGING_RESERVE_MIB = 256
PROFILES = {"balanced": (45, 3), "accurate": (24, 5), "low_ram": (24, 1)}
QUIET_PEAK_GATE = 2048  # about -24 dBFS
QUIET_PEAK_TARGET = 8192  # about -12 dBFS
QUIET_MAX_GAIN = 32.0  # about +30 dB
AUDIO_CHANNELS = {"mix": "", "left": "pan=mono|c0=c0,", "right": "pan=mono|c0=c1,", "recover": ""}

# Fixed worker exit codes communicate stage and reason without printing
# command lines, file paths, model output, or speech content to the parent.
WORKER_STAGE_CODES = {
    ("audio probe", "timeout"): 20,
    ("audio probe", "nonzero exit"): 21,
    ("audio decoding", "timeout"): 22,
    ("audio decoding", "nonzero exit"): 23,
    ("native inference", "timeout"): 24,
    ("native inference", "nonzero exit"): 25,
    ("PCM staging", "disk I/O failure"): 26,
    ("PCM staging", "insufficient remaining disk headroom"): 27,
    ("PCM staging", "requires verified disk-backed workspace"): 28,
    ("PCM staging", "window data mismatch"): 29,
    ("local ASR inference", "invalid result"): 30,
    ("VAD staging", "timeout"): 31,
    ("VAD staging", "nonzero exit"): 32,
    ("VAD staging", "invalid plan"): 33,
}
WORKER_STAGE_MESSAGES = {code: f"{stage} {reason}" for (stage, reason), code in WORKER_STAGE_CODES.items()}


class TranscriptionStageError(RuntimeError):
    def __init__(self, stage, reason):
        self.worker_code = WORKER_STAGE_CODES[(stage, reason)]
        super().__init__(WORKER_STAGE_MESSAGES[self.worker_code])


def run_local_stage(stage, *args, **kwargs):
    """Classify expected failures; never forward subprocess command content."""
    try:
        return subprocess.run(*args, **kwargs)
    except subprocess.TimeoutExpired:
        raise TranscriptionStageError(stage, "timeout") from None
    except subprocess.CalledProcessError:
        raise TranscriptionStageError(stage, "nonzero exit") from None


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


def probe_audio(source, audio_track, max_duration, audio_channel="mix"):
    result = run_local_stage("audio probe",
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams",
         f"a:{audio_track}", "-show_entries", "format=duration:stream=index,channels",
         "-of", "json", str(source)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True,
    )
    data = json.loads(result.stdout)
    if not data.get("streams"):
        raise ValueError("Selected audio track is missing")
    channels = data["streams"][0].get("channels")
    channels = channels if type(channels) is int and channels > 0 else None
    if audio_channel not in AUDIO_CHANNELS:
        raise ValueError("Unknown audio channel selection")
    if audio_channel != "mix" and channels != 2:
        raise ValueError("Stereo selection/recovery requires a two-channel audio track")
    duration = float(data.get("format", {}).get("duration", 0))
    if not math.isfinite(duration) or not 0 < duration <= max_duration:
        raise ValueError("Duration unknown or exceeds the configured limit; no partial transcript")
    return duration, channels


def boost_quiet_pcm(pcm, stats=None):
    """Opt-in bounded gain for very quiet decoded PCM; never alter timing."""
    if not pcm:
        return pcm
    if len(pcm) % 2:
        raise ValueError("Invalid 16-bit PCM window")
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    peak = max(abs(sample) for sample in samples)
    if not 0 < peak < QUIET_PEAK_GATE:
        return pcm
    gain = min(QUIET_MAX_GAIN, QUIET_PEAK_TARGET / peak)
    for i, sample in enumerate(samples):
        samples[i] = round(sample * gain)
    if sys.byteorder != "little":
        samples.byteswap()
    if stats is not None:
        stats["boosted_windows"] = stats.get("boosted_windows", 0) + 1
        stats["max_boost_db"] = max(stats.get("max_boost_db", 0), round(20 * math.log10(gain), 1))
    return samples.tobytes()


def decode_pcm_bytes(source, track, start, end, audio_channel="mix", stats=None, quiet_boost=False):
    # Decode only independently bounded local PCM, not the whole movie into RAM.
    # Explicit stereo selection precedes resampling/downmix; normal mixing
    # stays byte-for-byte the original FFmpeg filter path.
    if audio_channel not in AUDIO_CHANNELS:
        raise ValueError("Unknown audio channel selection")
    if audio_channel == "recover":
        # Explicit opt-in only. Preserve every nonzero mix (even very quiet
        # speech) and try one channel only for exact digital cancellation.
        mixed = decode_pcm_bytes(source, track, start, end, "mix")
        if mixed and mixed.count(0) == len(mixed):
            left = decode_pcm_bytes(source, track, start, end, "left")
            if left and left.count(0) != len(left):
                if stats is not None:
                    stats["recovered_windows"] = stats.get("recovered_windows", 0) + 1
                return boost_quiet_pcm(left, stats) if quiet_boost else left
        return boost_quiet_pcm(mixed, stats) if quiet_boost else mixed
    audio_filter = AUDIO_CHANNELS[audio_channel] + "aresample=async=1:first_pts=0"
    result = run_local_stage("audio decoding",
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
         "-threads", "1", "-ss", f"{start:.6f}", "-i", str(source), "-map", f"0:a:{track}",
         "-vn", "-sn", "-dn", "-t", f"{end - start:.6f}",
         "-af", audio_filter, "-ac", "1", "-ar", str(RATE),
         "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40, check=True,
    )
    if len(result.stdout) > 2 * RATE * (end - start + 1):
        raise ValueError("Decoded audio exceeded its window")
    return boost_quiet_pcm(result.stdout, stats) if quiet_boost else result.stdout


def decode_pcm(source, track, start, end, audio_channel="mix", stats=None, quiet_boost=False):
    import numpy as np
    return np.frombuffer(decode_pcm_bytes(source, track, start, end, audio_channel, stats=stats, quiet_boost=quiet_boost), dtype="<i2").astype(np.float32) / 32768


def cpp_cues(data, start, end, left, right):
    """Validate native word timestamps and combine owned words into readable cues."""
    if data.get("model", {}).get("multilingual") is not False or data.get("params", {}).get("language") != "en":
        raise ValueError("Use an English-only whisper.cpp model")
    entries = data.get("transcription")
    if not isinstance(entries, list) or len(entries) > 10000:
        raise ValueError("Invalid native transcription result")
    if entries and data.get("result", {}).get("language") != "en":
        raise ValueError("Unexpected native transcription language")
    words = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        offsets = item.get("offsets")
        if not isinstance(offsets, dict):
            continue
        a, b = offsets.get("from"), offsets.get("to")
        if type(a) is not int or type(b) is not int or b <= a:
            continue
        a, b = start + a / 1000, start + b / 1000
        raw = item.get("text")
        if not isinstance(raw, str) or a < start - .05 or b > end + .05 or not left <= (a + b) / 2 < right:
            continue
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
        if not text:
            continue
        a, b = max(left, a), min(right, b)
        if words and (len(" ".join(w[2] for w in words)) + len(text) + 1 > 48 or b - words[0][0] > 5):
            yield words[0][0], words[-1][1], " ".join(w[2] for w in words)
            words = []
        words.append((a, b, text))
    if words:
        yield words[0][0], words[-1][1], " ".join(w[2] for w in words)


def native_segments(args, source, output, duration, finished=lambda _, **kwargs: None, stats=None):
    # The native engine is optional and expressly pre-provisioned by the caller.
    # No downloads, services or additional default dependencies.
    cli = Path(args.whisper_cli).resolve(strict=True)
    model = Path(args.model).resolve(strict=True)
    vad = Path(args.vad_model).resolve(strict=True)
    if not all(p.is_file() for p in (cli, model, vad)) or not os.access(cli, os.X_OK):
        raise ValueError("Provide local whisper-cli, English-only GGML model and VAD files")
    _, beam = PROFILES[args.profile]
    # Native decoding has a larger memory footprint. Always limit it to a
    # 24s core plus overlap even in the balanced mode.
    verified_model = False
    for start, end, left, right in windows(duration, 24):
        pcm = decode_pcm_bytes(source, args.audio_track, start, end, args.audio_channel, stats=stats, quiet_boost=args.quiet_boost)
        if not pcm:
            finished(right)
            continue
        # Retain the first actual native invocation even on silence: it checks
        # that the requested executable/model is usable and English-only.
        # Only exact zero PCM (including context) is then safe to skip.
        silent = pcm.count(0) == len(pcm)
        if verified_model and silent:
            finished(right, silent=True)
            continue
        with tempfile.TemporaryDirectory(prefix="native-", dir=output) as work:
            path = Path(work)
            wav = path / "window.wav"
            with wave.open(str(wav), "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(RATE)
                stream.writeframes(pcm)
            result = path / "words"
            run_local_stage("native inference",
                [str(cli), "-m", str(model), "-f", str(wav), "-l", "en", "-t", str(args.native_threads),
                 "-bs", str(beam), "-ng", "--vad", "-vm", str(vad), "-nf", "-mc", "0",
                 "-ml", "1", "-sow", "-oj", "-of", str(result)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=180, check=True,
            )
            with (path / "words.json").open("rb") as stream:
                raw = stream.read(1_000_001)
            if len(raw) > 1_000_000:
                raise ValueError("Native result exceeded its window limit")
            for cue in cpp_cues(json.loads(raw), start, end, left, right):
                if not silent:
                    yield cue
            verified_model = True
        finished(right)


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


def time_budget(duration, backend="faster-whisper"):
    """Scale a default local-only deadline with the input; never unbounded."""
    if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION:
        raise ValueError("Invalid media duration")
    factor = 2.5 if backend == "whispercpp" else 1
    return min(MAX_TIMEOUT, max(900, math.ceil(duration * factor + 120)))


def staging_filesystem_type(output):
    """Confirm the PCM workspace is not a RAM-backed filesystem."""
    try:
        result = subprocess.run(["stat", "-f", "-c", "%T", "--", str(output)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=True, text=True)
        kind = result.stdout.strip().lower()
    except (OSError, subprocess.SubprocessError):
        raise TranscriptionStageError("PCM staging", "requires verified disk-backed workspace") from None
    if not kind or kind in {"tmpfs", "ramfs", "devtmpfs", "hugetlbfs"}:
        raise TranscriptionStageError("PCM staging", "requires verified disk-backed workspace")
    return kind


def staging_disk_free(output):
    try:
        return shutil.disk_usage(output).free
    except OSError:
        raise TranscriptionStageError("PCM staging", "disk I/O failure") from None


def staged_pcm_budget(duration, core, output, reserve_mib=STAGING_RESERVE_MIB):
    """Worst-case bounded PCM bytes, including overlap and decoder tolerance."""
    staging_filesystem_type(output)
    budget = sum(math.ceil((end - start + 1) * RATE) * 2
                 for start, end, _, _ in windows(duration, core))
    if staging_disk_free(output) < budget + reserve_mib * 1024**2:
        raise TranscriptionStageError("PCM staging", "insufficient remaining disk headroom")
    return budget


def advise_pcm_cache_away(stream):
    """Best-effort page-cache advice for private staged PCM, not RAM credit."""
    if not hasattr(os, "posix_fadvise") or not hasattr(os, "POSIX_FADV_DONTNEED"):
        return False
    try:
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        return True
    except OSError:
        return False


def stage_pcm_windows(args, source, duration, core, directory, stats=None, *, prepared=None):
    """Decode the same bounded windows before loading the local model.

    Staging avoids concurrent FFmpeg and model RSS. No whole-media PCM is
    held in RAM; only nonzero windows are written to the private workspace.
    """
    reserve_mib = getattr(args, "staging_reserve_mib", STAGING_RESERVE_MIB)
    if getattr(args, "staged_vad", False):
        reserve_mib += VAD_METADATA_RESERVE_MIB
    budget = staged_pcm_budget(duration, core, directory, reserve_mib)
    entries = []
    written = 0
    advised = 0
    for index, (start, end, _, right) in enumerate(windows(duration, core)):
        pcm = decode_pcm_bytes(source, args.audio_track, start, end, args.audio_channel,
                               stats=stats, quiet_boost=args.quiet_boost)
        if not pcm:
            entries.append((None, 0, False))
        elif pcm.count(0) == len(pcm):
            entries.append((None, 0, True))
        else:
            length = len(pcm)
            if length % 2 or written + length > budget:
                raise TranscriptionStageError("PCM staging", "window data mismatch")
            if staging_disk_free(directory) < reserve_mib * 1024**2 + length:
                raise TranscriptionStageError("PCM staging", "insufficient remaining disk headroom")
            path = directory / f"{index}.pcm"
            try:
                with path.open("xb") as stream:
                    if stream.write(pcm) != length:
                        raise TranscriptionStageError("PCM staging", "window data mismatch")
                    stream.flush()
                    # Delayed allocation can fail here (e.g. ENOSPC/EIO).
                    # A durable write is required before model inference.
                    os.fsync(stream.fileno())
                    # Only cache eviction is advisory, never the disk write.
                    if advise_pcm_cache_away(stream):
                        advised += 1
            except OSError:
                raise TranscriptionStageError("PCM staging", "disk I/O failure") from None
            written += length
            entries.append((path, length, False))
        # The window's decode (and any required durable disk write) has
        # completed. This is preparation, not recognition or output publish.
        if prepared is not None:
            prepared(right)
    if stats is not None:
        stats["staged_pcm_bytes"] = written
        stats["staged_pcm_windows"] = sum(path is not None for path, _, _ in entries)
        stats["staged_pcm_cache_advised_windows"] = advised
    return entries



# This experiment reproduces the pinned faster-whisper VAD path, including
# its private timestamp restoration API. Unsupported versions are not assumed
# compatible. The ordinary backend never takes this path without opt-in.
VAD_RUNTIME_VERSION = "1.2.1"
VAD_PLAN_MAX_BYTES = 4 * 1024**2
VAD_METADATA_RESERVE_MIB = 8
VAD_MAX_CHUNKS = 512
VAD_MAX_WINDOWS = math.ceil(MAX_DURATION / min(p[0] for p in PROFILES.values()))
VAD_MAX_PCM_BYTES = 2 * RATE * (WINDOW + 2 * OVERLAP + 1)


def check_staged_vad_runtime():
    try:
        version = importlib.metadata.version("faster-whisper")
    except importlib.metadata.PackageNotFoundError:
        version = None
    if version != VAD_RUNTIME_VERSION:
        raise ValueError(f"Staged VAD requires faster-whisper {VAD_RUNTIME_VERSION}")


def read_vad_json(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(VAD_PLAN_MAX_BYTES + 1)
        if len(raw) > VAD_PLAN_MAX_BYTES:
            raise ValueError("oversized plan")
        return json.loads(raw)
    except (OSError, ValueError, RecursionError):
        raise TranscriptionStageError("VAD staging", "invalid plan") from None


def validate_vad_requests(rows):
    if not isinstance(rows, list) or len(rows) > VAD_MAX_WINDOWS:
        raise TranscriptionStageError("VAD staging", "invalid plan")
    previous = -1
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise TranscriptionStageError("VAD staging", "invalid plan")
        index, length = row
        if (type(index) is not int or not previous < index < VAD_MAX_WINDOWS
                or type(length) is not int or not 0 < length <= VAD_MAX_PCM_BYTES or length % 2):
            raise TranscriptionStageError("VAD staging", "invalid plan")
        previous = index
    return rows


def validate_vad_chunks(chunks, samples):
    if not isinstance(chunks, list) or len(chunks) > VAD_MAX_CHUNKS:
        raise TranscriptionStageError("VAD staging", "invalid plan")
    previous = 0
    result = []
    for chunk in chunks:
        if not isinstance(chunk, dict) or set(chunk) != {"start", "end"}:
            raise TranscriptionStageError("VAD staging", "invalid plan")
        start, end = chunk["start"], chunk["end"]
        if (type(start) is not int or type(end) is not int
                or not previous <= start < end <= samples):
            raise TranscriptionStageError("VAD staging", "invalid plan")
        result.append({"start": start, "end": end})
        previous = end
    return result


def vad_stage_worker(directory, reserve_mib):
    """Disposable child: read only bounded numbered PCM files and emit ranges."""
    check_staged_vad_runtime()
    import numpy as np
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    requests = validate_vad_requests(read_vad_json(directory / "vad-request.json"))
    records = []
    for index, length in requests:
        with (directory / f"{index}.pcm").open("rb") as stream:
            pcm = stream.read(length + 1)
            if len(pcm) != length:
                raise TranscriptionStageError("VAD staging", "invalid plan")
            # Reading the private file can fault its clean pages back into the
            # container cache. Drop that cache before moving to the next window;
            # recognition will read its own bounded window later.
            advise_pcm_cache_away(stream)
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        chunks = get_speech_timestamps(samples, VadOptions())
        # The pinned implementation may return NumPy integer scalars.
        # Reject booleans and fractional values rather than truncating them.
        try:
            if any(isinstance(c[k], (bool, np.bool_)) for c in chunks for k in ("start", "end")):
                raise TypeError("boolean range")
            chunks = [{k: operator.index(c[k]) for k in ("start", "end")} for c in chunks]
        except (TypeError, KeyError):
            raise TranscriptionStageError("VAD staging", "invalid plan") from None
        records.append([index, validate_vad_chunks(chunks, length // 2)])
        del pcm, samples
    encoded = json.dumps(records, separators=(",", ":")).encode("ascii")
    if len(encoded) > VAD_PLAN_MAX_BYTES:
        raise TranscriptionStageError("VAD staging", "invalid plan")
    if staging_disk_free(directory) < reserve_mib * 1024**2 + len(encoded):
        raise TranscriptionStageError("PCM staging", "insufficient remaining disk headroom")
    with (directory / "vad-result.json").open("xb") as stream:
        if stream.write(encoded) != len(encoded):
            raise TranscriptionStageError("VAD staging", "invalid plan")
        stream.flush()
        os.fsync(stream.fileno())


def stage_vad_plan(entries, directory, duration, reserve_mib=STAGING_RESERVE_MIB):
    """Wait for the VAD child to exit before loading recognition weights."""
    requests = []
    for index, (path, length, _silent) in enumerate(entries):
        if path is not None:
            if path != directory / f"{index}.pcm":
                raise TranscriptionStageError("VAD staging", "invalid plan")
            requests.append([index, length])
    validate_vad_requests(requests)
    if not requests:
        return {}
    if staging_disk_free(directory) < (reserve_mib + VAD_METADATA_RESERVE_MIB) * 1024**2:
        raise TranscriptionStageError("PCM staging", "insufficient remaining disk headroom")
    with (directory / "vad-request.json").open("x", encoding="ascii") as stream:
        json.dump(requests, stream)
    # No new session: the existing supervisor can terminate this child with
    # the worker group, and counts its RSS in the same process-tree cap.
    run_local_stage("VAD staging",
        [sys.executable, str(Path(__file__).resolve()), "--_vad-stage-worker", str(directory), str(reserve_mib)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=time_budget(duration), check=True,
    )
    rows = read_vad_json(directory / "vad-result.json")
    if not isinstance(rows, list) or len(rows) != len(requests):
        raise TranscriptionStageError("VAD staging", "invalid plan")
    plan = {}
    for request, row in zip(requests, rows, strict=True):
        index, length = request
        if not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int or row[0] != index:
            raise TranscriptionStageError("VAD staging", "invalid plan")
        plan[index] = validate_vad_chunks(row[1], length // 2)
    (directory / "vad-request.json").unlink()
    (directory / "vad-result.json").unlink()
    return plan


def reclaim_staged_vad_heap():
    """Best-effort release of unused allocator pages between recognition cores."""
    import gc

    try:
        gc.collect()
    except Exception:
        pass  # reclamation must never change the transcription outcome
    if sys.platform != "linux":
        return False
    try:
        import ctypes

        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        return bool(trim(0))
    except Exception:
        return False


def faster_whisper_segments(args, source, duration, finished=lambda _, **kwargs: None, stats=None, output=None, *, phase_changed=None):
    # Pre-provisioned tokenizer is required: the SDK otherwise can request it.
    required = ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")
    model_path = Path(args.model).resolve()
    if not model_path.is_dir() or any(not (model_path / name).is_file() for name in required):
        raise ValueError("A complete local CTranslate2 model is required")
    core, beam = PROFILES[args.profile]
    staged = bool(getattr(args, "staged_pcm", False))
    split_vad = bool(getattr(args, "staged_vad", False))
    if split_vad:
        if not staged:
            raise ValueError("Staged VAD requires staged PCM")
        check_staged_vad_runtime()
    if staged and output is None:
        raise ValueError("Staged PCM requires a private worker output directory")
    try:
        workspace = tempfile.TemporaryDirectory(prefix="staged-pcm-", dir=output) if staged else nullcontext(None)
    except OSError:
        raise TranscriptionStageError("PCM staging", "disk I/O failure") from None
    with workspace as directory:
        progress_args = {}
        if staged and getattr(args, "progress", False):
            progress_args["prepared"] = lambda seconds: local_progress(output, seconds, phase="staging")
        entries = stage_pcm_windows(args, source, duration, core, Path(directory), stats=stats, **progress_args) if staged else None
        # Fully decoded exact-zero PCM needs no recognizer. Do not treat empty
        # decodes as silence, skip quiet nonzero audio, or use this shortcut
        # when model artifacts are empty. The ordinary setup path is unchanged.
        if (entries is not None and all(path is None and silent for path, _, silent in entries)
                and all((model_path / name).stat().st_size > 0 for name in required)):
            for (_, _, _, right), _entry in zip(windows(duration, core), entries, strict=True):
                finished(right, silent=True)
            return
        vad_plan = None
        if split_vad:
            if phase_changed is not None:
                phase_changed("vad_preparation")
            vad_plan = stage_vad_plan(entries, Path(directory), duration,
                                      getattr(args, "staging_reserve_mib", STAGING_RESERVE_MIB))
            if stats is not None:
                stats["staged_vad_windows"] = len(vad_plan)
                stats["staged_vad_chunks"] = sum(len(chunks) for chunks in vad_plan.values())
        # Import/load the model only after all disposable decoder subprocesses
        # have exited. That is the point of the staged mode's lower peak.
        if phase_changed is not None:
            phase_changed("model_load")
        from faster_whisper import WhisperModel

        model = WhisperModel(str(model_path), device="cpu", compute_type="int8",
                             cpu_threads=1, num_workers=1, local_files_only=True)
        if list(model.supported_languages) != ["en"]:
            raise ValueError("Use an English-only model (base.en recommended)")
        if split_vad and model.feature_extractor.sampling_rate != RATE:
            raise ValueError("Staged VAD requires a 16 kHz model")
        if phase_changed is not None:
            phase_changed("recognition" if staged else "recognition_and_decode")
        for index, (start, end, left, right) in enumerate(windows(duration, core)):
            if entries is not None:
                path, length, silent = entries[index]
                if path is None:
                    if silent:
                        finished(right, silent=True)
                    else:
                        finished(right)
                    continue
                import numpy as np
                try:
                    with path.open("rb") as stream:
                        pcm = stream.read(length + 1)
                    if len(pcm) != length:
                        raise TranscriptionStageError("PCM staging", "window data mismatch")
                    path.unlink()
                except OSError:
                    raise TranscriptionStageError("PCM staging", "disk I/O failure") from None
                samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
            else:
                samples = decode_pcm(source, args.audio_track, start, end, args.audio_channel, stats=stats, quiet_boost=args.quiet_boost)
            if not samples.size:
                finished(right)
                continue
            # Never drop quiet speech on an amplitude threshold.
            if not samples.any():
                finished(right, silent=True)
                continue
            if vad_plan is not None:
                from faster_whisper.vad import collect_chunks
                from faster_whisper.transcribe import restore_speech_timestamps

                chunks = vad_plan[index]
                audio_chunks, _ = collect_chunks(samples, chunks)
                samples = np.concatenate(audio_chunks, axis=0)
            segments, _ = model.transcribe(
                samples, language="en", task="transcribe", beam_size=beam,
                vad_filter=vad_plan is None, word_timestamps=True, temperature=0,
                condition_on_previous_text=False, no_speech_threshold=0.6,
                log_prob_threshold=-1.0, compression_ratio_threshold=2.4,
            )
            if vad_plan is not None:
                segments = restore_speech_timestamps(segments, chunks, RATE)
            yield from owned_cues(segments, start, end, left, right)
            if vad_plan is not None:
                # These buffers belong only to the finished staged core. In
                # particular audio_chunks can retain views of the original
                # PCM even after concatenating the speech into samples.
                del segments, samples, pcm, audio_chunks, chunks
                trimmed = reclaim_staged_vad_heap()
                if stats is not None:
                    stats["staged_vad_heap_reclaims"] = stats.get("staged_vad_heap_reclaims", 0) + 1
                    stats["staged_vad_heap_trims"] = stats.get("staged_vad_heap_trims", 0) + int(trimmed)
            finished(right)


VOSK_MODEL_FILES = ("am/final.mdl", "conf/model.conf", "conf/mfcc.conf",
                    "graph/HCLr.fst", "graph/Gr.fst", "graph/disambig_tid.int",
                    "graph/phones/word_boundary.int", "ivector/final.dubm", "ivector/final.ie",
                    "ivector/final.mat", "ivector/global_cmvn.stats", "ivector/online_cmvn.conf",
                    "ivector/splice.conf")


def vosk_owned_cues(words, start, end, left, right):
    """Bounded, validated word times; context words have one owner."""
    pending = []
    for word in words:
        if not isinstance(word, dict) or not isinstance(word.get("word"), str):
            continue
        a, b = word.get("start"), word.get("end")
        if type(a) not in (int, float) or type(b) not in (int, float):
            continue
        if not math.isfinite(a) or not math.isfinite(b) or a < 0 or b <= a:
            continue
        a, b = start + a, start + b
        if b > end + .05 or not left <= (a + b) / 2 < right:
            continue
        a, b = max(left, a), min(right, b)
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", word["word"]).strip()
        if not text or b <= a or (pending and a < pending[-1][1] - .05):
            continue
        if pending and (len(pending) >= 12 or b - pending[0][0] > 5 or a - pending[-1][1] > 1.2):
            yield pending[0][0], pending[-1][1], " ".join(w[2] for w in pending)
            pending = []
        pending.append((a, b, text))
    if pending:
        yield pending[0][0], pending[-1][1], " ".join(w[2] for w in pending)


def vosk_result_words(raw):
    if not isinstance(raw, str) or len(raw) > 512 * 1024:
        raise TranscriptionStageError("local ASR inference", "invalid result")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise TranscriptionStageError("local ASR inference", "invalid result") from None
    if not isinstance(data, dict):
        raise TranscriptionStageError("local ASR inference", "invalid result")
    words = data.get("result", [])
    text = data.get("text", "")
    if (not isinstance(words, list) or len(words) > 1500 or
            not isinstance(text, str) or (text.strip() and not words)):
        raise TranscriptionStageError("local ASR inference", "invalid result")
    return words


def vosk_segments(args, source, duration, finished=lambda _, **kwargs: None, stats=None, output=None, *, phase_changed=None):
    """Explicit local English Vosk candidate; bounded windows and no downloads."""
    model_path = Path(args.model).resolve()
    if not model_path.is_dir() or any(not (model_path / f).is_file() or
                                      (model_path / f).stat().st_size <= 0 for f in VOSK_MODEL_FILES):
        raise ValueError("A complete local small English Vosk model is required")
    core = PROFILES[args.profile][0]
    staged = bool(getattr(args, "staged_pcm", False))
    if staged and output is None:
        raise ValueError("Staged PCM requires a private worker output directory")
    try:
        workspace = tempfile.TemporaryDirectory(prefix="staged-pcm-", dir=output) if staged else nullcontext(None)
    except OSError:
        raise TranscriptionStageError("PCM staging", "disk I/O failure") from None
    with workspace as directory:
        progress_args = {}
        if staged and getattr(args, "progress", False):
            progress_args["prepared"] = lambda seconds: local_progress(output, seconds, phase="staging")
        entries = stage_pcm_windows(args, source, duration, core, Path(directory), stats=stats, **progress_args) if staged else None
        # An entirely silent/empty staged recording requires no recognizer.
        # All windows have already been decoded, so confirm their source time
        # without importing the optional runtime or loading the model.
        if entries is not None and all(path is None for path, _, _ in entries):
            for (_, _, _, right), (_, _, silent) in zip(windows(duration, core), entries, strict=True):
                finished(right, silent=silent)
            return
        if phase_changed is not None:
            phase_changed("model_load")
        from vosk import KaldiRecognizer, Model, SetLogLevel

        SetLogLevel(-1)
        model = Model(str(model_path))
        if phase_changed is not None:
            phase_changed("recognition" if staged else "recognition_and_decode")
        for index, (start, end, left, right) in enumerate(windows(duration, core)):
            if entries is not None:
                path, length, silent = entries[index]
                if path is None:
                    finished(right, silent=silent)
                    continue
                try:
                    with path.open("rb") as stream:
                        pcm = stream.read(length + 1)
                    if len(pcm) != length:
                        raise TranscriptionStageError("PCM staging", "window data mismatch")
                    path.unlink()
                except OSError:
                    raise TranscriptionStageError("PCM staging", "disk I/O failure") from None
            else:
                pcm = decode_pcm_bytes(source, args.audio_track, start, end, args.audio_channel,
                                       stats=stats, quiet_boost=args.quiet_boost)
            if not pcm:
                finished(right)
                continue
            if len(pcm) % 2:
                raise TranscriptionStageError("local ASR inference", "invalid result")
            if pcm.count(0) == len(pcm):
                finished(right, silent=True)
                continue
            recognizer = KaldiRecognizer(model, RATE)
            recognizer.SetWords(True)
            words = []
            for offset in range(0, len(pcm), 8000):
                if recognizer.AcceptWaveform(pcm[offset:offset + 8000]):
                    words.extend(vosk_result_words(recognizer.Result()))
                if len(words) > 1500:
                    raise TranscriptionStageError("local ASR inference", "invalid result")
            words.extend(vosk_result_words(recognizer.FinalResult()))
            if len(words) > 1500:
                raise TranscriptionStageError("local ASR inference", "invalid result")
            del recognizer, pcm
            yield from vosk_owned_cues(words, start, end, left, right)
            finished(right)


_PROGRESS_FILES = {"recognition": "progress", "staging": "staging-progress"}


def local_progress(output, seconds, *, phase="recognition"):
    """Publish confirmed time separately for staged decode and recognition."""
    filename = _PROGRESS_FILES[phase]
    path = output / (filename + ".tmp")
    path.write_text(str(seconds), encoding="ascii")
    path.replace(output / filename)


def read_local_progress(output, duration, previous, *, phase="recognition"):
    try:
        with (output / _PROGRESS_FILES[phase]).open("r", encoding="ascii") as stream:
            value = float(stream.read(64))
    except (OSError, ValueError):
        return previous
    if not math.isfinite(value) or not previous < value <= duration:
        return previous
    return value


_WORKER_PHASES = frozenset({"probe", "audio_preparation", "vad_preparation", "model_load", "recognition", "recognition_and_decode", "finalize"})


def local_worker_phase(output, phase):
    """A fixed private phase marker, independent of the progress counters."""
    if phase not in _WORKER_PHASES:
        raise ValueError("Unknown transcription phase")
    marker = output / "worker-phase.tmp"
    marker.write_text(phase, encoding="ascii")
    marker.replace(output / "worker-phase")


def read_worker_phase(output):
    try:
        with (output / "worker-phase").open(encoding="ascii") as stream:
            phase = stream.read(64).strip()
    except (OSError, UnicodeError):
        return None
    return phase if phase in _WORKER_PHASES else None


def sampled_phase(before, after):
    """Attribute a sampled observation only to a stable phase label."""
    return (before if before == after and before in _WORKER_PHASES else
            "transition" if before != after else "startup_or_unknown")


def record_phase_memory(samples, before, after, rss, available):
    phase = sampled_phase(before, after)
    row = samples.setdefault(phase, {"peak_bytes": 0, "min_available_mib": None, "samples": 0})
    row["peak_bytes"] = max(row["peak_bytes"], rss)
    row["samples"] += 1
    if available is not None:
        previous = row["min_available_mib"]
        row["min_available_mib"] = available if previous is None else min(previous, available)


def phase_memory_report(samples):
    return {phase: {"sampled_tree_peak_mib": round(row["peak_bytes"] / 1024**2, 1),
                    "minimum_raw_headroom_mib": None if row["min_available_mib"] is None else round(row["min_available_mib"], 1),
                    "samples": row["samples"]}
            for phase, row in samples.items()}


def worker(args, output):
    source = Path(args.source).resolve(strict=True)
    if not source.is_file():
        raise ValueError("Choose a regular local media file")
    phase_changed = (lambda phase: local_worker_phase(output, phase)) if args.progress or getattr(args, "stage_memory", False) else None
    if phase_changed is not None:
        phase_changed("probe")
    duration, channels = probe_audio(source, args.audio_track, args.max_duration, args.audio_channel)
    if phase_changed is not None:
        phase_changed("audio_preparation" if getattr(args, "staged_pcm", False) else "recognition_and_decode")
    silent_windows = 0
    channel_stats = {"recovered_windows": 0, "boosted_windows": 0, "max_boost_db": 0}

    def finished(seconds, *, silent=False):
        nonlocal silent_windows
        if silent:
            silent_windows += 1
        if args.progress:
            local_progress(output, seconds)
    if args.backend == "whispercpp":
        cues = native_segments(args, source, output, duration, finished, stats=channel_stats)
    elif args.backend == "vosk":
        cues = vosk_segments(args, source, duration, finished, stats=channel_stats, output=output, phase_changed=phase_changed)
    else:
        cues = faster_whisper_segments(args, source, duration, finished, stats=channel_stats, output=output, phase_changed=phase_changed)
    # Files remain hidden in the temporary workspace until the supervisor
    # verifies success. A timeout/overflow never publishes partial sidecars.
    with (output / "captions.srt").open("w", encoding="utf-8") as srt, \
         (output / "transcript.txt").open("w", encoding="utf-8") as txt:
        count = write_cues(cues, srt, txt)
    if phase_changed is not None:
        phase_changed("finalize")
    # Use a private metrics file; native libraries may write arbitrary console warnings.
    import resource
    (output / "metrics.json").write_text(json.dumps({"duration": duration, "cues": count, "silent_windows_skipped": silent_windows,
                      "inference_threads": args.native_threads if args.backend == "whispercpp" else 1,
                      "audio_channel": args.audio_channel, "input_channels": channels,
                      "recovered_windows": channel_stats["recovered_windows"],
                      "quiet_boost": args.quiet_boost, "boosted_windows": channel_stats["boosted_windows"],
                      "max_boost_db": channel_stats["max_boost_db"],
                      "staged_pcm_windows": channel_stats.get("staged_pcm_windows", 0),
                      "staged_pcm_bytes": channel_stats.get("staged_pcm_bytes", 0),
                      "staged_pcm_cache_advised_windows": channel_stats.get("staged_pcm_cache_advised_windows", 0),
                      **({"staged_vad_windows": channel_stats.get("staged_vad_windows", 0),
                          "staged_vad_chunks": channel_stats.get("staged_vad_chunks", 0),
                          "staged_vad_heap_reclaims": channel_stats.get("staged_vad_heap_reclaims", 0),
                          "staged_vad_heap_trims": channel_stats.get("staged_vad_heap_trims", 0)} if getattr(args, "staged_vad", False) else {}),
                      "worker_peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                      "child_peak_mib": round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1)}), encoding="utf-8")


def terminate(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


CGROUP_MEMORY_ROOT = Path("/sys/fs/cgroup")


def _cgroup_path_parts(path):
    if not path.startswith("/"):
        return None
    parts = tuple(part for part in path.split("/") if part)
    return None if any(part in (".", "..") for part in parts) else parts


def _mountinfo_path(token):
    # Linux mountinfo escapes whitespace and backslashes as octal sequences.
    return re.sub(r"\\(040|011|012|134)", lambda match: chr(int(match.group(1), 8)), token)


def _cgroup_mount_roots(roots, mountinfo):
    result = {}
    for line in (mountinfo or "").splitlines():
        before, separator, after = line.partition(" - ")
        if not separator:
            continue
        fields, tail = before.split(), after.split()
        if len(fields) < 5 or len(tail) < 3:
            continue
        kind = ("v2" if tail[0] == "cgroup2" else "v1"
                if tail[0] == "cgroup" and "memory" in tail[2].split(",") else None)
        if kind is None or Path(_mountinfo_path(fields[4])) != roots[kind]:
            continue
        components = _cgroup_path_parts(_mountinfo_path(fields[3]))
        if components is not None:
            result[kind] = components
    return result


def _cgroup_memory_paths(root, membership=None, mountinfo=None):
    """Visible leaf-to-root memory-controller paths; never escape the mount."""
    root = Path(root)
    if root == CGROUP_MEMORY_ROOT:
        if membership is None:
            try:
                membership = Path("/proc/self/cgroup").read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                membership = ""
        # A namespace-relative root needs no mount translation. Avoid
        # parsing a potentially large mount table on every watchdog poll.
        nested = any(len(parts) == 3 and parts[2].strip("/") and
                     (not parts[1] or "memory" in parts[1].split(","))
                     for parts in (line.split(":", 2) for line in membership.splitlines()))
        if mountinfo is None and nested:
            try:
                mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                mountinfo = ""
    roots = {"v2": root, "v1": root / "memory"}
    mount_roots = _cgroup_mount_roots(roots, mountinfo)
    leaves = dict(roots)
    for line in (membership or "").splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        _, controllers, path = fields
        kind = "v2" if not controllers else "v1" if "memory" in controllers.split(",") else None
        components = _cgroup_path_parts(path)
        if kind is None or components is None:
            continue
        mount_root = mount_roots.get(kind, ())
        if mount_root and components[:len(mount_root)] == mount_root:
            components = components[len(mount_root):]
        # A cgroup namespace can already express the path relative to its
        # mount root. In either case only descend within the known mount.
        leaves[kind] = roots[kind].joinpath(*components)
    for kind in ("v2", "v1"):
        directory = leaves[kind]
        while True:
            yield kind, directory
            if directory == roots[kind]:
                break
            directory = directory.parent


def _cgroup_memory_reading(root=CGROUP_MEMORY_ROOT, *, membership=None, mountinfo=None):
    """Return the tightest finite *raw* ancestor budget and its stat file.

    A visible finite limit with unreadable/malformed usage is unknown, not
    permission to use a more generous ancestor. Cache is never subtracted.
    """
    best = None
    for kind, directory in _cgroup_memory_paths(root, membership, mountinfo):
        limit_name, used_name = (("memory.max", "memory.current") if kind == "v2"
                                 else ("memory.limit_in_bytes", "memory.usage_in_bytes"))
        try:
            raw_limit = (directory / limit_name).read_text(encoding="ascii").strip()
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            return None
        if raw_limit == "max":
            continue
        try:
            cap = int(raw_limit)
        except ValueError:
            return None
        if cap < 0:
            return None
        if cap >= 2**60:  # The cgroup-v1 unlimited sentinel is not a budget.
            continue
        try:
            usage = int((directory / used_name).read_text(encoding="ascii"))
        except (OSError, ValueError, UnicodeError):
            return None
        if usage < 0:
            return None
        remaining = max(0, cap - usage)
        if best is None or remaining < best[0]:
            best = (remaining, directory / "memory.stat")
    return best


def cgroup_available_mib(root=CGROUP_MEMORY_ROOT, *, membership=None, mountinfo=None):
    """Read the smallest visible finite remaining cgroup budget (v2/v1)."""
    reading = _cgroup_memory_reading(root, membership=membership, mountinfo=mountinfo)
    return None if reading is None else reading[0] / 1024**2


def memory_abort_detail(available, rss, root=CGROUP_MEMORY_ROOT, *, membership=None, mountinfo=None):
    """Diagnostic only: describe the tightest visible cgroup; no cache credit."""
    parts = [f"available={available:.1f} MiB", f"worker_tree={rss / 1024**2:.1f} MiB"]
    reading = _cgroup_memory_reading(root, membership=membership, mountinfo=mountinfo)
    if reading is not None:
        path = reading[1]
        try:
            stats = {}
            with path.open(encoding="ascii") as stream:
                for line in stream:
                    fields = line.split()
                    if len(fields) == 2 and fields[0] in {"anon", "file", "inactive_file", "total_rss", "total_cache", "total_inactive_file"}:
                        stats[fields[0]] = int(fields[1])
            for label, names in (("anon", ("anon", "total_rss")), ("file", ("file", "total_cache")),
                                 ("inactive_file", ("inactive_file", "total_inactive_file"))):
                value = next((stats[name] for name in names if name in stats and stats[name] >= 0), None)
                if value is not None:
                    parts.append(f"{label}={value / 1024**2:.1f} MiB")
        except (OSError, ValueError, UnicodeError):
            pass
    return ", ".join(parts)


def _requires_container_headroom():
    return any(os.environ.get(k) for k in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_ID", "RAILWAY_SERVICE_ID"))


def _check_worker_memory(available, rss, memory_mib, *, had_finite_budget=False):
    if available is None and (had_finite_budget or _requires_container_headroom()):
        raise RuntimeError("Transcription stopped: unable to establish container memory headroom")
    if available is not None and available < 128:
        raise RuntimeError(
            "Transcription stopped to preserve container memory headroom ("
            + memory_abort_detail(available, rss) + ")"
        )
    if rss > memory_mib * 1024**2:
        raise RuntimeError(f"Transcription stopped at configured memory threshold (worker_tree={rss / 1024**2:.1f} MiB; cap={memory_mib} MiB)")


def check_headroom(memory_mib):
    available = cgroup_available_mib()
    if available is not None and available < memory_mib + 128:
        raise RuntimeError(f"Insufficient container memory headroom (available {available:.1f} MiB; "
                           f"required {memory_mib + 128:.1f} MiB)")
    if available is None and _requires_container_headroom():
        raise RuntimeError("Unable to establish container memory headroom")
    return available


def preflight(args, source, dest):
    """Read-only local setup check; no speech inference, files, or model load."""
    if getattr(args, "staged_vad", False):
        check_staged_vad_runtime()
    for binary in ("ffmpeg", "ffprobe"):
        if not shutil.which(binary):
            raise RuntimeError(f"Required local executable is missing: {binary}")
    for module in ("psutil",) + (("faster_whisper", "numpy") if args.backend == "faster-whisper" else ("vosk",) if args.backend == "vosk" else ()):
        if importlib.util.find_spec(module) is None:
            raise RuntimeError(f"Required local Python module is missing: {module}")
    if args.backend == "whispercpp":
        cli = Path(args.whisper_cli).resolve(strict=True)
        paths = [Path(args.model), Path(args.vad_model)]
        if not cli.is_file() or not os.access(cli, os.X_OK):
            raise ValueError("Provide an executable local whisper-cli")
    else:
        model = Path(args.model)
        required = VOSK_MODEL_FILES if args.backend == "vosk" else ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")
        paths = [model / name for name in required]
    if any(not path.is_file() or path.stat().st_size <= 0 for path in paths):
        raise ValueError("Required local model files are missing or empty")
    if not os.access(dest, os.W_OK):
        raise ValueError("Output directory is not writable")
    duration, channels = probe_audio(source, args.audio_track, args.max_duration, args.audio_channel)
    available = check_headroom(args.memory_mib)
    core, beam = PROFILES[args.profile]
    if args.backend == "whispercpp":
        core = 24
    if args.backend == "vosk":
        beam = None  # Vosk's model owns its decoder parameters.
    staged = bool(getattr(args, "staged_pcm", False))
    reserve_mib = getattr(args, "staging_reserve_mib", STAGING_RESERVE_MIB)
    split_vad = bool(getattr(args, "staged_vad", False))
    if split_vad:
        reserve_mib += VAD_METADATA_RESERVE_MIB
    staging_budget = staged_pcm_budget(duration, core, dest, reserve_mib) if staged else None
    return {"status": "preflight_passed", "staged_pcm": staged, "staging_max_bytes": staging_budget, "model_loaded": False,
            **({"staged_vad": True, "vad_metadata_reserve_mib": VAD_METADATA_RESERVE_MIB} if split_vad else {}),
            "backend": args.backend, "profile": args.profile, "audio_track": args.audio_track,
            "audio_channel": args.audio_channel, "input_channels": channels, "quiet_boost": args.quiet_boost,
            "duration": duration, "planned_windows": math.ceil(duration / core),
            "core_seconds": core, "beam_size": beam,
            "inference_threads": args.native_threads if args.backend == "whispercpp" else 1,
            "memory_limit_mib": args.memory_mib,
            "available_container_mib": None if available is None else round(available, 1),
            "wall_timeout_seconds": args.timeout if args.timeout is not None else time_budget(duration, args.backend)}


def supervise(args, output):
    import psutil

    env = dict(os.environ, HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
               ORT_DISABLE_TELEMETRY="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    command = [sys.executable, str(Path(__file__).resolve()), str(Path(args.source).resolve()),
               "--model", str(Path(args.model).resolve()), "--audio-track", str(args.audio_track),
               "--audio-channel", args.audio_channel,
               "--max-duration", str(args.max_duration), "--profile", args.profile, "--backend", args.backend, "--worker-output", str(output)]
    if getattr(args, "staged_pcm", False):
        command.extend(["--staged-pcm", "--staging-reserve-mib", str(args.staging_reserve_mib)])
    if getattr(args, "staged_vad", False):
        command.append("--staged-vad")
    if args.progress:
        command.append("--progress")
    stage_memory = args.progress or getattr(args, "stage_memory", False)
    if stage_memory and not args.progress:
        command.append("--stage-memory")
    if args.quiet_boost:
        command.append("--quiet-boost")
    if args.backend == "whispercpp":
        command.extend(["--whisper-cli", str(Path(args.whisper_cli).resolve()),
                        "--vad-model", str(Path(args.vad_model).resolve()),
                        "--native-threads", str(args.native_threads)])
    # A sampled RSS watchdog is not a kernel hard limit. Leave headroom for
    # other processes on an explicitly limited container, and fail closed.
    admitted_headroom = check_headroom(args.memory_mib)
    duration, _ = probe_audio(Path(args.source).resolve(), args.audio_track, args.max_duration, args.audio_channel)
    timeout = args.timeout if args.timeout is not None else time_budget(duration, args.backend)
    start = time.monotonic()
    peak = 0
    stage_samples = {}
    completed = 0.0
    prepared = 0.0
    next_progress_check = start
    p = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        root = psutil.Process(p.pid)
        while p.poll() is None:
            if time.monotonic() - start >= timeout:
                raise RuntimeError("Transcription timed out; no outputs published")
            marker_before = read_worker_phase(output) if stage_memory else None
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
            try:
                _check_worker_memory(available, rss, args.memory_mib,
                                     had_finite_budget=admitted_headroom is not None)
            except RuntimeError as exc:
                # Report the bounded observed phase first, so a log-length
                # limit cannot hide it after the raw cgroup diagnostics.
                if stage_memory:
                    phase = sampled_phase(marker_before, read_worker_phase(output))
                    raise RuntimeError(f"phase={phase}; {exc}") from exc
                raise
            if stage_memory:
                record_phase_memory(stage_samples, marker_before, read_worker_phase(output), rss, available)
            now = time.monotonic()
            if args.progress and now >= next_progress_check:
                next_progress_check = now + .25
                if getattr(args, "staged_pcm", False):
                    value = read_local_progress(output, duration, prepared, phase="staging")
                    if value > prepared:
                        prepared = value
                        # Never emit a completion percentage for pre-decode.
                        # Recognition and atomic publication are still pending.
                        print(f"Audio preparation: {prepared:.1f}/{duration:.1f}s staged",
                              file=sys.stderr, flush=True)
                value = read_local_progress(output, duration, completed)
                if value > completed:
                    completed = value
                    # Do not report 100% until both final outputs are published.
                    if completed < duration:
                        percent = min(99.9, math.floor(1000 * completed / duration) / 10)
                        print(f"Transcribed {completed:.1f}/{duration:.1f}s ({percent:.1f}%)",
                              file=sys.stderr, flush=True)
            time.sleep(.05)
        if p.returncode:
            reason = WORKER_STAGE_MESSAGES.get(p.returncode, "unknown worker failure")
            raise RuntimeError(
                f"Offline transcription worker failed: {reason} (worker_exit={p.returncode}, "
                f"wall={time.monotonic() - start:.1f}s, peak_tree={peak / 1024**2:.1f} MiB)"
            )
        with (output / "metrics.json").open("rb") as stream:
            report = json.loads(stream.read(4096))
        if max(report["worker_peak_mib"], report["child_peak_mib"]) > args.memory_mib:
            raise RuntimeError("Worker exceeded configured memory threshold")
        report["sampled_tree_peak_mib"] = round(peak / 1024**2, 1)
        if stage_memory:
            report["sampled_stage_memory"] = phase_memory_report(stage_samples)
        report["wall_seconds"] = round(time.monotonic() - start, 2)
        return report
    finally:
        terminate(p)


def request_stop(_signum, _frame):
    # The supervisor's finally block kills its isolated worker group and the
    # temporary output directory is removed before exiting.
    raise KeyboardInterrupt


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 3 and argv[0] == "--_vad-stage-worker":
        try:
            reserve = int(argv[2])
            if not STAGING_RESERVE_MIB <= reserve <= 65536:
                return 1
            vad_stage_worker(Path(argv[1]), reserve)
            return 0
        except (OSError, ValueError, RuntimeError, ImportError):
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Authorized local audio/video file")
    parser.add_argument("--model", required=True, help="Pre-provisioned local English-only model")
    parser.add_argument("--backend", choices=("faster-whisper", "whispercpp", "vosk"), default="faster-whisper")
    parser.add_argument("--whisper-cli", help="Local native whisper-cli executable")
    parser.add_argument("--vad-model", help="Local native GGML VAD model")
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    parser.add_argument("--audio-track", type=int, default=0)
    parser.add_argument("--audio-channel", choices=AUDIO_CHANNELS, default="mix",
                        help="Stereo channel or opt-in recovery of exact-zero mix; mix remains default")
    parser.add_argument("--profile", choices=PROFILES, default="balanced",
                        help="Accurate uses shorter context cores and a wider decoding beam")
    parser.add_argument("--max-duration", type=int, default=3600, help="Reject inputs exceeding this many seconds (up to 4 hours)")
    parser.add_argument("--timeout", type=int, help="Override the duration-aware wall deadline (seconds; up to 12 hours)")
    parser.add_argument("--quiet-boost", action="store_true", help="Opt-in capped gain for very quiet PCM windows")
    parser.add_argument("--staged-pcm", action="store_true", help="Stage bounded PCM windows on disk before loading the local model")
    parser.add_argument("--staged-vad", action="store_true", help="Experimental: run pinned local VAD in a separate stage before recognition")
    parser.add_argument("--staging-reserve-mib", type=int, default=STAGING_RESERVE_MIB,
                        help="Minimum disk headroom retained by staged PCM (at least 256 MiB)")
    parser.add_argument("--progress", action="store_true", help="Report confirmed preparation and recognition time on stderr")
    parser.add_argument("--stage-memory", action="store_true", help="Include sampled phase memory in final JSON without progress messages")
    parser.add_argument("--preflight", action="store_true", help="Check local prerequisites and resource plan without inference")
    parser.add_argument("--memory-mib", type=int, default=512)
    parser.add_argument("--native-threads", type=int, choices=(1, 2), default=1,
                        help="Native inference threads; 2 is opt-in for isolated local runs")
    parser.add_argument("--worker-output", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.preflight and args.worker_output is not None:
        parser.error("Preflight cannot be combined with worker execution")
    if args.backend != "whispercpp" and args.native_threads != 1:
        parser.error("--native-threads applies only to whispercpp")
    if args.staged_vad and (not args.staged_pcm or args.backend != "faster-whisper"):
        parser.error("--staged-vad requires --staged-pcm and faster-whisper")
    if args.staged_pcm and args.backend not in ("faster-whisper", "vosk"):
        parser.error("--staged-pcm applies only to faster-whisper or vosk")
    if args.backend == "whispercpp" and not (args.whisper_cli and args.vad_model):
        parser.error("Native backend requires --whisper-cli and --vad-model")
    if not (0 <= args.audio_track <= 100 and 1 <= args.max_duration <= MAX_DURATION
            and (args.timeout is None or 1 <= args.timeout <= MAX_TIMEOUT) and 128 <= args.memory_mib <= 2048
            and 256 <= args.staging_reserve_mib <= 65536):
        parser.error("Invalid resource or audio track bounds")
    if sys.platform != "linux":
        parser.error("Experimental memory-supervised transcription currently requires Linux")
    try:
        if args.worker_output is not None:
            worker(args, args.worker_output)
            return 0
        signal.signal(signal.SIGTERM, request_stop)
        source = Path(args.source).resolve(strict=True)
        if not source.is_file():
            raise ValueError("Choose a regular local media file")
        dest = args.output_dir.resolve(strict=True)
        if not dest.is_dir():
            raise ValueError("Choose an existing output directory")
        targets = [dest / (source.stem + ".srt"), dest / (source.stem + ".txt")]
        if any(t.exists() or t.is_symlink() for t in targets):
            raise ValueError("Transcript already exists; refusing to overwrite")
        if args.preflight:
            print(json.dumps(preflight(args, source, dest)))
            return 0
        with tempfile.TemporaryDirectory(prefix=".enc-stt-", dir=dest) as tmp:
            path = Path(tmp)
            report = supervise(args, path)
            # Exclusive links prevent silently overwriting an existing sidecar.
            # Defer cancellation just during this tiny two-file commit/rollback.
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
            created = []
            try:
                for src, target in zip(("captions.srt", "transcript.txt"), targets):
                    os.link(path / src, target)
                    created.append(target)
            except OSError:
                for target in created:
                    target.unlink(missing_ok=True)
                raise
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if args.progress:
            print("Transcription complete (100%); both sidecars published", file=sys.stderr, flush=True)
        print(json.dumps(report))
        return 0
    except TranscriptionStageError as exc:
        print(f"Transcription failed: {exc}", file=sys.stderr)
        return exc.worker_code if args.worker_output is not None else 1
    except KeyboardInterrupt:
        print("Transcription cancelled; no incomplete sidecars published", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, ImportError) as exc:
        # Expected diagnostics only; do not include arbitrary media names.
        print(f"Transcription failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
