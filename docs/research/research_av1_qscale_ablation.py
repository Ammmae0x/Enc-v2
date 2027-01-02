"""Offline Q35 temporal QP compression ablation (fixed geometry, same strict gates).
Requires local native 1080p25 Y4M and checksum-verified Dockerfile FFmpeg.
No change to production presets or the 900p retention interface.
"""
import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path

import research_av1_pinned_relative_cambi as lab
from bot.utils.av1_full_scout import full_scout_decision
from bot.utils.av1_resolution_scout import (
    _exact_cadence, _exact_profile, _merge_models,
    retention_original_color_explicit, retention_stats_name, retention_vmaf_argv,
)
from bot.utils.av1_resolution_stage import (
    retention_framehash_argv, retention_stage_argv, verify_retention_stage_hashes,
)
from bot.utils.av1_resolution_preview import retention_encode_argv
from bot.utils.av1_shared_scout import quality_first_display_color_qualified

OPTS = {"fps": 25, "source_profile": "h264-8bit", "container": "mp4",
        "reference_profile": "q26-la14"}
SHAPE = (1280, 720)
QM_TF = ":enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def score(stage, encoded, cwd, tag):
    # Both output rasters are 1280x720, so use the 720p geometry for
    # BOTH CAMBI keys. Retain distinct output filenames, exact 100 frames.
    stats = []
    for secondary in (False, True):
        basename = retention_stats_name(candidate=False, secondary=secondary)
        name = f"{tag}-{basename}"
        argv = retention_vmaf_argv(stage, encoded, candidate=False,
                                   secondary=secondary, metric_workers=2)
        graph_index = argv.index("-filter_complex") + 1
        argv[graph_index] = argv[graph_index].replace(
            f"log_path={basename}:", f"log_path={name}:", 1)
        lab.run(argv, cwd, f"{tag}-vmaf{int(secondary)}")
        stats.append((cwd / name).read_text())
    return _merge_models(*stats, candidate=False, fps=25)


def clip(raw, cwd, strengths):
    cwd.mkdir()
    source, stage, reference = (cwd / f"{name}.mp4" for name in ("source", "stage", "reference"))
    if raw.stat().st_size != 311040636:
        raise ValueError("Expected exactly 100 native Y4M frames")
    with raw.open("rb") as stream:
        if stream.readline() != b"YUV4MPEG2 W1920 H1080 F25:1 Ip A1:1\n":
            raise ValueError("Unexpected source geometry, cadence, or interlace")
    wrap = ["ffmpeg", "-hide_banner", "-v", "error", "-xerror", "-n", "-protocol_whitelist", "file",
            "-i", str(raw), "-t", "4", "-vf",
            "format=yuv420p,setsar=1,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            "-an", "-c:v", "libx264", "-preset", "fast", "-qp", "0", "-threads", "2",
            "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709",
            "-color_primaries", "bt709", "-video_track_timescale", "90000", str(source)]
    lab.run(wrap, cwd, "source")
    stage_opts = {k: v for k, v in OPTS.items() if k != "reference_profile"}
    lab.run(retention_stage_argv(source, stage, 0, **stage_opts), cwd, "stage")
    for path, name, start in ((raw, "raw", None), (source, "source", 0), (stage, "stage", None)):
        lab.run(retention_framehash_argv(path, cwd / f"{name}.sha", start=start, fps=25), cwd, name + "-hash")
    hashes = verify_retention_stage_hashes((cwd / "raw.sha").read_text(), (cwd / "source.sha").read_text(), fps=25)
    stage_hashes = verify_retention_stage_hashes((cwd / "source.sha").read_text(), (cwd / "stage.sha").read_text(), fps=25)
    if hashes != stage_hashes:
        raise ValueError("Native source != metric stage pixels")
    sp, spts = lab.probe(source, cwd)
    stp, stpts = lab.probe(stage, cwd)
    ref_argv = retention_encode_argv(stage, reference, candidate=False, **OPTS)
    _, rt = lab.run(ref_argv, cwd, "reference")
    rp, rpts = lab.probe(reference, cwd)
    rpack = lab.packets(reference, cwd)
    rscore = score(stage, reference, cwd, "hevc")
    if not (_exact_profile(sp, (1920, 1080), "h264", "yuv420p")
            and _exact_profile(stp, (1920, 1080), "ffv1", "yuv420p")
            and _exact_profile(rp, SHAPE, "hevc", "yuv420p10le")
            and retention_original_color_explicit(sp)):
        raise ValueError("Unqualified source or x265 profile")
    data = {"raw_sha256": digest(raw), "source_sha256": digest(source),
            "stage_sha256": digest(stage), "pixel_hashes_verified": len(hashes),
            "reference": {"bytes": reference.stat().st_size, "packet_bytes": rpack, **rt,
                          "metrics": json.loads(rscore)["frames"], "argv": ref_argv},
            "trials": {}}
    for strength in strengths:
        tag = "q35-qscale" + strength
        output = cwd / f"{tag}.mp4"
        argv = retention_encode_argv(stage, output, candidate=True,
                                     candidate_profile="q40", **OPTS)
        i = argv.index("-vf") + 1
        if argv[i] != "scale=1600:900:flags=lanczos":
            raise ValueError("Unexpected candidate filter baseline")
        argv[i] = "scale=1280:720:flags=lanczos"
        i = argv.index("-svtav1-params") + 1
        assert "qp-scale-compress-strength=3" in argv[i]
        argv[i] = argv[i].replace("crf=40:", "crf=35:", 1).replace("qp-scale-compress-strength=3", f"qp-scale-compress-strength={strength}", 1) + QM_TF
        _, ct = lab.run(argv, cwd, tag)
        cp, cpts = lab.probe(output, cwd)
        if not (_exact_profile(cp, SHAPE, "av1", "yuv420p10le")
                and _exact_cadence(spts, stpts, rpts, cpts, fps=25, container="mp4")
                and quality_first_display_color_qualified(sp, stp, rp, cp)):
            raise ValueError("Unqualified equal geometry, cadence or color witness")
        cpack = lab.packets(output, cwd)
        cscore = score(stage, output, cwd, tag)
        decision = full_scout_decision(rscore, cscore, 25, banding=True,
                                      dual_model=True, relative_banding=True)
        size_pass = output.stat().st_size <= reference.stat().st_size and cpack <= rpack
        decision["size_status"] = "passed" if size_pass else "rejected"
        decision["quality_status"] = decision["status"]
        if not size_pass:
            decision["status"] = "rejected"
        data["trials"][tag] = {"bytes": output.stat().st_size, "packet_bytes": cpack,
                               **ct, "decision": decision, "metrics": json.loads(cscore)["frames"],
                               "argv": argv, "frame_count": len(cpts)}
        (cwd / "report.json").write_text(json.dumps(data, indent=2))
        print(raw.stem, tag, decision["status"], "bytes", reference.stat().st_size, output.stat().st_size,
              "quality", decision["mean_delta"], "weak", decision["weak_frames"],
              decision["secondary_vmaf"]["weak_frames"], "band", decision["banding"],
              "raw", decision["relative_banding"], ct, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--strengths", required=True, nargs="+", choices=("0", "1", "2", "3"))
    parser.add_argument("--inputs", required=True, nargs="+", type=Path)
    args = parser.parse_args()
    lab.FF = args.ffmpeg_dir.resolve()
    assert "n8.1.3-1018-g945159fc5b-20261130" in subprocess.check_output(
        [str(lab.FF / "ffmpeg"), "-version"], text=True).splitlines()[0]
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) < 2:
        raise SystemExit("Need two logical CPUs")
    os.sched_setaffinity(0, set(cpus[:2]))
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for raw in args.inputs:
        clip(raw.resolve(), root / raw.stem, args.strengths)
