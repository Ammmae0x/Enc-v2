"""Two fixed natural-footage holdouts for the Q40.5 QM/TF hypothesis.

Source: TUM/Taurus Media Technik 1080p test sequences through Xiph.org,
readme declares no copyright/restrictions, native BT.709 at 25 fps:
https://media.xiph.org/video/derf/ftp.ldv.e-technik.tu-muenchen.de/pub/test_sequences/1080p/ReadMe_1080p.txt
No source media bundled. Use the exact first 100 frames of each Y4M.
"""
import argparse
import hashlib
import os
import subprocess
from pathlib import Path

import research_av1_pinned_relative_cambi as lab

SOURCES = {
    "tractor": "2806d862f4dd48fc2f5c74848ff077ebe0489f19bcea738981cb2f6f018a6ece",
    "station2": "05d8d2c45d5ada2a181ec9e5cd2cef75acd2b70d2a3fd6413b71aa79ddbeb127",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg-dir", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    lab.FF = args.ffmpeg_dir.resolve()
    version = subprocess.check_output([str(lab.FF / "ffmpeg"), "-version"], text=True).splitlines()[0]
    if "n8.1.3-1018-g945159fc5b-20261130" not in version:
        raise SystemExit("Unexpected FFmpeg build")
    lab.W = args.output.resolve()
    lab.W.mkdir(parents=True, exist_ok=True)
    if any(lab.W.iterdir()):
        raise SystemExit("Choose a new empty output directory")
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 2:
        raise SystemExit("Need two logical CPUs")
    os.sched_setaffinity(0, set(cpus[:2]))
    for name, expected in SOURCES.items():
        source = (args.source_dir / (name + ".y4m")).resolve()
        if source.stat().st_size != 311040636:
            raise SystemExit(f"Invalid 100-frame Y4M extent: {name}")
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise SystemExit(f"Raw source checksum mismatch: {name}")
        lab.clip(name, None, ["q40"], input_file=source)
        lab.experiment(name, override_crf="40.5")
    # Exploratory adjustments chosen only after the two fixed holdout runs.
    # These are tuning results, not independent holdout evidence.
    lab.experiment("tractor", override_crf="39.75")
    lab.experiment("station2", override_crf="35")


if __name__ == "__main__":
    main()
