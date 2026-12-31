# Native 1280×720 H.2648 integer25 — AV1 full-clip frontier

![Measured speed, size, and local fidelity](av1-native720p25-h2648-frontier.svg)

**Research only: 0/8 candidates passed every gate.** No new runtime admission.

## Motion

Reference: 81.484s, 17,087,128B, 361,464KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32.5-T1-QPC2 | 61.236 | 19,198,329 | 310,944 | +24.85% | +12.36% | 0 | 0/8/0/0/0 | REJECT |
| P7-Q35-T1-QPC2 | 59.643 | 16,120,666 | 310,708 | +26.80% | -5.66% | 14 | 0/60/0/17/11 | REJECT |
| P7-Q38-T1-QPC2 | 63.393 | 12,232,370 | 310,472 | +22.20% | -28.41% | 197 | 59/60/60/60/60 | REJECT |
| P8-Q36-T1-QPC2 | 42.043 | 15,813,351 | 268,720 | +48.40% | -7.45% | 40 | 6/60/1/60/60 | REJECT |

## Distinct

Reference: 54.105s, 581,687B, 357,848KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32.5-T1-QPC2 | 31.111 | 484,324 | 308,756 | +42.50% | -16.74% | 0 | 25/0/0/0/0 | REJECT |
| P7-Q35-T1-QPC2 | 31.220 | 434,288 | 308,488 | +42.30% | -25.34% | 0 | 53/13/0/0/0 | REJECT |
| P7-Q38-T1-QPC2 | 31.287 | 392,931 | 307,820 | +42.17% | -32.45% | 0 | 60/54/1/0/1 | REJECT |
| P8-Q36-T1-QPC2 | 24.904 | 479,904 | 263,804 | +53.97% | -17.50% | 0 | 42/45/0/0/0 | REJECT |

## Raw label correction

The raw JSONL family label contains a typo (native640x720p25). The actual generation command used s=1280x720:r=25:d=60; all results refer to native 1280×720p25. Original raw rows are preserved unchanged.

## Reproduction

FFmpeg 8.1, native 1280×720p25 SAR1:1 progressive H2648, 60s. Motion testsrc2 and distinct testsrc with contrast 0.72/brightness −0.04 at 12–47s, temporal uniform noise alls4 seed81233; encode source H264 ultrafast CRF20 GOP100 threads2. Apply Lanczos cap720 + hqdn3d=1.2:1.2:4:4, output 10-bit. x265 CRF26 fast, pools2, frame-threads1, rc-lookahead14, aq-mode2, no-sao1, deblock=-1,-1, strong-intra-smoothing0. Candidate SVT actual bounded LP1/H4/LA8, T1/QPC2, filter_threads1. Each family has its own reference. Exact decoded timestamp witness 1,500 frames. All 60 one-second windows of VMAF, float SSIM, PSNR Y/Cb/Cr compared with filtered reference. Peak process RSS measured with wait4; not total container use.

[Exact ten measured rows](av1-native720p25-h2648-frontier.jsonl).

## Decision

Distinct P7/Q32.5/T1/QPC2 is 42.50% faster, 16.74% smaller and 13.72% lower peak process RSS (357848 → 308756 KiB); zero weak frames, but 25 local VMAF windows regress (worst −0.229), so it is rejected. Distinct P8/Q36 is 53.97% faster and 17.50% smaller, but 42 VMAF and 45 SSIM windows regress. Motion candidates also fail local fidelity or size. A finer lower-CRF distinct sweep is a queued report-only experiment; no quality gate, default, or live source selection is changed.
