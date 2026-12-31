# AV1 25 fps: strict fine frontier and independent holdouts

![Measured source-specific comparisons](av1-25fps-strict-fine-holdouts.svg)

**Research only; no runtime or preset change.** The earlier [controlled dual-CRF report](av1-portrait720x1280p25-dual-crf-frontier.md) held non-CRF knobs fixed. These portrait measurements use the two separately observed effective reference configurations: x265 fast CRF26 / LA14 / filter_threads2 and CRF28 / LA12 / filter_threads1. The landscape fine sweep uses CRF26 / LA14 / filter_threads2 only. GOP100 is adapted to 25 fps (four seconds). Three of sixteen portrait comparisons pass; zero of four landscape comparisons pass. Neither candidate generalizes to both independent holdouts or both references.

## portrait720x1280p25 H2648 distinct

- x265-Q26: 20.489s, 349,385 B, peak 204,000 KiB.
- x265-Q28: 20.418s, 322,778 B, peak 194,504 KiB.

| Candidate | Ref | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows (V/S/Y/Cb/Cr) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q43-T4-QPC0-bounded | x265-Q26 | 15.372 | 346,001 | 163,760 | +24.97% | -0.97% | 0 | 0/0/0/0/0 | PASS |
| P8-Q43-T4-QPC0-bounded | x265-Q28 | 15.372 | 346,001 | 163,760 | +24.71% | +7.19% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q44-T4-QPC0-bounded | x265-Q26 | 15.816 | 335,096 | 162,120 | +22.81% | -4.09% | 0 | 1/0/0/0/0 | REJECT |
| P8-Q44-T4-QPC0-bounded | x265-Q28 | 15.816 | 335,096 | 162,120 | +22.54% | +3.82% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q45-T4-QPC0-bounded | x265-Q26 | 15.620 | 328,165 | 156,464 | +23.76% | -6.07% | 0 | 4/0/0/0/0 | REJECT |
| P8-Q45-T4-QPC0-bounded | x265-Q28 | 15.620 | 328,165 | 156,464 | +23.50% | +1.67% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q46-T4-QPC0-bounded | x265-Q26 | 15.526 | 315,356 | 163,360 | +24.22% | -9.74% | 0 | 1/0/0/0/0 | REJECT |
| P8-Q46-T4-QPC0-bounded | x265-Q28 | 15.526 | 315,356 | 163,360 | +23.96% | -2.30% | 0 | 0/0/0/0/0 | PASS |

## portrait720x1280p25 H2648 independent-contrast

- x265-Q26: 20.030s, 345,086 B, peak 205,404 KiB.
- x265-Q28: 19.468s, 317,282 B, peak 196,620 KiB.

| Candidate | Ref | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows (V/S/Y/Cb/Cr) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q43-T4-QPC0-bounded | x265-Q26 | 15.727 | 348,200 | 159,236 | +21.48% | +0.90% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q43-T4-QPC0-bounded | x265-Q28 | 15.727 | 348,200 | 159,236 | +19.22% | +9.74% | 0 | 0/0/0/0/0 | REJECT |
| P8-Q46-T4-QPC0-bounded | x265-Q26 | 16.571 | 319,922 | 159,324 | +17.27% | -7.29% | 0 | 0/0/0/0/0 | PASS |
| P8-Q46-T4-QPC0-bounded | x265-Q28 | 16.571 | 319,922 | 159,324 | +14.88% | +0.83% | 0 | 0/0/0/0/0 | REJECT |

## portrait720x1280p25 H2648 independent-bars

- x265-Q26: 16.652s, 164,140 B, peak 201,052 KiB.
- x265-Q28: 16.838s, 150,686 B, peak 192,668 KiB.

| Candidate | Ref | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows (V/S/Y/Cb/Cr) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q43-T4-QPC0-bounded | x265-Q26 | 11.484 | 79,215 | 156,848 | +31.04% | -51.74% | 0 | 16/0/0/0/0 | REJECT |
| P8-Q43-T4-QPC0-bounded | x265-Q28 | 11.484 | 79,215 | 156,848 | +31.80% | -47.43% | 0 | 4/0/0/0/0 | REJECT |
| P8-Q46-T4-QPC0-bounded | x265-Q26 | 11.414 | 77,401 | 156,080 | +31.46% | -52.84% | 0 | 21/0/0/0/0 | REJECT |
| P8-Q46-T4-QPC0-bounded | x265-Q28 | 11.414 | 77,401 | 156,080 | +32.21% | -48.63% | 0 | 4/0/0/0/0 | REJECT |

## native1280x720p25 square-pixel H2648 distinct

- x265: 53.830s, 581,687 B, peak 359,400 KiB.

| Candidate | Ref | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows (V/S/Y/Cb/Cr) | Gate |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q28-T1-QPC2-bounded | x265 | 29.910 | 590,971 | 308,684 | +44.44% | +1.60% | 0 | 9/0/0/0/0 | REJECT |
| P7-Q29-T1-QPC2-bounded | x265 | 29.332 | 563,440 | 308,024 | +45.51% | -3.14% | 0 | 18/0/0/0/0 | REJECT |
| P7-Q30-T1-QPC2-bounded | x265 | 30.311 | 544,913 | 308,244 | +43.69% | -6.32% | 0 | 23/0/0/0/0 | REJECT |
| P7-Q31-T1-QPC2-bounded | x265 | 29.853 | 517,922 | 308,648 | +44.54% | -10.96% | 0 | 31/0/0/0/0 | REJECT |

## Method and reproduction

Independent source families are synthetic, H264 8-bit 60 seconds, 25 fps, square pixels, encoded with libx264 ultrafast CRF20, 2 threads, GOP100, yuv420p. Each row includes source digest, encoded packet signature, exact decoded PTS verification, local process wall time/RSS/CPU, mean quality and local comparisons. The files are metric summaries, not raw frame traces.

| Source | Generator | Filter before source encoding |
|---|---|---|
| Portrait distinct | `testsrc=s=720x1280:r=25:d=60` | `eq=contrast=0.72:brightness=-0.04:enable='between(t,12,47)',noise=alls=4:allf=t+u:all_seed=89127,setsar=1` |
| Portrait independent contrast | `testsrc=s=720x1280:r=25:d=60` | `hflip,eq=contrast=0.86:brightness=0.025:enable='between(t,8,51)',noise=alls=5:allf=t+u:all_seed=76121,setsar=1` |
| Portrait independent bars | `smptebars=s=720x1280:r=25:d=60` | `eq=contrast=0.83:brightness=-0.025:enable='between(t,17,44)',noise=alls=3:allf=t+u:all_seed=61943,setsar=1` |
| Landscape distinct | `testsrc=s=1280x720:r=25:d=60` | `eq=contrast=0.72:brightness=-0.04:enable='between(t,12,47)',noise=alls=4:allf=t+u:all_seed=81233,setsar=1` |

FFmpeg 8.1.3 pinned, two lab cores, cap720 Lanczos and `hqdn3d=1.2:1.2:4:4`, yuv420p10le, video-only MKV, decoder/encoder threads2, GOP100. Portrait exact output geometry 406×720, SAR405:406, verified via ffprobe. Landscape uses the same filter graph and exact 1,500 normalized source/output PTS; the landscape script did not independently probe output geometry, and every candidate is already rejected on metric/size grounds. x265 `pools=2:frame-threads=1:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0` and the reference-specific LA/filter settings above. AV1 actual bounded command uses LP1, H4, LA8, filter_threads1; portrait P8/T4/QPC0 and landscape P7/T1/QPC2, tested CRF values in the table. Calculate libvmaf with every frame and float SSIM and PSNR Y/Cb/Cr against the same filtered source. Strict gate requires no negative mean delta in any of sixty 25-frame windows for all five metrics, no frame VMAF delta below −2, same normalized decoded timestamps, no larger file, and wall-time improvement.

## Decision

* Portrait distinct P8/Q43 passes CRF26 (24.97% faster, 0.97% smaller), yet fails CRF28 on size. P8/Q46 passes CRF28 (23.96% faster, 2.30% smaller), yet loses one VMAF window against CRF26.
* Independent contrast P8/Q46 beats CRF26 (17.27% faster, 7.29% smaller) but misses CRF28 by 0.83% size. P8/Q43 fails both references on size.
* Independent bars P8/Q43 and Q46 are 31–32% faster and roughly 47–53% smaller, but lose four to twenty-one local VMAF windows, despite zero weak frames. The average and size alone would be misleading.
* Landscape P7/Q28–31 is substantially faster, but all four lose local VMAF windows (9–31); Q28 also exceeds reference size. No candidate qualifies.

Retain current source-scoped behavior and x265 fallback. The results are not proof of global codec admission, real production speed, cgroup memory, or footage beyond the synthetic clips. A lower-CRF bars-only frontier is a follow-up experiment, not independent validation.

[Exact 19 measured rows](av1-25fps-strict-fine-holdouts.jsonl).
