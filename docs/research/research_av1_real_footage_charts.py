#!/usr/bin/env python3
"""Generate independent measured SVG charts and Markdown tables from raw AV1 research JSONs."""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path


def _esc(s: object) -> str:
    return html.escape(str(s), quote=True)


def render_av1_matrix_svg(trials: list[dict], out_path: Path, title: str, subtitle: str) -> None:
    """Render a crisp measured horizontal bar chart of file-delta %, VMAF/CAMBI gate status, and speed ratio."""
    row_h = 26
    top_pad = 128
    bottom_pad = 92
    n = len(trials)
    h = top_pad + max(n, 1) * row_h + bottom_pad
    w = 1290

    max_abs_pct = max([abs(float(t["file_delta_pct"])) for t in trials] + [20.0])
    scale_pct = max(max_abs_pct, 50.0)
    bar_zero_x = 605
    bar_half_w = 165.0

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img">',
        f'<rect width="{w}" height="{h}" fill="#eff5f8"/>',
        '<g font-family="system-ui,Segoe UI,Helvetica,Arial,sans-serif">',
        f'<text x="28" y="38" font-size="24" font-weight="750" fill="#132b3d">{_esc(title)}</text>',
        f'<text x="28" y="62" font-size="13.5" fill="#496477">{_esc(subtitle)}</text>',
        f'<rect x="24" y="78" width="{w-48}" height="{h-152}" rx="12" fill="#ffffff" stroke="#c9dae6"/>',
        # Column headers
        '<text x="40" y="106" font-size="12" font-weight="700" fill="#132b3d">Source (split) / Candidate</text>',
        f'<text x="{bar_zero_x}" y="106" text-anchor="middle" font-size="12" font-weight="700" fill="#132b3d">File Δ vs x265 ref (±{scale_pct:.0f}% scale)</text>',
        '<text x="845" y="106" font-size="12" font-weight="700" fill="#132b3d">VMAF Δ (V0 / V1) or XPSNR</text>',
        '<text x="1045" y="106" font-size="12" font-weight="700" fill="#132b3d">CAMBI Δ</text>',
        '<text x="1125" y="106" font-size="12" font-weight="700" fill="#132b3d">Speed</text>',
        '<text x="1190" y="106" font-size="12" font-weight="700" fill="#132b3d">Verdict</text>',
        f'<line x1="36" y1="116" x2="{w-36}" y2="116" stroke="#dde7ee"/>',
        f'<line x1="{bar_zero_x}" y1="118" x2="{bar_zero_x}" y2="{top_pad + n*row_h}" stroke="#9ab0bf" stroke-dasharray="3,3"/>',
    ]

    for idx, t in enumerate(trials):
        y = top_pad + idx * row_h
        if idx % 2 == 1:
            lines.append(f'<rect x="30" y="{y-16}" width="{w-60}" height="{row_h}" fill="#f7fafc"/>')
        passed = t["verdict"] == "PASS"
        col = "#147744" if passed else "#b64839"
        f_delta = float(t["file_delta_pct"])
        bw = min(bar_half_w, max(2.0, abs(f_delta) / scale_pct * bar_half_w))
        bx = bar_zero_x - bw if f_delta <= 0 else bar_zero_x
        lbl = f'{t["clip"]} [{t["split"]}] · {t["candidate_id"]}'
        if len(lbl) > 54:
            lbl = lbl[:52] + "…"
        lines.append(f'<text x="40" y="{y}" font-size="11.0" fill="#132b3d">{_esc(lbl)}</text>')
        lines.append(f'<rect x="{bx:.1f}" y="{y-10}" width="{bw:.1f}" height="12" rx="3" fill="{col}"/>')
        txt_x = bx - 5 if f_delta <= 0 else bx + bw + 5
        anchor = "end" if f_delta <= 0 else "start"
        lines.append(f'<text x="{txt_x:.1f}" y="{y}" text-anchor="{anchor}" font-size="10.0" font-weight="650" fill="{col}">{f_delta:+.2f}%</text>')

        g = t["gate"]
        if t.get("hdr_mode"):
            cx = t.get("cand_xpsnr_summary") or {}
            rx = (t.get("ref") or {}).get("xpsnr_summary") or {}
            dy = (cx["y"] - rx["y"]) if (cx.get("y") is not None and rx.get("y") is not None) else None
            q_str = f"HDR XPSNR Y {dy:+.2f} dB" if dy is not None else "HDR code-val only"
        else:
            q_str = f'{g["mean_delta"]["vmaf"]:+.2f} / {g["mean_delta"]["vmaf_v1"]:+.2f} (w:{g["weak_frames_v0"]}/{g["weak_frames_v1"]})'
        lines.append(f'<text x="845" y="{y}" font-size="10.8" fill="#1f3b4d">{_esc(q_str)}</text>')
        c_col = "#147744" if g["banding_ok"] else "#b64839"
        lines.append(f'<text x="1045" y="{y}" font-size="10.8" fill="{c_col}">{g["cambi_worst_window_delta"]:+.4f}</text>')
        lines.append(f'<text x="1125" y="{y}" font-size="10.8" fill="#496477">{t["speed_ratio_vs_x265"]:.2f}×</text>')
        lines.append(f'<text x="1190" y="{y}" font-size="10.8" font-weight="700" fill="{col}">{_esc(t["verdict"])}</text>')

    n_pass = sum(1 for t in trials if t["verdict"] == "PASS")
    n_rej = len(trials) - n_pass
    lines += [
        f'<rect x="24" y="{h-64}" width="{w-48}" height="46" rx="10" fill="#fff4dc" stroke="#e0c47c"/>',
        f'<text x="42" y="{h-43}" font-size="12.5" font-weight="700" fill="#875a08">Measured summary: {n_pass} PASS / {n_rej} REJECT across {len(trials)} real-footage evaluations · Production defaults unchanged.</text>',
        f'<text x="42" y="{h-26}" font-size="11.2" fill="#875a08">Strict gate: file &amp; video-pkt bytes ≤ ref, exact PTS/color, dual VMAF + SSIM + Y/Cb/Cr PSNR, 0 weak frames, 0 neg 1s windows, FR CAMBI ≤ 0. HDR excludes SDR VMAF as perceptual proof.</text>',
        '</g></svg>',
    ]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_endurance_svg(data: dict, out_path: Path) -> None:
    """Render full-stack 1 GB cgroup v2 endurance chart showing peak, anon, file, FFmpeg RSS, and loop lag."""
    scenarios = list(data["scenarios"].items())
    row_h = 64
    top_pad = 122
    h = top_pad + len(scenarios) * row_h + 90
    w = 1080
    bar_x = 290
    bar_w = 500
    limit = 1_000_000_000

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img">',
        f'<rect width="{w}" height="{h}" fill="#eff5f8"/>',
        '<g font-family="system-ui,Segoe UI,Helvetica,Arial,sans-serif">',
        '<text x="28" y="38" font-size="24" font-weight="750" fill="#132b3d">Full-Stack 1 GB / 2 vCPU Cgroup v2 Endurance</text>',
        '<text x="28" y="62" font-size="13.5" fill="#496477">Co-resident Enc-v2 bot + aiohttp/SSE + MongoDB 7 outside cgroup + pinned FFmpeg 8.1.3 / SVT-AV1 4.3</text>',
        f'<rect x="24" y="78" width="{w-48}" height="{h-146}" rx="12" fill="#ffffff" stroke="#c9dae6"/>',
        f'<text x="{bar_x}" y="106" font-size="11.5" fill="#496477">0 MB</text>',
        f'<text x="{bar_x + bar_w}" y="106" text-anchor="end" font-size="11.5" fill="#496477">1,000,000,000 B hard limit (0 swap)</text>',
        '<text x="820" y="106" font-size="11.5" font-weight="700" fill="#132b3d">Loop p95/max · OOM · FDs</text>',
    ]
    for i, (name, s) in enumerate(scenarios):
        y = top_pad + i * row_h
        peak = s.get("cgroup_peak_current_b", 0)
        anon = s.get("peak_anon_b", 0)
        ff = s.get("ffmpeg_peak_rss_b", 0)
        p_w = min(bar_w, peak / limit * bar_w)
        a_w = min(bar_w, anon / limit * bar_w)
        lines.append(f'<text x="42" y="{y+14}" font-size="12.5" font-weight="700" fill="#132b3d">{_esc(name)}</text>')
        lines.append(f'<text x="42" y="{y+31}" font-size="10.8" fill="#496477">wall {s.get("duration_s",0):.1f}s · cpu {s.get("cpu_avg_cores",0):.2f} cores · thr {s.get("cpu_throttled_s",0):.1f}s</text>')
        lines.append(f'<rect x="{bar_x}" y="{y+4}" width="{bar_w}" height="18" rx="4" fill="#e6eef3"/>')
        lines.append(f'<rect x="{bar_x}" y="{y+4}" width="{p_w:.1f}" height="18" rx="4" fill="#89bcc4"/>')
        lines.append(f'<rect x="{bar_x}" y="{y+4}" width="{a_w:.1f}" height="18" rx="4" fill="#107c83"/>')
        lines.append(f'<text x="{bar_x}" y="{y+37}" font-size="10.8" fill="#1f3b4d">peak {peak/1e6:.1f} MB ({peak/limit*100:.1f}%) · anon {anon/1e6:.1f} MB · FFmpeg RSS {ff/1e6:.1f} MB</text>')
        oom_col = "#147744" if s.get("oom_kill", 0) == 0 and s.get("oom", 0) == 0 else "#b64839"
        lines.append(f'<text x="820" y="{y+14}" font-size="11.5" font-weight="700" fill="{oom_col}">oom={s.get("oom",0)}/{s.get("oom_kill",0)}</text>')
        lines.append(f'<text x="820" y="{y+32}" font-size="10.8" fill="#496477">lag {s.get("loop_lag_p95_ms",0):.1f}/{s.get("loop_lag_max_ms",0):.1f} ms · FD {s.get("peak_fds",0)}</text>')

    lines += [
        f'<rect x="24" y="{h-54}" width="{w-48}" height="38" rx="10" fill="#e8f5ee" stroke="#9fd4b5"/>',
        f'<text x="42" y="{h-31}" font-size="12" font-weight="650" fill="#147744">Teal = peak anon RAM · Light teal = total peak cgroup (anon+file+kernel). HTTP ok={data.get("http_ok",0)} err={data.get("http_err",0)} · SSE lines={data.get("sse_events",0)} · Prefetch={data.get("prefetch_bytes_written",0)//(1024*1024)} MiB.</text>',
        '</g></svg>',
    ]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "av1":
        raw = json.loads(Path(sys.argv[2]).read_text())
        render_av1_matrix_svg(raw["trials"], Path(sys.argv[3]), sys.argv[4], sys.argv[5])
    elif mode == "endurance":
        raw = json.loads(Path(sys.argv[2]).read_text())
        render_endurance_svg(raw, Path(sys.argv[3]))
