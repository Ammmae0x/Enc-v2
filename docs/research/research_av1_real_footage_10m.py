#!/usr/bin/env python3
"""Continuous 10-minute (600s, 14,400 frames) Tears of Steel trial: x265 ref vs SVT-AV1 P4/P6 vb2."""
from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
import time
from decimal import Decimal, localcontext
from pathlib import Path

SCRATCH = Path("/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/cb3fff3d-c63e-4ca4-af86-ddec35e9ce7d/scratch")
OUT_DIR = SCRATCH / "tos10m"
OUT_DIR.mkdir(parents=True, exist_ok=True)
FFMPEG = str(SCRATCH / "tools/ffmpeg")
FFPROBE = str(SCRATCH / "tools/ffprobe")
SRC = str(SCRATCH / "media/tears_of_steel_1080p.webm")
RESULT_JSON = OUT_DIR / "results.json"
STATUS_JSON = OUT_DIR / "status.json"

DURATION_S = 600
FPS = 24
SUBSAMPLE = 12  # 2 fps scored continuously across all 600s (1,200 scored frames / 600 1s windows)
DISPLAY_W, DISPLAY_H = 1920, 800
CAND_W, CAND_H = 1600, 666
VB2 = "lp=2:lookahead=8:hierarchical-levels=4:tune=0:aq-mode=2:enable-variance-boost=1:variance-boost-strength=2:qp-scale-compress-strength=1:luminance-qp-bias=0"


def set_status(stage: str, **extra):
    payload = {"stage": stage, "ts": time.time(), **extra}
    tmp = STATUS_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    tmp.replace(STATUS_JSON)
    print(f"[status] {stage} {extra}", flush=True)


def run_wait4(argv: list[str], cwd: Path) -> dict:
    t0 = time.monotonic()
    p = subprocess.Popen(argv, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    _, status, rusage = os.wait4(p.pid, 0)
    elapsed = time.monotonic() - t0
    out = p.stdout.read() if p.stdout else ""
    err = p.stderr.read() if p.stderr else ""
    p.stdout and p.stdout.close()
    p.stderr and p.stderr.close()
    rc = os.waitstatus_to_exitcode(status)
    if rc != 0:
        raise RuntimeError(f"cmd failed rc={rc}: {' '.join(argv[:12])}...\n{err[-1500:]}")
    return {
        "rc": rc,
        "elapsed_s": round(elapsed, 3),
        "cpu_user_s": round(rusage.ru_utime, 3),
        "cpu_sys_s": round(rusage.ru_stime, 3),
        "max_rss_kib": int(rusage.ru_maxrss),
        "stdout": out,
        "stderr_tail": err[-1000:],
    }


def probe_video(path: Path) -> dict:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,width,height,pix_fmt,color_range,color_space,color_transfer,color_primaries,r_frame_rate,avg_frame_rate,nb_frames,duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    st = json.loads(r.stdout)["streams"][0]
    rp = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts,size", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    pkts = json.loads(rp.stdout)["packets"]
    pkt_bytes = sum(int(p["size"]) for p in pkts)
    pts_list = sorted(int(p["pts"]) for p in pkts if "pts" in p)
    return {
        "file_bytes": path.stat().st_size,
        "video_packet_bytes": pkt_bytes,
        "packet_count": len(pkts),
        "stream": st,
        "pts_hash": hash(tuple(pts_list)) & 0xFFFFFFFFFFFFFFFF,
        "first_pts": pts_list[:5],
        "last_pts": pts_list[-5:],
        "pts_exact_count": len(pkts) == DURATION_S * FPS,
        "pts_list_sha": __import__("hashlib").sha256(",".join(map(str, pts_list)).encode()).hexdigest()[:16],
    }


def compute_metrics(encoded: Path, tag: str, enc_w: int, enc_h: int) -> dict:
    stats0 = OUT_DIR / f"{tag}-vmaf0.json"
    stats1 = OUT_DIR / f"{tag}-vmaf1.json"
    g0 = (
        "[0:V:0]setpts=PTS-STARTPTS,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709,format=yuv420p10le[r];"
        f"[1:V:0]scale={DISPLAY_W}:{DISPLAY_H}:flags=lanczos,setpts=PTS-STARTPTS,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709,format=yuv420p10le[d];"
        f"[d][r]libvmaf=model='version=vmaf_v0.6.1':log_fmt=json:log_path={stats0.name}:"
        f"n_threads=4:n_subsample={SUBSAMPLE}:"
        f"feature='name=psnr|name=float_ssim|name=cambi\\:full_ref=true\\:enc_width={enc_w}\\:enc_height={enc_h}\\:enc_bitdepth=10'"
    )
    set_status(f"metrics_{tag}_v0")
    r0 = run_wait4([
        FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        "-threads", "2", "-t", str(DURATION_S), "-protocol_whitelist", "file", "-i", SRC,
        "-threads", "2", "-t", str(DURATION_S), "-protocol_whitelist", "file", "-i", str(encoded),
        "-filter_complex_threads", "4", "-filter_complex", g0,
        "-an", "-threads", "1", "-f", "null", "-",
    ], cwd=OUT_DIR)
    m1 = rf"version=vmaf_v1.0.16_3d0h\:cambi.enc_width={enc_w}\:cambi.enc_height={enc_h}\:cambi.enc_bitdepth=10"
    g1 = (
        "[0:V:0]setpts=PTS-STARTPTS,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709,format=yuv420p10le[r];"
        f"[1:V:0]scale={DISPLAY_W}:{DISPLAY_H}:flags=lanczos,setpts=PTS-STARTPTS,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709,format=yuv420p10le[d];"
        f"[d][r]libvmaf=model='{m1}':log_fmt=json:log_path={stats1.name}:"
        f"n_threads=4:n_subsample={SUBSAMPLE}:feature='name=psnr|name=float_ssim'"
    )
    set_status(f"metrics_{tag}_v1")
    r1 = run_wait4([
        FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        "-threads", "2", "-t", str(DURATION_S), "-protocol_whitelist", "file", "-i", SRC,
        "-threads", "2", "-t", str(DURATION_S), "-protocol_whitelist", "file", "-i", str(encoded),
        "-filter_complex_threads", "4", "-filter_complex", g1,
        "-an", "-threads", "1", "-f", "null", "-",
    ], cwd=OUT_DIR)
    p0 = json.loads(stats0.read_text())["frames"]
    p1 = json.loads(stats1.read_text())["frames"]
    stats0.unlink(missing_ok=True)
    stats1.unlink(missing_ok=True)
    assert len(p0) == len(p1), (len(p0), len(p1))
    rows = []
    for a, b in zip(p0, p1):
        ma, mb = a["metrics"], b["metrics"]
        rows.append({
            "frameNum": a["frameNum"],
            "vmaf": ma["vmaf"],
            "vmaf_v1": mb["vmaf"],
            "float_ssim": ma["float_ssim"],
            "psnr_y": ma["psnr_y"],
            "psnr_cb": ma["psnr_cb"],
            "psnr_cr": ma["psnr_cr"],
            "cambi_source": ma["cambi_source"],
            "cambi_full_reference": ma["cambi_full_reference"],
        })
    return {
        "frames": rows,
        "metric_elapsed_s": round(r0["elapsed_s"] + r1["elapsed_s"], 3),
        "metric_max_rss_kib": max(r0["max_rss_kib"], r1["max_rss_kib"]),
    }


def eval_gate(ref_rows: list[dict], cand_rows: list[dict]) -> dict:
    assert len(ref_rows) == len(cand_rows) and len(ref_rows) > 0
    wf = max(1, FPS // SUBSAMPLE)  # 2 scored frames per 1-second window
    keys = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr", "vmaf_v1")
    with localcontext() as ctx:
        ctx.prec = 400
        mean_d, worst_w, neg_w, abs_ref, abs_cand = {}, {}, {}, {}, {}
        weak0, weak1, ex0, ex1 = 0, 0, [], []
        for k in keys:
            deltas = [Decimal(str(b[k])) - Decimal(str(a[k])) for a, b in zip(ref_rows, cand_rows)]
            wins = [sum(deltas[i:i + wf]) / len(deltas[i:i + wf]) for i in range(0, len(deltas), wf)]
            mean_d[k] = round(float(sum(deltas) / len(deltas)), 6)
            worst_w[k] = round(float(min(wins)), 6)
            neg_w[k] = sum(1 for w in wins if w < 0)
            abs_ref[k] = round(float(sum(Decimal(str(a[k])) for a in ref_rows) / len(ref_rows)), 5)
            abs_cand[k] = round(float(sum(Decimal(str(b[k])) for b in cand_rows) / len(cand_rows)), 5)
            if k in ("vmaf", "vmaf_v1"):
                losses = [(d, cand_rows[i]["frameNum"]) for i, d in enumerate(deltas) if d < -2]
                ex = [{"frame": fn, "delta": round(float(d), 4)} for d, fn in sorted(losses)[:5]]
                if k == "vmaf":
                    weak0, ex0 = len(losses), ex
                else:
                    weak1, ex1 = len(losses), ex
        c_deltas = [Decimal(str(b["cambi_full_reference"])) - Decimal(str(a["cambi_full_reference"])) for a, b in zip(ref_rows, cand_rows)]
        c_wins = [sum(c_deltas[i:i + wf]) / len(c_deltas[i:i + wf]) for i in range(0, len(c_deltas), wf)]
        c_pos = sum(1 for w in c_wins if w > 0)
        band_ok = (sum(c_deltas) <= 0) and (max(c_wins) <= 0)
        return {
            "scored_frames": len(ref_rows),
            "subsample": SUBSAMPLE,
            "window_count": len(c_wins),
            "abs_ref_mean": abs_ref,
            "abs_cand_mean": abs_cand,
            "mean_delta": mean_d,
            "worst_window_delta": worst_w,
            "negative_windows": neg_w,
            "weak_frames_v0": weak0,
            "weak_examples_v0": ex0,
            "weak_frames_v1": weak1,
            "weak_examples_v1": ex1,
            "cambi_mean_delta": round(float(sum(c_deltas) / len(c_deltas)), 6),
            "cambi_worst_window_delta": round(float(max(c_wins)), 6),
            "cambi_positive_windows": c_pos,
            "banding_ok": band_ok,
            "quality_ok": (weak0 == weak1 == 0) and (not any(neg_w.values())) and band_ok,
        }


def save_results(data: dict):
    tmp = RESULT_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(RESULT_JSON)


def main():
    results = {
        "source": "tears_of_steel_1080p.webm",
        "license": "CC-BY 3.0 (Blender Foundation — Tears of Steel)",
        "duration_s": DURATION_S,
        "frames_target": DURATION_S * FPS,
        "subsample": SUBSAMPLE,
        "note": "Continuous 600s (10 min, 14,400 frames) live-action decode/encode. Both ref and cand set explicit tv/bt709. Scored continuously across all 600s at n_subsample=12 (2 fps, 1,200 scored frames across 600 1s windows). Note: on 1920x800 ultrawide, production height-cap _FILTER yields 1728x720 (1,244,160 px) for x265 while width-cap 1600 yields 1600x666 (1,065,600 px, -14.3% px) for SVT-AV1. Uses pools=4 (x265, byte-identical to pools=2 on 10s probe) and lp=2 (SVT-AV1) on 4-vCPU AVX-512 host.",
        "reference": None,
        "candidates": [],
    }
    ref_out = OUT_DIR / "tos_600s_ref_x265.mp4"
    ref_argv = [
        FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", "4", "-t", str(DURATION_S), "-protocol_whitelist", "file", "-noautorotate", "-i", SRC,
        "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
        "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
        "-filter_threads", "2", "-g", "96",
        "-c:v", "libx265", "-preset", "fast", "-crf", "26",
        "-x265-params", "pools=4:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0",
        "-fps_mode", "passthrough", "-enc_time_base", "demux", "-threads", "4",
        "-movflags", "write_colr", "-video_track_timescale", "90000", "-f", "mp4", str(ref_out),
    ]
    set_status("encode_ref_x265")
    ref_run = run_wait4(ref_argv, OUT_DIR)
    ref_probe = probe_video(ref_out)
    ref_metrics = compute_metrics(ref_out, "ref_x265", ref_probe["stream"]["width"], ref_probe["stream"]["height"])
    results["reference"] = {
        "id": "x265_720p_q26_la14_pools4",
        "argv": ref_argv,
        "elapsed_s": ref_run["elapsed_s"],
        "cpu_user_s": ref_run["cpu_user_s"],
        "cpu_sys_s": ref_run["cpu_sys_s"],
        "max_rss_kib": ref_run["max_rss_kib"],
        "metric_elapsed_s": ref_metrics["metric_elapsed_s"],
        "metric_max_rss_kib": ref_metrics["metric_max_rss_kib"],
        **ref_probe,
    }
    save_results(results)

    cands = [
        ("svt_p6_900p_q41_vb2_lp2", 6, "41"),
        ("svt_p4_900p_q41_vb2_lp2", 4, "41"),
    ]
    for cid, preset, crf in cands:
        out = OUT_DIR / f"tos_600s_{cid}.mp4"
        argv = [
            FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
            "-threads", "4", "-t", str(DURATION_S), "-protocol_whitelist", "file", "-noautorotate", "-i", SRC,
            "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
            "-vf", f"scale={CAND_W}:{CAND_H}:flags=lanczos,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            "-filter_threads", "2", "-g", "96",
            "-c:v", "libsvtav1", "-preset", str(preset), "-svtav1-params", f"crf={crf}:{VB2}",
            "-fps_mode", "passthrough", "-enc_time_base", "demux", "-threads", "4",
            "-movflags", "write_colr", "-video_track_timescale", "90000", "-f", "mp4", str(out),
        ]
        set_status(f"encode_{cid}")
        run = run_wait4(argv, OUT_DIR)
        probe = probe_video(out)
        metrics = compute_metrics(out, cid, probe["stream"]["width"], probe["stream"]["height"])
        gate = eval_gate(ref_metrics["frames"], metrics["frames"])
        file_ok = probe["file_bytes"] <= ref_probe["file_bytes"]
        pkt_ok = probe["video_packet_bytes"] <= ref_probe["video_packet_bytes"]
        pts_ok = probe["pts_exact_count"] and (probe["pts_list_sha"] == ref_probe["pts_list_sha"])
        st = probe["stream"]
        color_ok = (st.get("color_space") == "bt709" and st.get("color_transfer") == "bt709" and st.get("color_primaries") == "bt709")
        reasons = []
        if not file_ok: reasons.append("file_bytes")
        if not pkt_ok: reasons.append("packet_bytes")
        if not pts_ok: reasons.append("pts_count")
        if not color_ok: reasons.append("color_tags")
        if gate["weak_frames_v0"]: reasons.append(f"weak_v0({gate['weak_frames_v0']})")
        if gate["weak_frames_v1"]: reasons.append(f"weak_v1({gate['weak_frames_v1']})")
        neg_s = [f"{k}:{v}" for k, v in gate["negative_windows"].items() if v]
        if neg_s: reasons.append(f"neg_win({','.join(neg_s)})")
        if not gate["banding_ok"]: reasons.append(f"cambi({gate['cambi_positive_windows']})")
        verdict = "PASS" if (file_ok and pkt_ok and pts_ok and color_ok and gate["quality_ok"]) else "REJECT"
        results["candidates"].append({
            "id": cid,
            "preset": preset,
            "crf": crf,
            "svt_params": f"crf={crf}:{VB2}",
            "argv": argv,
            "elapsed_s": run["elapsed_s"],
            "speed_ratio_vs_x265": round(run["elapsed_s"] / ref_run["elapsed_s"], 3),
            "cpu_user_s": run["cpu_user_s"],
            "cpu_sys_s": run["cpu_sys_s"],
            "max_rss_kib": run["max_rss_kib"],
            "metric_elapsed_s": metrics["metric_elapsed_s"],
            "metric_max_rss_kib": metrics["metric_max_rss_kib"],
            "file_delta_pct": round((probe["file_bytes"] - ref_probe["file_bytes"]) / ref_probe["file_bytes"] * 100.0, 3),
            "pkt_delta_pct": round((probe["video_packet_bytes"] - ref_probe["video_packet_bytes"]) / ref_probe["video_packet_bytes"] * 100.0, 3),
            "file_ok": file_ok,
            "pkt_ok": pkt_ok,
            "pts_ok": pts_ok,
            "color_ok": color_ok,
            "gate": gate,
            "verdict": verdict,
            "reject_reasons": reasons,
            **probe,
        })
        save_results(results)
        out.unlink(missing_ok=True)
    ref_out.unlink(missing_ok=True)
    set_status("DONE", verdict=[c["verdict"] for c in results["candidates"]])


if __name__ == "__main__":
    main()
