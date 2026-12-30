# Portrait 1080p30 AV1 quality frontier

> **Research only.** No codec default, admission rule, production preset, queue, or deployment changed.

![Measured speed, size and quality gates](av1-portrait1080p30-quality-frontier.svg)

## Question and methodology

Can a lower-resolution portrait encode use AV1 at a meaningful speed/size advantage over the effective x265 CRF26 baseline while preserving the existing all-frame quality guard? A neutral 60-second motion fixture is an independent full-encode check, not a selection from the four-second preview windows. This is not representative of every real input.

- Source: FFmpeg `testsrc2=s=1080x1920:r=30:d=60`, `setsar=1`, H.264 ultrafast CRF20, `-g 120 -threads 2 -pix_fmt yuv420p`, Matroska, no audio.
- Both encoders use the effective filter `scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4`, output 406×720, 10-bit 4:2:0 with GOP120. No altered resolution or filter to buy speed.
- Two-CPU affinity, local FFmpeg 8.1.3 / SVT-AV1 4.3.0. AV1 uses actual low-memory governor output `lp=1:lookahead=8:hierarchical-levels=4`, one filter thread. x265 uses two filter threads, `fast`, CRF26, `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`.
- Exact normalized decoded presentation timestamps compared for all 1,800 frames; all candidates aligned. libvmaf computed every frame (no subsample) with float SSIM and Y/Cb/Cr PSNR. All 60 consecutive one-second windows must be nonnegative on every metric, and zero individual frames may lose more than 2 VMAF points. Speed and output bytes must also improve. No mean-score-only substitution.
- Wall time and max RSS are local external FFmpeg process measurements, **not** Railway cgroup RAM or deployment evidence. Two separately generated Matroska source files differ in container SHA (container-level differences), but the reference packet hash, size, metrics, and normalized PTS repeated exactly.

## Whole-file reference

| Batch | Encode wall | Video-only bytes | Peak RSS | VMAF | SSIM |
|---|---:|---:|---:|---:|---:|
| 1 | 34.307 s | 2,420,009 | 212.8 MiB | 94.631682 | 0.997735 |
| 2 | 34.536 s | 2,420,009 | 213.8 MiB | 94.631682 | 0.997735 |

Reference SHA-256 of encoded packet witness (both batches): `219d707ff900143cfd92e8d6a663fa50c851e74c67b92d8c0894087e0a38c7bd`.

## Full-encode candidate evidence

| Candidate | Wall (s) | Bytes | Peak MiB | Time saved | Size saved | Mean VMAF | Weak frames >2 | Negative Cb/Cr windows |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| P9-Q40-T4 | 25.976 | 2,328,179 | 148.9 | 24.28% | 3.79% | 96.257569 | 1/1,800 | 0/0 |
| P9-Q39.5-T4 | 24.976 | 2,414,333 | 148.4 | 27.20% | 0.23% | 96.263432 | 3/1,800 | 0/0 |
| P9-Q41-T4 | 25.433 | 2,164,354 | 148.7 | 25.87% | 10.56% | 96.117834 | 3/1,800 | 0/1 |
| P9-Q40-T4-QPC1 | 26.599 | 2,059,135 | 149.3 | 22.98% | 14.91% | 96.026224 | 2/1,800 | 0/3 |
| P9-Q40-T4-QPC2 | 25.568 | 1,838,147 | 149.2 | 25.97% | 24.04% | 95.787327 | 1/1,800 | 1/33 |
| P9-Q40-T4-QPC3 | 24.921 | 1,705,128 | 148.9 | 27.84% | 29.54% | 95.688428 | 6/1,800 | 6/53 |
| P8-Q40-T4-QPC2 | 30.562 | 1,545,003 | 169.3 | 11.51% | 36.16% | 96.006906 | 0/1,800 | 1/15 |

Worst one-second candidate-minus-reference mean (strict gate ≥0 for each column):

| Candidate | VMAF | Float SSIM | PSNR Y | PSNR Cb | PSNR Cr | Decision |
|---|---:|---:|---:|---:|---:|---|
| P9-Q40-T4 | +0.851315 | +0.000368 | +0.832893 | +0.482441 | +0.222928 | **Reject** |
| P9-Q39.5-T4 | +0.963167 | +0.000351 | +0.921329 | +0.322175 | +0.195069 | **Reject** |
| P9-Q41-T4 | +0.751372 | +0.000304 | +0.675719 | +0.072641 | -0.133719 | **Reject** |
| P9-Q40-T4-QPC1 | +0.564697 | +0.000276 | +0.602489 | +0.013973 | -0.204446 | **Reject** |
| P9-Q40-T4-QPC2 | +0.345271 | +0.000186 | +0.391451 | -0.286186 | -0.479761 | **Reject** |
| P9-Q40-T4-QPC3 | +0.224792 | +0.000121 | +0.182261 | -0.339031 | -0.815790 | **Reject** |
| P8-Q40-T4-QPC2 | +0.693296 | +0.000224 | +0.518988 | -0.052929 | -0.460028 | **Reject** |

## What the measurements prove

- P9 Q40/T4 almost qualifies: 24.3% faster, 3.8% smaller, all 60 windows pass all five metrics, but one frame loses more than 2 VMAF. Do not average away that failure.
- More aggressive temporal QP compression saves up to 29.5% bytes on P9 but worsens chroma stability. P8 Q40/T4/QPC2 saves 36.2% bytes and has no weak VMAF frame, yet Cb/Cr windows fail 1/15 times. The all-metric rule correctly rejects it.
- Every candidate lowers the encoder process peak RSS in this fixture. No global inference about total memory, other source families or production stability follows.
- Next experiment: reduce P8 QPC strength and tune only on the same full-frame gate; any passing profile must be repeated on independent mixed-contrast/noise sources before consideration.

All candidates are **rejected**, preserving the x265 reference fallback. The report is intentionally not a default-preset change.

## Repeated exact weak-frame witness

![Exact per-frame VMAF difference and decoded neutral frame comparison](av1-portrait1080p30-weak-frame-witness.svg)

A new complete run reproduced the **same reference and Q40 candidate video packets**, sizes, all pooled metrics, and all 1,800 exact frame timestamps. Reference wall 34.683 s / peak 213.6 MiB; candidate wall 26.302 s / peak 149.2 MiB. The repeated result remains **reject**: decoded frame index 1439 (zero-based), at exactly 47.967 s, was the one below the −2 threshold. Reference VMAF 95.047814; AV1 92.710345, delta **−2.337469**. On that same frame, SSIM delta −0.001375; PSNR Y −2.562449 dB, Cb −1.283169 dB and Cr −2.008400 dB. The graph shows every measured VMAF delta rather than a smoothed average. The three display thumbnails are derived from the actual decoded neutral source and outputs at that aligned index, then resized and JPEG-encoded for display; they are not the full-resolution inputs to the metric. Small differences may not be visible at thumbnail scale.
