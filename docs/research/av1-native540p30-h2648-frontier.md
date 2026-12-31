# Native 960×540 H.2648, integer30 — AV1 frontier

![Measured 960×540 full-clip comparisons](av1-native540p30-h2648-frontier.svg)

**Research only:** 0/15 candidate full encodes passed size, speed and all five local-quality gates. Not a universal preset choice.

## Reproduction

- Neutral native 960×540, integer30, progressive square pixels, 60s (1,800 exact normalized decoded PTS). Motion testsrc2/SAR1:1. Distinct testsrc, contrast 0.72 and brightness −0.04 at 12–47s, temporal uniform noise alls4 seed62471, SAR1:1. H.264 ultrafast CRF20/GOP120, two threads.
- FFmpeg 8.1, effective x265 CRF26 (fast, pools2, frame-threads1, rc-lookahead14, aq-mode2, no-sao1, deblock=-1,-1, strong-intra-smoothing0), output 10-bit, Lanczos cap720 + hqdn3d=1.2:1.2:4:4. Candidates run through actual bounded SVT governor LP1, LA8, H4, filter_threads1, T4/QPC0 or T1/QPC2. Each run/family uses its own contemporaneous reference.
- Full video-only encode time excludes metrics. Peak KiB is FFmpeg process RSS from wait4, not container usage. Every 30-frame window compared VMAF, float SSIM, PSNR Y/Cb/Cr to the same filtered source. Require all five worst window deltas ≥0, zero weak frames (VMAF delta <−2), faster and no larger.

## Motion / T4/QPC0
Reference: 55.825s, 10,247,116B, 252,356KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0-bounded | 44.889 | 10,278,282 | 184,728 | +19.59% | +0.30% | 76 | 0/0/0/0/60 | REJECT |
| P8-Q41-T4-QPC0-bounded | 61.957 | 8,328,664 | 184,196 | -10.98% | -18.72% | 298 | 32/60/60/45/60 | REJECT |
| P8-Q44-T4-QPC0-bounded | 50.720 | 6,712,887 | 184,572 | +9.14% | -34.49% | 655 | 59/60/60/60/60 | REJECT |
| P9-Q44-T4-QPC0-bounded | 42.261 | 7,124,709 | 177,152 | +24.30% | -30.47% | 746 | 60/60/60/60/60 | REJECT |

## Distinct / T4/QPC0
Reference: 50.777s, 497,105B, 250,272KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P8-Q38.25-T4-QPC0-bounded | 19.942 | 685,408 | 188,780 | +60.73% | +37.88% | 0 | 1/0/0/0/0 | REJECT |
| P8-Q41-T4-QPC0-bounded | 21.373 | 614,438 | 184,596 | +57.91% | +23.60% | 0 | 4/0/0/0/0 | REJECT |
| P8-Q44-T4-QPC0-bounded | 22.060 | 546,629 | 187,668 | +56.56% | +9.96% | 0 | 4/0/0/0/0 | REJECT |
| P9-Q44-T4-QPC0-bounded | 17.510 | 558,184 | 175,080 | +65.52% | +12.29% | 0 | 5/0/0/0/0 | REJECT |

## Distinct / T1/QPC2
Reference: 37.148s, 497,105B, 249,860KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32.5-T1-QPC2-bounded | 23.197 | 444,990 | 210,412 | +37.56% | -10.48% | 0 | 4/0/0/0/0 | REJECT |
| P7-Q35-T1-QPC2-bounded | 23.229 | 405,801 | 209,004 | +37.47% | -18.37% | 0 | 5/1/0/0/0 | REJECT |
| P7-Q36-T1-QPC2-bounded | 23.159 | 390,905 | 209,232 | +37.66% | -21.36% | 0 | 6/1/0/0/0 | REJECT |
| P8-Q36.5-T1-QPC2-bounded | 18.524 | 428,103 | 183,312 | +50.13% | -13.88% | 0 | 8/31/0/0/0 | REJECT |

## Distinct / T1/QPC2 fine
Reference: 38.087s, 497,105B, 250,220KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Verdict |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q30-T1-QPC2-bounded | 23.499 | 492,548 | 209,672 | +38.30% | -0.92% | 0 | 1/0/0/0/0 | REJECT |
| P7-Q31-T1-QPC2-bounded | 23.452 | 474,170 | 208,720 | +38.43% | -4.61% | 0 | 3/0/0/0/0 | REJECT |
| P7-Q31.5-T1-QPC2-bounded | 23.273 | 464,822 | 210,184 | +38.90% | -6.49% | 0 | 2/0/0/0/0 | REJECT |

## Decision

All 15 candidates rejected. The closest size-matched distinct P7/Q30/T1/QPC2 candidate was 38.30% faster, 0.92% smaller and 16.21% lower peak process RSS (250220→209672 KiB), with zero weak frames; however one 1-second VMAF window regressed by 0.196, so it is rejected. The faster P8/P9 tune-4 distinct candidates were larger and had negative VMAF windows; motion candidates failed chroma/local fidelity or speed. Retain the reference fallback. Each group is normalized to its contemporaneous encoder time because the environment performance varied across runs; do not compare time across group references. The initial interrupted T1 reference-only run was not used in comparisons; the complete rerun has its own reference.

[Exact 19 measured rows](av1-native540p30-h2648-frontier.jsonl).
