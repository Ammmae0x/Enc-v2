#!/usr/bin/env python3
"""Reproducible SVT-AV1 v4.3.0 structured Pareto benchmark harness.

Compares candidates against the observed production Railway x265 reference:
  libx265 -preset fast -crf 26
  pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0
  yuv420p10le, g=4*fps, hqdn3d=1.2:1.2:4:4, 720p height cap (lanczos)

Metrics per (clip, candidate):
  - file bytes & video-packet bytes, bitrate kbps, size delta % vs x265 ref
  - VMAF v0.6.1 mean / p05 / min / worst-1s-window (n_subsample=1)
  - VMAF NEG (vmaf_v0.6.1neg) mean / min (if bundled)
  - CAMBI mean / max (no full-reference mode requested; banding risk)
  - SSIM (all), PSNR Y/U/V/avg, XPSNR Y/U/V
  - Geometry, frame count, sorted PTS monotonicity & cadence, pix_fmt, color tags
  - Full decode verification (`ffmpeg -v error -i out -f null -`)
  - Encode wall time & wait4 peak child RSS (KiB)

NEVER uses `hbd-mds=1` (segfaults on pinned SVT-AV1 v4.3.0).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import resource
import statistics
import subprocess
import sys
import time
from typing import Any

FFMPEG = "/home/antigravity/enc_v2_lab/bin/ffmpeg"
FFPROBE = "/home/antigravity/enc_v2_lab/bin/ffprobe"
CLIPS_DIR = pathlib.Path("/home/antigravity/enc_v2_lab/clips")
MANIFEST = json.loads((CLIPS_DIR / "manifest.json").read_text())
OUT_ROOT = pathlib.Path("/home/antigravity/enc_v2_lab/av1_v43_results")
OUT_ROOT.mkdir(parents=True, exist_ok=True)
WORK_DIR = OUT_ROOT / "encodes"
WORK_DIR.mkdir(parents=True, exist_ok=True)

X265_REF_PARAMS = (
    "pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:"
    "deblock=-1,-1:strong-intra-smoothing=0"
)
PROD_DENOISE = "hqdn3d=1.2:1.2:4:4"

# Candidate catalog: (label, codec, crf, svt_params, denoise, max_h)
# All tune-screen candidates use equal-geometry 720p cap and lp=1:lookahead=8:hierarchical-levels=4
BASE_SVT = "lp=1:lookahead=8:hierarchical-levels=4"

def svt_cand(label: str, extra: str = "", *, preset: int = 4, crf: int = 30, denoise: str | None = PROD_DENOISE, max_h: int = 720) -> dict[str, Any]:
    params = f"{BASE_SVT}:{extra}" if extra else BASE_SVT
    if "hbd-mds" in params:
        raise ValueError("Refusing hbd-mds (segfaults on pinned SVT-AV1 v4.3.0)")
    return {
        "label": label,
        "codec": "svtav1",
        "preset": preset,
        "crf": crf,
        "params": params,
        "denoise": denoise,
        "max_h": max_h,
    }

REFERENCE = {
    "label": "x265_ref_fast_crf26_720",
    "codec": "x265",
    "preset": "fast",
    "crf": 26,
    "params": X265_REF_PARAMS,
    "denoise": PROD_DENOISE,
    "max_h": 720,
}

# Phase 1: Structured single-factor screen of UNTESTED SVT-AV1 v4.3.0 parameters (P4, CRF 30, 720p)
SCREEN_CANDIDATES = [
    svt_cand("v43_base_p4_c30"),
    svt_cand("v43_nodenoise_p4_c30", denoise=None),
    svt_cand("v43_acbias1_p4_c30", "ac-bias=1"),
    svt_cand("v43_acbias2_p4_c30", "ac-bias=2"),
    svt_cand("v43_tune4_msssim_p4_c30", "tune=4"),
    svt_cand("v43_tune5_vmaf_p4_c30", "tune=5"),
    svt_cand("v43_qm_cqm_p4_c30", "enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8"),
    svt_cand("v43_tfstr1_p4_c30", "tf-strength=1"),
    svt_cand("v43_entf2_p4_c30", "enable-tf=2"),
    svt_cand("v43_vb_curve1_oct6_p4_c30", "enable-variance-boost=1:variance-boost-strength=2:variance-octile=6:variance-boost-curve=1"),
    svt_cand("v43_sharp1_dlf2_p4_c30", "sharpness=1:enable-dlf=2"),
    svt_cand("v43_overlays1_p4_c30", "enable-overlays=1"),
    svt_cand("v43_fg8_nodenoise_p4_c30", "film-grain=8:film-grain-denoise=0:adaptive-film-grain=1", denoise=None),
    svt_cand("v43_psy_bundle_p4_c30", "tune=0:ac-bias=1.5:enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-variance-boost=1:variance-boost-strength=2:variance-octile=6:variance-boost-curve=1:tf-strength=1:enable-dlf=2", denoise=None),
    svt_cand("v43_psy_bundle_dn_p4_c30", "tune=0:ac-bias=1.5:enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-variance-boost=1:variance-boost-strength=2:variance-octile=6:variance-boost-curve=1:tf-strength=1:enable-dlf=2", denoise=PROD_DENOISE),
    # Also test preset 5 & lp=2 memory/quality trade-off on same base
    svt_cand("v43_p5_lp1_c30", preset=5),
    svt_cand("v43_p4_lp2_c30", "lp=2:lookahead=8:hierarchical-levels=4", preset=4),
]

TUNE_CLIPS = [
    "hero_2d_tune",
    "coffee_run_tune",
    "caminandes_tune",
    "spring_tune",
    "tos_faces_tune",
    "tos_dark_tune",
    "screenrec_code_60",
]

HOLDOUT_CLIPS = [
    "hero_2d_holdout",
    "spring_holdout",
    "tos_vfx_holdout",
    "charge_4k_holdout",
    "tos_lowbr_holdout",
]


def _run_wait4(cmd: list[str]) -> tuple[int, float, int, str, str]:
    """Run subprocess and measure exact wall time + child max RSS (KiB) via wait4."""
    t0 = time.perf_counter()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    # Wait specifically on this child pid so RSS isn't polluted by prior children
    pid, status, ru = os.wait4(p.pid, 0)
    wall = time.perf_counter() - t0
    out = p.stdout.read() if p.stdout else ""
    err = p.stderr.read() if p.stderr else ""
    rc = os.waitstatus_to_exitcode(status)
    # ru_maxrss is KiB on Linux
    return rc, wall, int(ru.ru_maxrss), out, err


def _vf_chain(denoise: str | None, max_h: int) -> str:
    parts = [f"scale=-2:'trunc(min({max_h},ih)/2)*2':flags=lanczos"]
    if denoise:
        parts.append(denoise)
    parts.append("format=yuv420p10le")
    return ",".join(parts)


def encode_candidate(clip_name: str, cand: dict[str, Any], out_path: pathlib.Path) -> dict[str, Any]:
    meta = MANIFEST[clip_name]
    src = meta["path"]
    fps = meta["fps"]
    gop = str(4 * fps)
    vf = _vf_chain(cand["denoise"], cand["max_h"])

    if cand["codec"] == "x265":
        cmd = [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-i", src,
            "-map", "0:V:0", "-an", "-sn",
            "-vf", vf,
            "-c:v", "libx265", "-preset", str(cand["preset"]), "-crf", str(cand["crf"]),
            "-x265-params", cand["params"],
            "-g", gop, "-pix_fmt", "yuv420p10le",
            "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
            "-movflags", "+faststart",
            str(out_path),
        ]
    else:
        cmd = [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-i", src,
            "-map", "0:V:0", "-an", "-sn",
            "-vf", vf,
            "-c:v", "libsvtav1", "-preset", str(cand["preset"]), "-crf", str(cand["crf"]),
            "-svtav1-params", cand["params"],
            "-g", gop, "-pix_fmt", "yuv420p10le",
            "-color_range", "tv", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
            "-movflags", "+faststart",
            str(out_path),
        ]

    rc, wall, maxrss_kib, _out, err = _run_wait4(cmd)
    if rc != 0:
        return {"ok": False, "error": f"encode rc={rc}: {err[-400:]}", "wall_s": round(wall, 3), "maxrss_kib": maxrss_kib}
    return {"ok": True, "wall_s": round(wall, 3), "maxrss_kib": maxrss_kib}


def probe_and_decode(out_path: pathlib.Path, expected_frames: int) -> dict[str, Any]:
    r = subprocess.run([
        FFPROBE, "-v", "error", "-select_streams", "V:0",
        "-show_entries", "stream=codec_name,width,height,pix_fmt,r_frame_rate,nb_read_frames,color_range,color_space,color_transfer,color_primaries",
        "-show_packets", "-show_entries", "packet=size,pts_time",
        "-count_frames", "-of", "json", str(out_path),
    ], capture_output=True, text=True, check=True)
    data = json.loads(r.stdout)
    st = data["streams"][0]
    pkts = data.get("packets", [])
    pkt_bytes = sum(int(p.get("size", 0)) for p in pkts)
    pts = []
    for p in pkts:
        if "pts_time" in p:
            pts.append(float(p["pts_time"]))
    pts_sorted = sorted(pts)
    monotonic = len(pts_sorted) == expected_frames and all(pts_sorted[i] < pts_sorted[i + 1] for i in range(len(pts_sorted) - 1))
    # Full decode integrity check
    dec = subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-i", str(out_path), "-f", "null", "-"], capture_output=True, text=True)
    return {
        "file_bytes": out_path.stat().st_size,
        "video_pkt_bytes": pkt_bytes,
        "width": st["width"],
        "height": st["height"],
        "pix_fmt": st["pix_fmt"],
        "nb_read_frames": int(st.get("nb_read_frames", 0)),
        "color_range": st.get("color_range"),
        "color_space": st.get("color_space"),
        "color_transfer": st.get("color_transfer"),
        "color_primaries": st.get("color_primaries"),
        "pts_monotonic": monotonic,
        "decode_ok": dec.returncode == 0 and not dec.stderr.strip(),
        "decode_err": dec.stderr.strip()[:200],
    }


def measure_metrics(out_path: pathlib.Path, clip_name: str, eval_h: int) -> dict[str, Any]:
    """Compare distorted output against the lossless FFV1 source scaled to eval_h (same geometry!)."""
    meta = MANIFEST[clip_name]
    ref_path = meta["path"]
    fps = meta["fps"]
    vmaf_json = out_path.with_suffix(".vmaf.json")
    xpsnr_log = out_path.with_suffix(".xpsnr.log")
    ssim_re = re.compile(r"All:([0-9.]+)")
    psnr_re = re.compile(r"y:([0-9.]+|inf)\s+u:([0-9.]+|inf)\s+v:([0-9.]+|inf)\s+average:([0-9.]+|inf)")
    xpsnr_re = re.compile(r"XPSNR\s+y:\s*([0-9.]+|inf)\s+u:\s*([0-9.]+|inf)\s+v:\s*([0-9.]+|inf)")

    # Scale both main and reference identically to eval_h yuv420p10le (for 720p vs 720p no scaling happens on main).
    # NOTE: FFmpeg 8.1 xpsnr exhibits corrupted Y values (e.g. 2.0 dB vs PSNR 44.4 dB) on 10-bit yuv420p10le
    # with non-mod-16 widths (e.g. 1718x720); compute xpsnr on format=yuv420p while keeping VMAF/CAMBI/SSIM/PSNR in 10-bit.
    scale_expr = f"scale=-2:'trunc(min({eval_h},ih)/2)*2':flags=lanczos,format=yuv420p10le,settb=AVTB,setpts=N/({fps}*TB)"
    fc = (
        f"[0:v]{scale_expr},split=4[d1][d2][d3][d4];"
        f"[1:v]{scale_expr},split=4[r1][r2][r3][r4];"
        f"[d1][r1]libvmaf=log_fmt=json:log_path={vmaf_json}:n_threads=4:feature=name=cambi|name=psnr;"
        f"[d2][r2]ssim;"
        f"[d3][r3]psnr;"
        f"[d4]format=yuv420p[d4_8];[r4]format=yuv420p[r4_8];"
        f"[d4_8][r4_8]xpsnr=stats_file={xpsnr_log}"
    )
    r = subprocess.run([
        FFMPEG, "-hide_banner", "-i", str(out_path), "-i", ref_path,
        "-filter_complex", fc, "-f", "null", "-",
    ], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"metric eval failed rc={r.returncode}: {r.stderr[-600:]}")
    err = r.stderr
    m_ssim = ssim_re.search(err)
    m_psnr = psnr_re.search(err)
    m_xpsnr = xpsnr_re.search(err)

    vdata = json.loads(vmaf_json.read_text())
    frames = vdata["frames"]
    vmafs = [f["metrics"]["vmaf"] for f in frames]
    cambis = [f["metrics"].get("cambi", 0.0) for f in frames]
    vmaf_sorted = sorted(vmafs)
    p05_idx = max(0, int(math.floor(0.05 * len(vmaf_sorted))) - 1)
    # 1-second sliding window mean
    win = max(1, fps)
    win_means = [sum(vmafs[i:i + win]) / win for i in range(0, max(1, len(vmafs) - win + 1))]
    vmaf_json.unlink(missing_ok=True)
    xpsnr_log.unlink(missing_ok=True)

    # Separate VMAF NEG pass (no sharpening cheat detection)
    vneg_json = out_path.with_suffix(".vneg.json")
    fc_neg = (
        f"[0:v]{scale_expr}[d1];[1:v]{scale_expr}[r1];"
        f"[d1][r1]libvmaf=log_fmt=json:log_path={vneg_json}:n_threads=4:model=version=vmaf_v0.6.1neg"
    )
    rn = subprocess.run([
        FFMPEG, "-hide_banner", "-i", str(out_path), "-i", ref_path,
        "-filter_complex", fc_neg, "-f", "null", "-",
    ], capture_output=True, text=True)
    vneg_mean = vneg_min = None
    if rn.returncode == 0 and vneg_json.exists():
        nd = json.loads(vneg_json.read_text())
        nvals = [f["metrics"]["vmaf"] for f in nd["frames"]]
        vneg_mean = round(statistics.fmean(nvals), 3)
        vneg_min = round(min(nvals), 3)
    vneg_json.unlink(missing_ok=True)

    def _f(m, i):
        if not m:
            return None
        s = m.group(i)
        return 99.99 if s == "inf" else round(float(s), 3)

    return {
        "vmaf_mean": round(statistics.fmean(vmafs), 3),
        "vmaf_p05": round(vmaf_sorted[p05_idx], 3),
        "vmaf_min": round(min(vmafs), 3),
        "vmaf_win1s_min": round(min(win_means), 3),
        "vmaf_neg_mean": vneg_mean,
        "vmaf_neg_min": vneg_min,
        "cambi_mean": round(statistics.fmean(cambis), 3),
        "cambi_max": round(max(cambis), 3),
        "ssim_all": round(float(m_ssim.group(1)), 5) if m_ssim else None,
        "psnr_y": _f(m_psnr, 1),
        "psnr_u": _f(m_psnr, 2),
        "psnr_v": _f(m_psnr, 3),
        "psnr_avg": _f(m_psnr, 4),
        "xpsnr_y": _f(m_xpsnr, 1),
        "xpsnr_u": _f(m_xpsnr, 2),
        "xpsnr_v": _f(m_xpsnr, 3),
    }


def evaluate_one(clip_name: str, cand: dict[str, Any], *, keep_file: bool = False) -> dict[str, Any]:
    out_path = WORK_DIR / f"{clip_name}__{cand['label']}.mp4"
    enc = encode_candidate(clip_name, cand, out_path)
    if not enc["ok"]:
        out_path.unlink(missing_ok=True)
        return {"clip": clip_name, "candidate": cand["label"], "meta": cand, **enc}
    expected_frames = int(MANIFEST[clip_name]["stream"]["nb_read_frames"])
    chk = probe_and_decode(out_path, expected_frames)
    # Compare at candidate height (720 for equal-geometry screen; 720 for 900p-vs-720p cross-res? Pass 720 explicitly if requested)
    met = measure_metrics(out_path, clip_name, cand.get("eval_h", cand["max_h"]))
    if not keep_file:
        out_path.unlink(missing_ok=True)
    dur_s = MANIFEST[clip_name]["dur_s"]
    kbps = round(chk["video_pkt_bytes"] * 8.0 / dur_s / 1000.0, 1)
    return {
        "clip": clip_name,
        "split": MANIFEST[clip_name]["split"],
        "category": MANIFEST[clip_name]["category"],
        "candidate": cand["label"],
        "codec": cand["codec"],
        "preset": cand["preset"],
        "crf": cand["crf"],
        "params": cand["params"],
        "denoise": cand["denoise"],
        "max_h": cand["max_h"],
        "ok": chk["decode_ok"] and chk["pts_monotonic"] and chk["nb_read_frames"] == expected_frames,
        "wall_s": enc["wall_s"],
        "maxrss_mib": round(enc["maxrss_kib"] / 1024.0, 1),
        "video_kbps": kbps,
        **chk,
        **met,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["refs", "screen", "sweep", "holdout", "res900"], required=True)
    ap.add_argument("--clips", nargs="*")
    ap.add_argument("--out", required=True)
    ap.add_argument("--config-json", help="JSON file listing candidate dicts for sweep/holdout/res900")
    args = ap.parse_args()

    out_file = pathlib.Path(args.out)
    rows: list[dict[str, Any]] = json.loads(out_file.read_text()) if out_file.exists() else []
    done = {(r["clip"], r["candidate"]) for r in rows}

    if args.phase == "refs":
        clips = args.clips or (TUNE_CLIPS + HOLDOUT_CLIPS)
        cands = [REFERENCE]
    elif args.phase == "screen":
        clips = args.clips or TUNE_CLIPS
        cands = SCREEN_CANDIDATES
    else:
        clips = args.clips or (TUNE_CLIPS if args.phase == "sweep" else HOLDOUT_CLIPS)
        cands = json.loads(pathlib.Path(args.config_json).read_text())

    for clip in clips:
        for cand in cands:
            if (clip, cand["label"]) in done:
                continue
            print(f"[{args.phase}] {clip} :: {cand['label']} ...", flush=True)
            row = evaluate_one(clip, cand)
            rows.append(row)
            out_file.write_text(json.dumps(rows, indent=2))
            if row.get("ok"):
                print(
                    f"  OK {row['video_kbps']:6.1f}k | VMAF={row['vmaf_mean']:.2f} (p05={row['vmaf_p05']:.2f}, min={row['vmaf_min']:.2f}) "
                    f"| NEG={row['vmaf_neg_mean']} | CAMBI={row['cambi_mean']:.2f}/{row['cambi_max']:.2f} "
                    f"| SSIM={row['ssim_all']:.4f} | XPSNR={row['xpsnr_y']} | {row['wall_s']}s | RSS={row['maxrss_mib']}MiB",
                    flush=True,
                )
            else:
                print(f"  FAIL: {row.get('error') or row.get('decode_err')}", flush=True)


if __name__ == "__main__":
    main()
