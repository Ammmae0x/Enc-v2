# Small portrait AV1: full-video qualification frontier

Report-only neutral synthetic 60-second comparisons. No production preset, deployment, or allowance change. Native **406×720 square pixels** is a different source family from staged portrait output with SAR 405:406; **540×960** is a separate 9:16 source before scaling. Each comparison uses the local reference in its own run. These are not Railway whole-container measurements.

**1/17 candidates met every strict criterion.** All comparisons use exact decoded 1,800-frame normalized PTS, with every frame assessed and each 30-frame (one-second) window examined. A positive average does not override a negative window or a weak frame.

![Measured size, speed and failure domains](av1-small-portrait-frontier.svg)

## Reproduction conditions

- FFmpeg n8.1.3-1018-g945159fc5b-20261130; two CPU cores (taskset 0-1), all encodes sequential; video-only MKV outputs, identical filter chain and GOP 120 within each group. The x265 reference is the effective observed CRF26 profile, not nominal CRF28.
- Generate 60 s H.264 8-bit 30 fps sources using `testsrc2` (motion) or `testsrc` (distinct contrast/noise). Encode input with libx264 ultrafast CRF20, threads 2, GOP120, yuv420p; square SAR. Native contrast/noise: `eq=contrast=0.72:brightness=-0.04:enable='between(t,12,47)',noise=alls=4:allf=t+u:all_seed=69173,setsar=1`. 540×960 uses the same distinct filters with seed 70119. Source SHA-256, parameters, packet signature, and metrics are in the adjacent JSONL.
- Reference output: `-c:v libx265 -preset fast -crf 26 -x265-params pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`, decoder/filter/encoder threads 2. Both encoders use Lanczos cap720 + `hqdn3d=1.2:1.2:4:4`, yuv420p10le. Candidate actual governor sets filter_threads=1, SVT lp=1, lookahead=8, H4 and the listed preset/CRF/tune/QPC.
- Quality against the filtered source: libvmaf including VMAF, float_ssim, PSNR Y/Cb/Cr, n_subsample=1. Candidate minus reference for every 30-frame window; weak = candidate VMAF >2 lower per frame. Strict requirement: size no larger, encode faster, all five minimum 1s window deltas ≥0, no weak frames; exact timestamps. Time excludes metric evaluation; peak KiB is FFmpeg process peak RSS (wait4 ru_maxrss), not Railway cgroup.

## Exact measurements

### native406x720 square-pixel H2648 motion (CRF frontier)
Reference: 34.722 s; 6,148,764 B; 199,492 KiB; VMAF 95.311492.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak frames | Negative windows (V/S/Y/Cb/Cr) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0 | 36.856 | 6,767,145 | 151,484 | -6.15% | +10.06% | 1 | 0/0/0/0/0 | Size, Speed, Weak frames |
| P8-Q42-T4-QPC0 | 34.584 | 4,961,375 | 152,564 | +0.40% | -19.31% | 83 | 0/11/0/0/60 | Weak frames, SSIM, Cr |
| P8-Q44-T4-QPC0 | 34.140 | 4,203,062 | 152,020 | +1.68% | -31.64% | 126 | 2/60/60/30/60 | Weak frames, VMAF, SSIM, Y, Cb, Cr |

### native406x720 square-pixel H2648 distinct (CRF frontier)
Reference: 21.170 s; 389,115 B; 195,132 KiB; VMAF 96.544496.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak frames | Negative windows (V/S/Y/Cb/Cr) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0 | 17.012 | 455,037 | 154,828 | +19.64% | +16.94% | 0 | 1/0/0/0/0 | Size, VMAF |
| P8-Q42-T4-QPC0 | 16.120 | 395,410 | 150,356 | +23.85% | +1.62% | 0 | 1/0/0/0/0 | Size, VMAF |
| P8-Q44-T4-QPC0 | 16.389 | 371,528 | 156,276 | +22.58% | -4.52% | 0 | 1/0/0/0/0 | VMAF |

### native406x720 square-pixel H2648 distinct (tune frontier)
Reference: 21.291 s; 389,115 B; 193,960 KiB; VMAF 96.544496.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak frames | Negative windows (V/S/Y/Cb/Cr) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q43-T5-QPC0 | 14.389 | 261,810 | 148,436 | +32.42% | -32.72% | 0 | 0/55/60/0/0 | SSIM, Y |
| P8-Q44-T5-QPC0 | 14.510 | 256,621 | 150,600 | +31.85% | -34.05% | 0 | 0/53/60/0/0 | SSIM, Y |
| P7-Q44-T4-QPC0 | 18.887 | 357,887 | 153,228 | +11.29% | -8.03% | 0 | 1/0/0/0/0 | VMAF |
| P9-Q44-T4-QPC0 | 12.460 | 419,507 | 130,924 | +41.48% | +7.81% | 0 | 1/0/0/0/0 | Size, VMAF |
| P8-Q43-T4-QPC2 | 15.386 | 341,328 | 156,036 | +27.73% | -12.28% | 0 | 1/0/0/0/0 | VMAF |

### portrait540x960 H2648 motion (CRF frontier)
Reference: 32.667 s; 4,028,457 B; 200,896 KiB; VMAF 94.968410.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak frames | Negative windows (V/S/Y/Cb/Cr) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0 | 37.146 | 5,047,099 | 160,380 | -13.71% | +25.29% | 31 | 0/0/0/0/0 | Size, Speed, Weak frames |
| P8-Q42-T4-QPC0 | 34.572 | 3,626,280 | 159,836 | -5.83% | -9.98% | 79 | 0/0/0/0/59 | Speed, Weak frames, Cr |
| P8-Q44-T4-QPC0 | 33.915 | 2,962,290 | 154,540 | -3.82% | -26.47% | 117 | 4/0/28/2/60 | Speed, Weak frames, VMAF, Y, Cb, Cr |

### portrait540x960 H2648 distinct (CRF frontier)
Reference: 23.368 s; 385,073 B; 199,088 KiB; VMAF 96.544917.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak frames | Negative windows (V/S/Y/Cb/Cr) | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0 | 17.418 | 448,069 | 153,116 | +25.46% | +16.36% | 0 | 0/0/0/0/0 | Size |
| P8-Q42-T4-QPC0 | 17.619 | 394,940 | 159,612 | +24.60% | +2.56% | 0 | 0/0/0/0/0 | Size |
| P8-Q44-T4-QPC0 | 17.352 | 376,558 | 158,196 | +25.74% | -2.21% | 0 | 0/0/0/0/0 | PASS |

## Interpretation

A speed or compression win alone is insufficient. The native distinct tune-5 candidates have attractive average VMAF and file size but negative SSIM and luma PSNR windows. Native square-pixel sources cannot borrow a staged 405:406 SAR qualification. The 540×960 distinct fixture passed P8/Q44/T4/QPC0: 23.368→17.352 s (25.74% faster), 385,073→376,558 B (2.21% smaller), 199,088→158,196 KiB (20.54% lower process peak); all 60 five-metric windows passed, zero weak frames, exact timestamps. All three 540×960 motion candidates failed. Keep fallback for every rejected candidate. The one successful row is a research candidate only and needs independently generated long-video preview verification before code admission.

Raw measured rows: [av1-small-portrait-frontier.jsonl](av1-small-portrait-frontier.jsonl).
