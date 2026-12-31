# Native 854×480 H.264 8-bit, 24 fps — tune 1 AV1 frontier

![Measured native 480p24 AV1 frontier](av1-native480p24-h2648-frontier.svg)

**Report-only:** one of eight candidate encodes passed the strict five-metric, size and speed gate. This is separate from the earlier native HEVC10 480p24 measurements and does not authorize a codec switch.

## Reproduction

- Neutral 60 s material (1,440 frames), native 854×480, integer 24 fps, progressive square pixels. Motion: testsrc2 + setsar=1. Distinct: testsrc + eq contrast 0.72 / brightness −0.04 enabled 12–47s, temporal uniform noise alls=4 seed 89173 + setsar=1. H.264 source ultrafast CRF20, GOP96, threads2; FFmpeg 8.1 and effective x265 CRF26 settings, GOP96, 10-bit, Lanczos <=720p + hqdn3d=1.2:1.2:4:4.
- SVT candidates use actual governor with filter_threads=1, LP1, LA8, H4, tune1, QPC2. Two pinned logical cores; all source/output normalized decoded PTS exactly matched.
- Every 24-frame window checked independently against x265 using VMAF, float SSIM and PSNR Y/Cb/Cr on identical filtered source. Weak frame = VMAF delta below −2. Require zero negative windows and weak frames, byte size no larger, faster encode. Process RSS from wait4; not container RAM. Times exclude metric work.

## Motion
Reference: 37.512s / 7,290,160B / 224,652KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32.5-T1-QPC2-bounded | 39.289 | 8,808,404 | 181,436 | -4.74% | +20.83% | 0 | 0/0/0/0/0 | REJECT |
| P7-Q35-T1-QPC2-bounded | 39.266 | 7,118,624 | 181,648 | -4.68% | -2.35% | 0 | 0/0/0/0/0 | REJECT |
| P7-Q36-T1-QPC2-bounded | 38.105 | 6,385,428 | 180,692 | -1.58% | -12.41% | 0 | 0/0/0/3/12 | REJECT |
| P8-Q36.5-T1-QPC2-bounded | 30.250 | 6,436,935 | 174,540 | +19.36% | -11.70% | 7 | 0/60/0/22/37 | REJECT |

## Distinct
Reference: 24.746s / 421,890B / 223,472KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Weak | Negative windows V/S/Y/Cb/Cr | Gate |
|---|---:|---:|---:|---:|---:|---:|---|---|
| P7-Q32.5-T1-QPC2-bounded | 17.409 | 386,139 | 180,440 | +29.65% | -8.47% | 0 | 0/0/0/0/0 | PASS |
| P7-Q35-T1-QPC2-bounded | 17.290 | 352,372 | 179,916 | +30.13% | -16.48% | 0 | 1/0/0/0/0 | REJECT |
| P7-Q36-T1-QPC2-bounded | 17.129 | 338,552 | 179,404 | +30.78% | -19.75% | 0 | 2/0/0/0/0 | REJECT |
| P8-Q36.5-T1-QPC2-bounded | 13.648 | 347,571 | 173,768 | +44.85% | -17.62% | 0 | 1/6/0/0/0 | REJECT |

## Decision

P7/Q32.5/T1/QPC2 on distinct material: 24.746→17.409s, 421,890→386,139B, 223,472→180,440KiB local peak, all five window deltas nonnegative. The same recipe is 4.74% slower and 20.83% larger on motion despite quality passing. P7/Q35 on motion passes quality and size but is 4.68% slower. P8/Q36.5 is faster and smaller on both fixtures but loses local fidelity. Preserve every rejection and test the independently generated long path before considering any source-scoped proposal.

[Exact measured rows](av1-native480p24-h2648-frontier.jsonl).
