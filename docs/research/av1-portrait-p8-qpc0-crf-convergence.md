# Portrait P8 / Tune4 / QPC0 fractional CRF quality frontier

> Research only. No change to production defaults, active codec, admission rules, queue, deployment or settings.

![Measured independent chroma convergence](av1-portrait-p8-qpc0-crf-convergence.svg)

## Question

Earlier P8 Q40 passed every strict full-encode gate on the initial neutral motion fixture but missed one Cr PSNR window in a separate mixed-contrast/noise fixture (−0.282865 dB). Rather than accept an average or relax the threshold, progressively lower the precise CRF with the same P8 Tune4 explicit QPC strength 0 and exact low-memory governor, then recheck independent content. The source-scoped preview remains report-only.

## Reproduction

- FFmpeg 8.1.3 with SVT-AV1 4.3.0, two-CPU affinity, 60 seconds per fixture at 1080×1920, 30fps H.264 8-bit 4:2:0, input encoded ultrafast CRF20, GOP120, `setsar=1`, no audio. Motion uses `testsrc2`; mixed holdout uses `testsrc2` with `eq=contrast=0.62:brightness=-0.06:enable='between(t,15,35)',noise=alls=4:allf=t+u:all_seed=27189`; distinct holdout uses `testsrc` with `eq=contrast=0.81:brightness=-0.03:enable='between(t,20,40)',noise=alls=5:allf=t+u:all_seed=45271`. This is neutral generated footage, not real production data.
- Exact shared filter `scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4`; 406×720, 10-bit, exact 9:16 display aspect; GOP120. x265 reference `fast`, CRF26, `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`; two filter threads. SVT P8/T4/QPC0 explicit fractional CRF, actual governor `lp=1:lookahead=8:hierarchical-levels=4`, one filter thread.
- Full libvmaf/float SSIM/PSNR Y,Cb,Cr every one of 1,800 normalized aligned decoded frames. Strict gate: all 60 local one-second mean deltas nonnegative across five metrics, zero individual VMAF losses >2, output bytes at most reference and encode wall faster. Wall and peak RSS are local FFmpeg process measurements, not Railway cgroup RAM.

## Chroma convergence on the independent mixed fixture

Every batch reproduced x265 output bytes 2,319,644 and packet witness `00475054369e5fa53022ceb3e67eb0115c1d23e29522135ad0b3ce8e5e8a4fcc`; wall measurements use each batch’s own reference. Candidate frame comparisons have all 1,800 exact PTS and zero weak frames on this fixture.

| CRF | Reference → candidate s | Time saved | Bytes saved | Peak RSS candidate (MiB) | Worst Cr (dB) | Strict decision |
|---|---:|---:|---:|---:|---:|---|
| 40 | 34.472 → 31.559 | 8.45% | 16.81% | 170.0 | -0.282865 | Reject |
| 39.5 | 34.741 → 31.183 | 10.24% | 13.40% | 168.3 | -0.129731 | Reject |
| 39 | 34.741 → 31.318 | 9.85% | 11.02% | 169.8 | -0.042691 | Reject |
| 38.5 | 34.741 → 31.254 | 10.04% | 7.61% | 168.8 | -0.001608 | Reject |
| 38.25 | 34.362 → 32.191 | 6.32% | 5.79% | 170.0 | +0.208257 | PASS |
| 38 | 34.362 → 31.314 | 8.87% | 4.70% | 169.2 | +0.321043 | PASS |

## Full-source rechecks

![Candidate results across all three sources](av1-portrait-p8-qpc0-crf-source-rechecks.svg)

| Fixture | Candidate | x265 s | AV1 s | x265 bytes | AV1 bytes | x265/AV1 peak MiB | Weak | Negative windows (V/SSIM/Y/Cb/Cr) | Strict decision |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| Mixed | Q38.25 | 34.362 | 32.191 | 2,319,644 | 2,185,394 | 214.7/170.0 | 0 | 0/0/0/0/0 | PASS |
| Mixed | Q38 | 34.362 | 31.314 | 2,319,644 | 2,210,719 | 214.7/169.2 | 0 | 0/0/0/0/0 | PASS |
| Motion | Q38.25 | 34.051 | 32.325 | 2,420,009 | 2,117,921 | 214.0/169.4 | 0 | 0/0/0/0/0 | PASS |
| Motion | Q38 | 34.051 | 32.359 | 2,420,009 | 2,150,633 | 214.0/169.0 | 0 | 0/0/0/0/0 | PASS |
| Distinct | Q38.25 | 27.058 | 22.028 | 381,452 | 416,137 | 212.2/168.7 | 0 | 0/0/0/0/0 | Reject |
| Distinct | Q38 | 27.058 | 35.694 | 381,452 | 418,724 | 212.2/166.9 | 0 | 0/0/0/0/0 | Reject |

Worst 1s metric deltas (AV1 − x265; required ≥0):

| Fixture | Candidate | VMAF | SSIM | Y | Cb | Cr |
|---|---|---:|---:|---:|---:|---:|
| Mixed | Q38.25 | +1.106923 | +0.000581 | +1.419848 | +0.938262 | +0.208257 |
| Mixed | Q38 | +1.010738 | +0.000600 | +1.442810 | +1.053394 | +0.321043 |
| Motion | Q38.25 | +1.385413 | +0.000510 | +1.361512 | +1.142946 | +0.409932 |
| Motion | Q38 | +1.313504 | +0.000535 | +1.440112 | +1.147896 | +0.442295 |
| Distinct | Q38.25 | +0.210284 | +0.000266 | +5.106754 | +5.624061 | +5.478232 |
| Distinct | Q38 | +0.273570 | +0.000258 | +5.145420 | +5.682732 | +5.546995 |

## Scope and next step

- P8 Q38.25: strict pass on Mixed, Motion; rejects on Distinct. No general default implied.
- P8 Q38: strict pass on Mixed, Motion; rejects on Distinct. No general default implied.

If any candidate remains a useful report-only proposal, validate the actual preview entrypoint on independently generated sources and retain per-source quality, speed, size and overhead rejection gates. Failed source families cannot be treated as qualified. No global AV1 switch or deployment is justified by this synthetic research.

The third fixture is particularly informative: both candidates still improve all five local quality metrics and retain zero weak frames, but Q38.25 is 9.09% **larger** (despite 18.59% faster) and Q38 is 9.77% larger and 31.92% slower in this run. The size gate is as essential as the quality gate. This supports source-specific testing, not choosing a single CRF by source geometry alone. A separately measured higher-CRF proposal may be worthwhile on this content family, but it will need its own strict full and actual-preview evidence before any use.
