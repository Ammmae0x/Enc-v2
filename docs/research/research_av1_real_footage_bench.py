#!/usr/bin/env python3
"""Reproducible AV1 vs x265 Q26/LA14 quality/compression research harness.

Uses the exact pinned FFmpeg/FFprobe build and exact Decimal gate logic from
bot.utils.av1_full_scout / bot.utils.av1_shared_scout without changing any
production defaults, presets, or admission limits.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import resource
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_ONLY")
os.environ.setdefault("APP_ID", "123456")
os.environ.setdefault("API_HASH", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("OWNER", "123456789")

REPO_ROOT = Path("/home/antigravity/Ammmae0x/Enc-v2")
sys.path.insert(0, str(REPO_ROOT))

from bot.utils.av1_full_scout import (  # noqa: E402
    FULL_METRICS,
    FULL_VMAF_MODEL,
    SECONDARY_VMAF_MODEL,
)
from bot.utils.av1_shared_scout import quality_first_display_color_qualified  # noqa: E402

SCRATCH = Path("/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/cb3fff3d-c63e-4ca4-af86-ddec35e9ce7d/scratch")
FFMPEG = str(SCRATCH / "tools" / "ffmpeg")
FFPROBE = str(SCRATCH / "tools" / "ffprobe")

REF_SCALE_FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def parse_xpsnr_line(stderr_text: str) -> dict:
    import re
    for line in stderr_text.splitlines():
        if "XPSNR" in line:
            vals = {}
            for k in ("y", "u", "v"):
                m = re.search(rf"\b{k}\s*:\s*([0-9]+(?:\.[0-9]+)?|inf)", line)
                if m:
                    vals[k] = None if m.group(1) == "inf" else float(m.group(1))
            if vals:
                return {"raw": line.strip(), **vals}
    return {"raw": ""}


def run_cmd_wait4(argv: list[str], *, cwd: Path | None = None, timeout: float = 1800.0) -> dict:
    """Exact wait4 child RSS/CPU measurement without pipe deadlock."""
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        t0 = time.monotonic()
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            stdout=out_f,
            stderr=err_f,
            stdin=subprocess.DEVNULL,
        )
        deadline = t0 + timeout
        rusage = None
        status = None
        while True:
            pid, st, ru = os.wait4(proc.pid, os.WNOHANG)
            if pid == proc.pid:
                status = st
                rusage = ru
                break
            if time.monotonic() > deadline:
                proc.kill()
                _, status, rusage = os.wait4(proc.pid, 0)
                raise TimeoutError(f"Command timed out after {timeout}s: {' '.join(argv[:6])}")
            time.sleep(0.02)
        elapsed = time.monotonic() - t0
        rc = os.waitstatus_to_exitcode(status)
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        stderr = err_f.read(512 * 1024).decode("utf-8", errors="replace")
        if rc != 0:
            raise RuntimeError(f"rc={rc} cmd={' '.join(argv)}\nstderr={stderr[-2000:]}")
        return {
            "rc": rc,
            "elapsed_s": round(elapsed, 4),
            "user_s": round(rusage.ru_utime, 4),
            "sys_s": round(rusage.ru_stime, 4),
            "max_rss_kib": int(rusage.ru_maxrss),
            "stdout": stdout,
            "stderr_tail": stderr[-800:],
        }


def probe_stream(path: Path, *, read_pts: bool = True, read_packets: bool = True, read_side_data: bool = True) -> dict:
    cmd = [
        FFPROBE, "-v", "error", "-threads", "1", "-select_streams", "V:0",
        "-show_streams", "-show_format", "-of", "json", str(path),
    ]
    res = run_cmd_wait4(cmd, timeout=60.0)
    data = json.loads(res["stdout"])
    stream = data["streams"][0]
    profile = {
        "width": stream.get("width"),
        "height": stream.get("height"),
        "vcodec": stream.get("codec_name"),
        "pix_fmt": stream.get("pix_fmt"),
        "field_order": stream.get("field_order"),
        "color_range": stream.get("color_range"),
        "color_space": stream.get("color_space"),
        "color_transfer": stream.get("color_transfer"),
        "color_primaries": stream.get("color_primaries"),
        "sample_aspect_ratio": stream.get("sample_aspect_ratio"),
        "r_frame_rate": stream.get("r_frame_rate"),
        "avg_frame_rate": stream.get("avg_frame_rate"),
        "time_base": stream.get("time_base"),
        "side_data_list": stream.get("side_data_list") or [],
        "video_streams": [stream],
    }
    out = {"profile": profile, "format_name": data["format"].get("format_name"), "file_bytes": path.stat().st_size}
    if read_pts:
        pcmd = [
            FFPROBE, "-v", "error", "-threads", "1", "-select_streams", "V:0",
            "-show_frames", "-show_entries", "frame=best_effort_timestamp,pts",
            "-of", "json", str(path),
        ]
        pres = run_cmd_wait4(pcmd, timeout=180.0)
        pdata = json.loads(pres["stdout"])
        tb_n, tb_d = map(int, stream["time_base"].split("/"))
        tb = Fraction(tb_n, tb_d)
        pts = []
        for f in pdata["frames"]:
            raw = f.get("best_effort_timestamp")
            if raw is None:
                raw = f.get("pts")
            pts.append(int(raw) * tb)
        if pts:
            origin = pts[0]
            out["pts_rel"] = [str(p - origin) for p in pts]
            out["pts_count"] = len(pts)
        else:
            out["pts_rel"] = []
            out["pts_count"] = 0
    if read_packets:
        kcmd = [
            FFPROBE, "-v", "error", "-threads", "1", "-select_streams", "V:0",
            "-show_packets", "-show_entries", "packet=size",
            "-of", "json", str(path),
        ]
        kres = run_cmd_wait4(kcmd, timeout=120.0)
        kdata = json.loads(kres["stdout"])
        sizes = [int(p["size"]) for p in kdata["packets"]]
        out["packet_count"] = len(sizes)
        out["video_packet_bytes"] = sum(sizes)
    return out


def check_10bit_residue(path: Path, width: int, height: int, frame_idx: int = 0) -> dict:
    """Decode one yuv420p10le frame and check low-2-bit histogram (0..3)."""
    cmd = [
        FFMPEG, "-hide_banner", "-v", "error", "-i", str(path),
        "-vf", f"select=eq(n\\,{frame_idx}),format=yuv420p10le",
        "-frames:v", "1", "-f", "rawvideo", "pipe:1",
    ]
    raw = subprocess.check_output(cmd, timeout=60)
    import numpy as np
    arr = np.frombuffer(raw, dtype="<u2")
    y_size = width * height
    y = arr[:y_size]
    low2 = y & 3
    counts = {str(k): int((low2 == k).sum()) for k in range(4)}
    return {
        "frame_idx": frame_idx,
        "y_samples": int(y_size),
        "low2_counts": counts,
        "true_10bit": all(counts[str(k)] > 0 for k in range(4)),
    }


def score_stream_pair(
    source: Path,
    encoded: Path,
    *,
    display_w: int,
    display_h: int,
    enc_w: int,
    enc_h: int,
    enc_bitdepth: int = 10,
    scratch_dir: Path,
    tag: str,
    hdr_mode: bool = False,
    n_threads: int = 2,
    n_subsample: int = 1,
) -> dict:
    """Compute exact full-resolution display metrics (SDR: dual VMAF + SSIM + PSNR + FR CAMBI; HDR: code-value PSNR/SSIM/XPSNR/CAMBI, NO SDR VMAF perceptual claim)."""
    if hdr_mode:
        stats0 = scratch_dir / f"{tag}-hdr-vmaf0.json"
        # Use libvmaf solely for exact aligned psnr_y/cb/cr, float_ssim, and FR CAMBI (DO NOT report SDR VMAF as perceptual HDR proof!)
        graph = (
            "[0:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[r];"
            f"[1:V:0]scale={display_w}:{display_h}:flags=lanczos,setpts=PTS-STARTPTS,format=yuv420p10le[d];"
            f"[d][r]libvmaf=model='version={FULL_VMAF_MODEL}':log_fmt=json:log_path={stats0.name}:"
            f"n_threads={n_threads}:n_subsample={n_subsample}:"
            f"feature='name=psnr|name=float_ssim|name=cambi\\:full_ref=true\\:enc_width={enc_w}\\:enc_height={enc_h}\\:enc_bitdepth={enc_bitdepth}'"
        )
        r0 = run_cmd_wait4([
            FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
            "-threads", "1", "-protocol_whitelist", "file", "-i", str(source),
            "-threads", "1", "-protocol_whitelist", "file", "-i", str(encoded),
            "-filter_complex_threads", str(n_threads), "-filter_complex", graph,
            "-an", "-threads", "1", "-f", "null", "-",
        ], cwd=scratch_dir, timeout=1800.0)
        # Also run XPSNR for HDR luminance/chroma perceptual proxy
        xpsnr_graph = (
            "[0:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[r];"
            f"[1:V:0]scale={display_w}:{display_h}:flags=lanczos,setpts=PTS-STARTPTS,format=yuv420p10le[d];"
            "[d][r]xpsnr"
        )
        rx = run_cmd_wait4([
            FFMPEG, "-nostdin", "-hide_banner", "-v", "info",
            "-threads", "1", "-protocol_whitelist", "file", "-i", str(source),
            "-threads", "1", "-protocol_whitelist", "file", "-i", str(encoded),
            "-filter_complex_threads", str(n_threads), "-filter_complex", xpsnr_graph,
            "-an", "-threads", "1", "-f", "null", "-",
        ], cwd=scratch_dir, timeout=1800.0)
        p0 = json.loads(stats0.read_text())
        cambi_key = f"cambi_encbd_{enc_bitdepth}_ench_{enc_h}_encw_{enc_w}"
        rows = []
        for fr in p0["frames"]:
            m = fr["metrics"]
            rows.append({
                "frameNum": fr["frameNum"],
                "float_ssim": m["float_ssim"],
                "psnr_y": m["psnr_y"],
                "psnr_cb": m["psnr_cb"],
                "psnr_cr": m["psnr_cr"],
                "cambi": m[cambi_key],
                "cambi_source": m["cambi_source"],
                "cambi_full_reference": m["cambi_full_reference"],
            })
        stats0.unlink(missing_ok=True)
        return {
            "frames": rows,
            "xpsnr_summary": parse_xpsnr_line(rx["stderr_tail"]),
            "metric_elapsed_s": round(r0["elapsed_s"] + rx["elapsed_s"], 4),
            "metric_max_rss_kib": max(r0["max_rss_kib"], rx["max_rss_kib"]),
        }

    stats0 = scratch_dir / f"{tag}-vmaf0.json"
    stats1 = scratch_dir / f"{tag}-vmaf1.json"
    # Model 0: vmaf_v0.6.1 + psnr + float_ssim + FR cambi
    g0 = (
        "[0:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[r];"
        f"[1:V:0]scale={display_w}:{display_h}:flags=lanczos,setpts=PTS-STARTPTS,format=yuv420p10le[d];"
        f"[d][r]libvmaf=model='version={FULL_VMAF_MODEL}':log_fmt=json:log_path={stats0.name}:"
        f"n_threads={n_threads}:n_subsample={n_subsample}:"
        f"feature='name=psnr|name=float_ssim|name=cambi\\:full_ref=true\\:enc_width={enc_w}\\:enc_height={enc_h}\\:enc_bitdepth={enc_bitdepth}'"
    )
    r0 = run_cmd_wait4([
        FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(source),
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(encoded),
        "-filter_complex_threads", str(n_threads), "-filter_complex", g0,
        "-an", "-threads", "1", "-f", "null", "-",
    ], cwd=scratch_dir, timeout=1800.0)

    # Model 1: vmaf_v1.0.16_3d0h + psnr + float_ssim (match av1_resolution_scout.py:55-56)
    m1 = rf"version={SECONDARY_VMAF_MODEL}\:cambi.enc_width={enc_w}\:cambi.enc_height={enc_h}\:cambi.enc_bitdepth={enc_bitdepth}"
    g1 = (
        "[0:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[r];"
        f"[1:V:0]scale={display_w}:{display_h}:flags=lanczos,setpts=PTS-STARTPTS,format=yuv420p10le[d];"
        f"[d][r]libvmaf=model='{m1}':log_fmt=json:log_path={stats1.name}:"
        f"n_threads={n_threads}:n_subsample={n_subsample}:"
        "feature='name=psnr|name=float_ssim'"
    )
    r1 = run_cmd_wait4([
        FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(source),
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(encoded),
        "-filter_complex_threads", str(n_threads), "-filter_complex", g1,
        "-an", "-threads", "1", "-f", "null", "-",
    ], cwd=scratch_dir, timeout=1800.0)

    p0 = json.loads(stats0.read_text())["frames"]
    p1 = json.loads(stats1.read_text())["frames"]
    stats0.unlink(missing_ok=True)
    stats1.unlink(missing_ok=True)
    assert len(p0) == len(p1), f"frame count mismatch {len(p0)} vs {len(p1)}"
    cambi_key = f"cambi_encbd_{enc_bitdepth}_ench_{enc_h}_encw_{enc_w}"
    rows = []
    for a, b in zip(p0, p1):
        ma, mb = a["metrics"], b["metrics"]
        if cambi_key not in ma:
            raise ValueError(f"Expected {cambi_key}, found {[k for k in ma if 'cambi' in k]}")
        rows.append({
            "frameNum": a["frameNum"],
            "vmaf": ma["vmaf"],
            "vmaf_v1": mb["vmaf"],
            "float_ssim": ma["float_ssim"],
            "psnr_y": ma["psnr_y"],
            "psnr_cb": ma["psnr_cb"],
            "psnr_cr": ma["psnr_cr"],
            "cambi": ma[cambi_key],
            "cambi_source": ma["cambi_source"],
            "cambi_full_reference": ma["cambi_full_reference"],
        })
    return {
        "frames": rows,
        "metric_elapsed_s": round(r0["elapsed_s"] + r1["elapsed_s"], 4),
        "metric_max_rss_kib": max(r0["max_rss_kib"], r1["max_rss_kib"]),
    }


def evaluate_decimal_gate(ref_rows: list[dict], cand_rows: list[dict], window_frames: int, *, hdr_mode: bool = False) -> dict:
    """Exact Decimal arithmetic matching bot/utils/av1_full_scout.py:128-212, generalized cleanly to any integer fps (e.g. 24, 25, 30, 50, 60)."""
    assert len(ref_rows) == len(cand_rows) and len(ref_rows) > 0
    keys = ("float_ssim", "psnr_y", "psnr_cb", "psnr_cr") if hdr_mode else FULL_METRICS + ("vmaf_v1",)
    with localcontext() as ctx:
        ctx.prec = 400
        worst = {}
        mean = {}
        abs_ref_mean = {}
        abs_cand_mean = {}
        negative = {}
        negative_indices = {}
        weak = 0
        weak_examples = []
        sec_weak = 0
        sec_examples = []
        for k in keys:
            deltas = [Decimal(str(b[k])) - Decimal(str(a[k])) for a, b in zip(ref_rows, cand_rows)]
            windows = [sum(deltas[i:i + window_frames]) / len(deltas[i:i + window_frames]) for i in range(0, len(deltas), window_frames)]
            worst[k] = round(float(min(windows)), 6)
            mean[k] = round(float(sum(deltas) / len(deltas)), 6)
            abs_ref_mean[k] = round(float(sum(Decimal(str(a[k])) for a in ref_rows) / len(ref_rows)), 5)
            abs_cand_mean[k] = round(float(sum(Decimal(str(b[k])) for b in cand_rows) / len(cand_rows)), 5)
            negative_indices[k] = [i for i, w in enumerate(windows) if w < 0]
            negative[k] = len(negative_indices[k])
            if k in ("vmaf", "vmaf_v1"):
                losses = [(d, i) for i, d in enumerate(deltas) if d < -2]
                examples = [{"frame": i, "delta": round(float(d), 4)} for d, i in sorted(losses)[:3]]
                if k == "vmaf":
                    weak, weak_examples = len(losses), examples
                else:
                    sec_weak, sec_examples = len(losses), examples

        # FR CAMBI
        cambi_src_match = all(a["cambi_source"] == b["cambi_source"] for a, b in zip(ref_rows, cand_rows))
        if not cambi_src_match:
            raise ValueError("Mismatched cambi_source between reference and candidate")
        c_deltas = [Decimal(str(b["cambi_full_reference"])) - Decimal(str(a["cambi_full_reference"])) for a, b in zip(ref_rows, cand_rows)]
        c_windows = [sum(c_deltas[i:i + window_frames]) / len(c_deltas[i:i + window_frames]) for i in range(0, len(c_deltas), window_frames)]
        c_mean = float(sum(c_deltas) / len(c_deltas))
        c_worst = float(max(c_windows))
        c_pos = [i for i, w in enumerate(c_windows) if w > 0]
        band_ok = (sum(c_deltas) <= 0) and (max(c_windows) <= 0)
        quality_ok = (weak == sec_weak == 0) and (not any(negative.values())) and band_ok
        return {
            "quality_ok": quality_ok,
            "abs_ref_mean": abs_ref_mean,
            "abs_cand_mean": abs_cand_mean,
            "mean_delta": mean,
            "worst_window_delta": worst,
            "negative_windows": negative,
            "negative_window_indices": {k: v[:10] for k, v in negative_indices.items() if v},
            "weak_frames_v0": weak,
            "weak_examples_v0": weak_examples,
            "weak_frames_v1": sec_weak,
            "weak_examples_v1": sec_examples,
            "cambi_mean_delta": round(c_mean, 6),
            "cambi_worst_window_delta": round(c_worst, 6),
            "cambi_positive_windows": len(c_pos),
            "cambi_positive_indices": c_pos[:10],
            "banding_ok": band_ok,
            "window_count": len(c_windows),
            "scored_frames": len(ref_rows),
        }


def encode_x265_ref(src: Path, dst: Path, *, fps_int: int, crf: str = "26", lookahead: int = 14, threads: int = 2, setparams: str | None = None, extra_x265: str = "") -> dict:
    vf = REF_SCALE_FILTER
    if setparams:
        vf = f"{vf},{setparams}"
    x265_params = f"pools={threads}:frame-threads=1:rc-lookahead={lookahead}:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0"
    if extra_x265:
        x265_params = f"{x265_params}:{extra_x265}"
    argv = [
        FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", str(threads), "-protocol_whitelist", "file", "-noautorotate", "-i", str(src),
        "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
        "-vf", vf, "-filter_threads", str(threads), "-g", str(4 * fps_int),
        "-c:v", "libx265", "-preset", "fast", "-crf", str(crf),
        "-x265-params", x265_params,
        "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-threads", str(threads),
        "-movflags", "write_colr", "-video_track_timescale", "90000", "-f", "mp4", str(dst),
    ]
    res = run_cmd_wait4(argv, timeout=3600.0)
    res["argv"] = argv
    return res


def encode_svtav1_cand(
    src: Path,
    dst: Path,
    *,
    fps_int: int,
    out_w: int,
    out_h: int,
    preset: int,
    crf: str,
    svt_params: str,
    threads: int = 2,
    setparams: str | None = None,
) -> dict:
    vf = f"scale={out_w}:{out_h}:flags=lanczos"
    if setparams:
        vf = f"{vf},{setparams}"
    full_params = f"crf={crf}:{svt_params}"
    argv = [
        FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", str(threads), "-protocol_whitelist", "file", "-noautorotate", "-i", str(src),
        "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
        "-vf", vf, "-filter_threads", "1", "-g", str(4 * fps_int),
        "-c:v", "libsvtav1", "-preset", str(preset),
        "-svtav1-params", full_params,
        "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-threads", str(threads),
        "-movflags", "write_colr", "-video_track_timescale", "90000", "-f", "mp4", str(dst),
    ]
    res = run_cmd_wait4(argv, timeout=3600.0)
    res["argv"] = argv
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    out_path = Path(args.out)
    work_dir = Path(cfg["work_dir"])
    work_dir.mkdir(parents=True, exist_ok=True)
    results = []
    if out_path.exists():
        results = json.loads(out_path.read_text()).get("trials", [])
    done_keys = {(r["clip"], r["candidate_id"]) for r in results}

    # Cache references per clip
    ref_cache = {}
    for clip in cfg["clips"]:
        cid = clip["id"]
        src = Path(clip["path"])
        fps_int = int(clip["fps_int"])
        dw, dh = clip["display_w"], clip["display_h"]
        hdr_mode = bool(clip.get("hdr_mode", False))
        setparams = clip.get("setparams")
        extra_x265 = clip.get("extra_x265", "")
        n_subsample = int(clip.get("n_subsample", 1))
        threads = int(clip.get("threads", 2))
        ref_path = work_dir / f"{cid}.ref.x265.mp4"
        need_any = any((cid, c["id"]) not in done_keys for c in clip["candidates"])
        if not need_any:
            continue
        print(f"[clip] {cid} ({dw}x{dh}@{fps_int}, hdr={hdr_mode}, split={clip.get('split','tune')})", flush=True)
        src_probe = probe_stream(src, read_pts=True, read_packets=False)
        src_sha = sha256_file(src)
        ref_enc = encode_x265_ref(src, ref_path, fps_int=fps_int, threads=threads, setparams=setparams, extra_x265=extra_x265)
        ref_probe = probe_stream(ref_path, read_pts=True, read_packets=True)
        ref_score = score_stream_pair(
            src, ref_path, display_w=dw, display_h=dh,
            enc_w=ref_probe["profile"]["width"], enc_h=ref_probe["profile"]["height"],
            scratch_dir=work_dir, tag=f"{cid}-ref", hdr_mode=hdr_mode,
            n_threads=threads, n_subsample=n_subsample,
        )
        ref_info = {
            "path": ref_path,
            "file_bytes": ref_probe["file_bytes"],
            "video_packet_bytes": ref_probe["video_packet_bytes"],
            "packet_count": ref_probe["packet_count"],
            "elapsed_s": ref_enc["elapsed_s"],
            "cpu_s": round(ref_enc["user_s"] + ref_enc["sys_s"], 4),
            "max_rss_kib": ref_enc["max_rss_kib"],
            "metric_elapsed_s": ref_score["metric_elapsed_s"],
            "metric_max_rss_kib": ref_score["metric_max_rss_kib"],
            "profile": {k: ref_probe["profile"][k] for k in ("width", "height", "vcodec", "pix_fmt", "color_range", "color_space", "color_transfer", "color_primaries", "sample_aspect_ratio")},
            "pts_count": ref_probe["pts_count"],
            "xpsnr_summary": ref_score.get("xpsnr_summary", ""),
            "argv": ref_enc["argv"],
        }
        ref_residue = check_10bit_residue(ref_path, ref_probe["profile"]["width"], ref_probe["profile"]["height"], 0) if hdr_mode or clip.get("check_10bit") else None
        ref_cache[cid] = (src_probe, src_sha, ref_probe, ref_score, ref_info, ref_residue)
        print(f"  ref: {ref_info['file_bytes']}B (pkt {ref_info['video_packet_bytes']}B) in {ref_info['elapsed_s']}s rss={ref_info['max_rss_kib']}KiB", flush=True)

        for cand in clip["candidates"]:
            cand_id = cand["id"]
            if (cid, cand_id) in done_keys:
                continue
            cand_path = work_dir / f"{cid}.{cand_id}.mp4"
            out_w, out_h = cand["out_w"], cand["out_h"]
            try:
                c_enc = encode_svtav1_cand(
                    src, cand_path, fps_int=fps_int, out_w=out_w, out_h=out_h,
                    preset=cand["preset"], crf=cand["crf"], svt_params=cand["svt_params"],
                    threads=threads, setparams=setparams,
                )
                c_probe = probe_stream(cand_path, read_pts=True, read_packets=True)
                c_score = score_stream_pair(
                    src, cand_path, display_w=dw, display_h=dh,
                    enc_w=c_probe["profile"]["width"], enc_h=c_probe["profile"]["height"],
                    scratch_dir=work_dir, tag=f"{cid}-{cand_id}", hdr_mode=hdr_mode,
                    n_threads=threads, n_subsample=n_subsample,
                )
                win_frames = max(1, fps_int // n_subsample)
                gate = evaluate_decimal_gate(ref_score["frames"], c_score["frames"], win_frames, hdr_mode=hdr_mode)
                file_ok = c_probe["file_bytes"] <= ref_probe["file_bytes"]
                pkt_ok = c_probe["video_packet_bytes"] <= ref_probe["video_packet_bytes"]
                pts_ok = (src_probe["pts_rel"] == ref_probe["pts_rel"] == c_probe["pts_rel"])
                color_ok = quality_first_display_color_qualified(
                    src_probe["profile"], src_probe["profile"], ref_probe["profile"], c_probe["profile"]
                )
                shape_ok = (
                    (c_probe["profile"]["width"], c_probe["profile"]["height"]) == (out_w, out_h)
                    and c_probe["profile"]["vcodec"] == "av1"
                    and c_probe["profile"]["pix_fmt"] == "yuv420p10le"
                )
                hdr_md_ok = True
                if hdr_mode:
                    hdr_md_ok = (
                        c_probe["profile"]["color_transfer"] == "smpte2084"
                        and c_probe["profile"]["color_primaries"] == "bt2020"
                        and c_probe["profile"]["color_space"] == "bt2020nc"
                    )
                cand_residue = check_10bit_residue(cand_path, out_w, out_h, 0) if hdr_mode or clip.get("check_10bit") else None
                passed = bool(file_ok and pkt_ok and pts_ok and color_ok and shape_ok and hdr_md_ok and gate["quality_ok"])
                file_delta_pct = round(100.0 * (c_probe["file_bytes"] - ref_probe["file_bytes"]) / ref_probe["file_bytes"], 2)
                pkt_delta_pct = round(100.0 * (c_probe["video_packet_bytes"] - ref_probe["video_packet_bytes"]) / ref_probe["video_packet_bytes"], 2)
                reject_reasons = []
                if not file_ok:
                    reject_reasons.append("file_bytes")
                if not pkt_ok:
                    reject_reasons.append("packet_bytes")
                if not pts_ok:
                    reject_reasons.append("pts_mismatch")
                if not color_ok:
                    reject_reasons.append("color_continuity")
                if not shape_ok:
                    reject_reasons.append("shape_or_codec")
                if not hdr_md_ok:
                    reject_reasons.append("hdr_tags")
                if gate["weak_frames_v0"] > 0:
                    reject_reasons.append(f"weak_v0({gate['weak_frames_v0']})")
                if gate["weak_frames_v1"] > 0:
                    reject_reasons.append(f"weak_v1({gate['weak_frames_v1']})")
                if any(gate["negative_windows"].values()):
                    neg_s = ",".join(f"{k}:{v}" for k, v in gate["negative_windows"].items() if v)
                    reject_reasons.append(f"neg_win({neg_s})")
                if not gate["banding_ok"]:
                    reject_reasons.append(f"cambi({gate['cambi_positive_windows']})")
                row = {
                    "clip": cid,
                    "category": clip.get("category", "sdr"),
                    "license": clip.get("license", ""),
                    "split": clip.get("split", "tune"),
                    "source_sha256": src_sha,
                    "display_shape": [dw, dh],
                    "fps_int": fps_int,
                    "hdr_mode": hdr_mode,
                    "candidate_id": cand_id,
                    "out_shape": [out_w, out_h],
                    "preset": cand["preset"],
                    "crf": cand["crf"],
                    "svt_params": cand["svt_params"],
                    "ref": {k: v for k, v in ref_info.items() if k != "path"},
                    "ref_10bit_residue": ref_residue,
                    "cand_file_bytes": c_probe["file_bytes"],
                    "cand_video_packet_bytes": c_probe["video_packet_bytes"],
                    "cand_packet_count": c_probe["packet_count"],
                    "cand_sha256": sha256_file(cand_path),
                    "cand_elapsed_s": c_enc["elapsed_s"],
                    "cand_cpu_s": round(c_enc["user_s"] + c_enc["sys_s"], 4),
                    "cand_max_rss_kib": c_enc["max_rss_kib"],
                    "cand_metric_elapsed_s": c_score["metric_elapsed_s"],
                    "cand_metric_max_rss_kib": c_score["metric_max_rss_kib"],
                    "cand_profile": {k: c_probe["profile"][k] for k in ("width", "height", "vcodec", "pix_fmt", "color_range", "color_space", "color_transfer", "color_primaries", "sample_aspect_ratio")},
                    "cand_side_data_types": [sd.get("side_data_type") for sd in c_probe["profile"]["side_data_list"]],
                    "cand_10bit_residue": cand_residue,
                    "cand_xpsnr_summary": c_score.get("xpsnr_summary", ""),
                    "file_delta_pct": file_delta_pct,
                    "pkt_delta_pct": pkt_delta_pct,
                    "speed_ratio_vs_x265": round(c_enc["elapsed_s"] / max(ref_info["elapsed_s"], 1e-6), 2),
                    "file_ok": file_ok,
                    "pkt_ok": pkt_ok,
                    "pts_ok": pts_ok,
                    "color_ok": color_ok,
                    "shape_ok": shape_ok,
                    "hdr_md_ok": hdr_md_ok,
                    "gate": gate,
                    "verdict": "PASS" if passed else "REJECT",
                    "reject_reasons": reject_reasons,
                    "cand_argv": c_enc["argv"],
                }
                results.append(row)
                out_path.write_text(json.dumps({
                    "ffmpeg_version": "n8.1.3-1018-g945159fc5b-20261130",
                    "svt_av1_version": "v4.3.0-152-g5fdf6b2f3",
                    "x265_version": "4.3+115-217c4f9b",
                    "trials": results,
                }, indent=2))
                verdict_s = "PASS" if passed else f"REJECT({','.join(reject_reasons)})"
                vmaf_s = "" if hdr_mode else f" v0={gate['mean_delta']['vmaf']:+.3f} v1={gate['mean_delta']['vmaf_v1']:+.3f}"
                print(
                    f"  {cand_id}: file={file_delta_pct:+.2f}% pkt={pkt_delta_pct:+.2f}%"
                    f"{vmaf_s} cambi={gate['cambi_worst_window_delta']:+.4f}"
                    f" {c_enc['elapsed_s']:.1f}s ({row['speed_ratio_vs_x265']}x) rss={c_enc['max_rss_kib']}KiB -> {verdict_s}",
                    flush=True,
                )
            finally:
                cand_path.unlink(missing_ok=True)
        ref_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
