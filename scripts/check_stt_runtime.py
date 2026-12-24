"""Explicit local smoke test for a separately provisioned native STT volume.

Run only while the bot and all encodes are idle. No model download, network
access, real user media, persistent output or change of bot settings.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import wave

if __package__:
    from . import transcribe_video
else:
    import transcribe_video

MODEL_NAME = "ggml-small.en-q5_1.bin"
MODEL_SHA256 = "bfdff4894dcb76bbf647d56263ea2a96645423f1669176f4844a1bf8e478ad30"
VAD_NAME = "ggml-silero-v6.2.0.bin"
CAP_MIB = 512
TIMEOUT_SECONDS = 90


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def smoke_test(runtime, *, run=transcribe_video.main, digest=sha256_file):
    root = Path(runtime)
    if not root.is_absolute():
        raise ValueError("Choose an absolute local runtime directory")
    files = [root / name for name in ("whisper-cli", MODEL_NAME, VAD_NAME)]
    if any(not p.is_file() or p.stat().st_size <= 0 for p in files):
        raise ValueError("Required local runtime files are missing or empty")
    if not os.access(files[0], os.X_OK):
        raise ValueError("Local native executable is not executable")
    if digest(files[1]) != MODEL_SHA256:
        raise ValueError("English model does not match the pinned SHA-256")
    with TemporaryDirectory(prefix="enc-stt-smoke-") as tmp:
        folder = Path(tmp)
        silence = folder / "silence.wav"
        with wave.open(str(silence), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(transcribe_video.RATE)
            output.writeframes(bytes(4 * transcribe_video.RATE * 2))
        command = [
            str(silence), "--backend", "whispercpp", "--whisper-cli", str(files[0]),
            "--model", str(files[1]), "--vad-model", str(files[2]),
            "--output-dir", str(folder), "--profile", "accurate", "--max-duration", "10",
            "--memory-mib", str(CAP_MIB), "--timeout", str(TIMEOUT_SECONDS),
        ]
        report_buffer = io.StringIO()
        with redirect_stdout(report_buffer):
            result = run(command)
        if result == 130:
            raise KeyboardInterrupt
        if result != 0:
            raise RuntimeError("Native smoke failed or was stopped by the resource guard")
        report = json.loads(report_buffer.getvalue())
        if (not isinstance(report, dict) or report.get("cues") != 0 or report.get("silent_windows_skipped") != 0
                or report.get("duration") != 4
                or not (folder / "silence.srt").is_file()
                or not (folder / "silence.txt").is_file()
                or (folder / "silence.srt").stat().st_size
                or (folder / "silence.txt").stat().st_size):
            raise RuntimeError("Invalid or non-empty silence result")
        peak = report.get("sampled_tree_peak_mib")
        if not isinstance(peak, (int, float)) or isinstance(peak, bool) or not 0 < peak <= CAP_MIB:
            raise RuntimeError("No valid measured memory peak")
        return {
            "status": "silence_smoke_passed",
            "automatic_available": False,
            "model_invoked": True,
            "cues": 0,
            "sampled_tree_peak_mib": peak,
            "memory_cap_mib": CAP_MIB,
            "scope": "local silence only; not a speech accuracy or Railway concurrency test",
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", default=os.environ.get("ENC_STT_RUNTIME_DIR"))
    parser.add_argument("--idle-confirmed", action="store_true",
                        help="Explicitly confirm the bot, encode and other media workers are idle")
    args = parser.parse_args(argv)
    if not args.runtime_dir or not args.idle_confirmed:
        parser.error("Provide the local runtime directory and explicitly confirm idle workers")
    try:
        print(json.dumps(smoke_test(args.runtime_dir)))
        return 0
    except KeyboardInterrupt:
        print("Smoke test cancelled", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Smoke test failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
