# Native 640×360 H.2648 integer24 — AV1 full-clip frontier

![Measured speed, size, and local fidelity](av1-native360p24-h2648-frontier.svg)

**Research only: 0/8 candidates passed every gate.** No new runtime admission.

## Motion

Reference: 24.030s, 4,347,566B, 166,744KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q30-T1-QPC2 | 25.014 | 5,748,890 | 130,288 | -4.09% | +32.23% | 0 | 0/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC2 | 24.576 | 4,902,026 | 129,856 | -2.27% | +12.75% | 0 | 0/0/0/0/0 | REJECT |
| P7-Q35-T1-QPC2 | 23.731 | 4,184,683 | 129,600 | +1.24% | -3.75% | 4 | 1/0/0/6/13 | REJECT |
| P8-Q34-T1-QPC2 | 20.751 | 4,652,901 | 124,632 | +13.65% | +7.02% | 3 | 0/0/0/0/1 | REJECT |

## Distinct

Reference: 15.897s, 322,618B, 162,648KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q30-T1-QPC2 | 10.394 | 307,040 | 128,992 | +34.62% | -4.83% | 0 | 2/0/0/0/0 | REJECT |
| P7-Q32.5-T1-QPC2 | 10.531 | 276,028 | 128,260 | +33.75% | -14.44% | 0 | 2/0/0/0/0 | REJECT |
| P7-Q35-T1-QPC2 | 10.365 | 258,310 | 128,404 | +34.80% | -19.93% | 0 | 12/0/0/0/0 | REJECT |
| P8-Q34-T1-QPC2 | 8.082 | 296,471 | 114,740 | +49.16% | -8.10% | 0 | 6/0/0/0/0 | REJECT |

## Reproduction

FFmpeg 8.1, native 640×360p24 SAR1:1 progressive H2648, 60s. Motion testsrc2 and distinct testsrc with contrast 0.72/brightness −0.04 at 12–47s, temporal uniform noise alls4 seed45731; encode source H264 ultrafast CRF20 GOP96 threads2. Apply Lanczos cap720 + hqdn3d=1.2:1.2:4:4, output 10-bit. x265 CRF26 fast, pools2, frame-threads1, rc-lookahead14, aq-mode2, no-sao1, deblock=-1,-1, strong-intra-smoothing0. Candidate SVT actual bounded LP1/H4/LA8, T1/QPC2, filter_threads1. Each family has its own reference. Exact decoded timestamp witness 1,440 frames. All 60 one-second windows of VMAF, float SSIM, PSNR Y/Cb/Cr compared with filtered reference. Peak process RSS measured with wait4; not total container use.

[Exact ten measured rows](av1-native360p24-h2648-frontier.jsonl).

## Decision

The distinct P7/Q30 candidate is 34.62% faster and 4.83% smaller than its x265 reference, with 20.69% lower peak process RSS (162648 → 128992 KiB), and zero weak frames, but two of sixty VMAF windows regress (worst −0.233), so it is not admitted. P8/Q34 is 49.16% faster and 8.10% smaller but six windows regress. Motion T1 lower-CRF candidates preserve local fidelity but are larger and slower; P7/Q35 loses four weak frames and chroma quality. Keep reference fallback. A finer lower-CRF distinct-only sweep can test whether the remaining size margin is sufficient without relaxing any quality gate.
