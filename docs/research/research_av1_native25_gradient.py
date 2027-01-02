"""Exploratory, silent 720p25 gradient and payload-size witnesses.

Reproduce with the checksum-verified Dockerfile FFmpeg; no source media
or production changes. The P2 candidate is a hypothesis, not a qualified
native25 production recipe. The Q43 noise comparison is post-hoc.
"""
import argparse
import hashlib
import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path

import research_av1_pinned_relative_cambi as lab
from bot.utils.av1_adaptive_preview import _encode_argv
from bot.utils.av1_full_scout import (
    full_scout_decision, full_vmaf_argv, full_vmaf_stats_name,
)

SOURCES = {
    "gradient": ("gradients=s=1280x720:r=25:d=4:c0=0x111722:c1=0x586874:"
                 "c2=0x293842:n=3:x0=100:y0=270:x1=1100:y1=460:seed=2711:"
                 "speed=0.018:type=linear"),
    "noise": "color=c=0x202b38:s=1280x720:r=25:d=4,noise=alls=7:allf=t+u:all_seed=195",
}
BASE = {"fps": 25, "reference_crf": 26, "gop": 100, "prefiltered": False,
        "cadence_rate": None, "av1_crf": 38}
P2 = dict(BASE, av1_crf=35, av1_preset=2, av1_tune=1, av1_qpc=3,
          quality_first_native720_h264_ref26=True)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def probe(path, cwd):
    text, _ = lab.run([
        "ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
        "-select_streams", "V:0", "-show_frames", "-show_streams",
        "-show_entries", "frame=best_effort_timestamp_time:stream=width,height,pix_fmt,codec_name,"
        "color_range,color_space,color_transfer,color_primaries",
        "-of", "json", "-i", str(path),
    ], cwd, path.stem + "-probe")
    data = json.loads(text)
    if [Decimal(f["best_effort_timestamp_time"]) for f in data["frames"]] != [
        Decimal(i) / 25 for i in range(100)
    ]:
        raise ValueError("Unexpected decoded sample clock")
    stream, = data["streams"]
    if ((stream["width"], stream["height"]) != (1280, 720)
            or tuple(stream[k] for k in ("color_range", "color_space", "color_transfer", "color_primaries"))
            != ("tv", "bt709", "bt709", "bt709")):
        raise ValueError("Unexpected geometry or display color")
    return stream


def packet_bytes(path, cwd):
    text, _ = lab.run([
        "ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file", "-select_streams", "V:0",
        "-show_packets", "-show_entries", "packet=size", "-of", "json", "-i", str(path),
    ], cwd, path.stem + "-packets")
    sizes = [int(row["size"]) for row in json.loads(text)["packets"]]
    if len(sizes) != 100 or min(sizes) <= 0 or sum(sizes) > path.stat().st_size:
        raise ValueError("Invalid video packet witness")
    return sum(sizes)


def score(source, output, cwd, tag, *, candidate, original):
    argv = full_vmaf_argv(source, output, prefiltered=False, candidate=candidate,
                         original_detail=original, banding=original, dual_model=True)
    _, timing = lab.run(argv, cwd, tag)
    text = (cwd / full_vmaf_stats_name(candidate=candidate, original_detail=original)).read_text()
    (cwd / (tag + ".json")).write_text(text)
    return text, timing


def run_fixture(name, cwd):
    cwd.mkdir()
    source = cwd / "source.mkv"
    source_argv = [
        "ffmpeg", "-v", "error", "-xerror", "-f", "lavfi", "-i", SOURCES[name],
        "-vf", "format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
        "-c:v", "libx264", "-qp", "0", "-threads", "2", "-an", str(source),
    ]
    lab.run(source_argv, cwd, "source")
    identity = digest(source)
    profile = probe(source, cwd)
    if (profile["codec_name"], profile["pix_fmt"]) != ("h264", "yuv420p"):
        raise ValueError("Unexpected source")
    recipes = {"ref": BASE}
    if name == "gradient":
        recipes.update(baseline=BASE, quality=P2,
                       **{"quality-q32": dict(P2, av1_crf=32), "quality-q30": dict(P2, av1_crf=30)})
    else:
        recipes["q43"] = dict(BASE, av1_crf=43)
    report = {"source_sha256": identity, "source_profile": profile, "frames": 100,
              "source_argv": source_argv, "trials": {}}
    ref_scores = {}
    for tag, recipe in recipes.items():
        candidate = tag != "ref"
        output = cwd / (tag + ".mkv")
        argv = _encode_argv(source, output, recipe, av1=candidate)
        _, timing = lab.run(argv, cwd, tag + "-encode")
        stream = probe(output, cwd)
        if (stream["codec_name"], stream["pix_fmt"]) != ("av1" if candidate else "hevc", "yuv420p10le"):
            raise ValueError("Unexpected output profile")
        row = {"command": argv, "file_bytes": output.stat().st_size,
               "packet_bytes": packet_bytes(output, cwd), "timing": timing, "profile": stream}
        for original in (False, True):
            domain = "original" if original else "filtered"
            text, metric_timing = score(source, output, cwd, tag + "-" + domain,
                                        candidate=candidate, original=original)
            row[domain + "_metric_timing"] = metric_timing
            if candidate:
                row[domain] = full_scout_decision(ref_scores[domain], text, 25, banding=original,
                                                  dual_model=True, relative_banding=original)
            else:
                ref_scores[domain] = text
        if digest(source) != identity:
            raise ValueError("Source changed during experiment")
        report["trials"][tag] = row
        (cwd / "report.json").write_text(json.dumps(report, indent=2))
        print(name, tag, row["file_bytes"], row["packet_bytes"], timing, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--fixtures", nargs="+", choices=tuple(SOURCES), default=list(SOURCES))
    args = parser.parse_args()
    lab.FF = args.ffmpeg_dir.resolve()
    if "n8.1.3-1018-g945159fc5b-20261130" not in subprocess.check_output(
            [str(lab.FF / "ffmpeg"), "-version"], text=True).splitlines()[0]:
        raise ValueError("Unexpected pinned FFmpeg build")
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 2:
        raise ValueError("Two logical CPUs required")
    os.sched_setaffinity(0, set(cpus[:2]))
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for name in args.fixtures:
        run_fixture(name, root / name)
