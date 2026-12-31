# AV1 360p24 fine CRF and 480p24 lossless stage — negative evidence

![Measured trade-offs](av1-360p24-fine-480p24-stage.svg)

## 360p24 fine distinct source
Native 640×360 H.264 8-bit 24 fps, 60 s. Source generation, filtered reference and gates as in [native frontier](av1-native360p24-h2648-frontier.md); a fresh contemporaneous x265 CRF26 reference on each fine matrix. Actual bounded SVT LP1/H4/LA8, T1/QPC2, P7. Exact normalized 1,440 PTS.

Reference: 15.303s, 322,618 B, 162,828 KiB.

| Candidate | Seconds | Bytes | Peak KiB | Faster | Size Δ | Negative VMAF windows | Worst VMAF 1s Δ | Weak |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| P7-Q29-T1-QPC2-bounded | 10.456 | 315,437 | 128,384 | +31.67% | -2.23% | 2 | -0.307993 | 0 |
| P7-Q29.25-T1-QPC2-bounded | 10.276 | 313,945 | 128,428 | +32.85% | -2.69% | 2 | -0.341073 | 0 |
| P7-Q29.5-T1-QPC2-bounded | 10.573 | 312,573 | 128,648 | +30.91% | -3.11% | 1 | -0.292564 | 0 |

All three reject: every candidate has a negative one-second VMAF window. No quality threshold relaxed.

## 480p24 prefiltered stage vs FFV1
Two neutral H2648 854×480p24 8-second sources, 4-second seek at t=4. Current FFV1 8-bit stage + repeated Lanczos/denoise versus H264 qp0 ultrafast 10-bit prefiltered stage with independent raw SHA256 decoded witness. Both use exact x265 CRF26 fast and SVT P7Q32.5 T1 QPC2 LP1/H4/LA8. Wall includes stage extraction/witness, both encodes and full VMAF/PSNR/SSIM evaluation.

| Family | Old stage / new stage elapsed (s) | Old / new stage bytes | Old / new total (s) | Δ total |
|---|---|---|---|---:|
| motion | 0.728 / 1.738 | 3,994,088 / 6,491,673 | 12.601 / 12.642 | +0.32% |
| distinct | 0.859 / 1.880 | 3,962,062 / 6,643,747 | 10.117 / 10.862 | +7.37% |

All 96 filtered pixel hashes/PTS per source match; AV1 bytes, packets and all metric rows match. x265 video packet signatures and metric rows match as well, but container sizes differ (+43 bytes per source); exact full output size equality not met. Peak FFmpeg encode RSS also increases (see raw rows). Retain the current FFV1 path; lower individual encode times do not pay back the extra extraction/witness.

[Four fine-sweep rows](av1-360p24-fine-480p24-stage-fine.jsonl) · [Two stage rows](av1-360p24-fine-480p24-stage-stage.jsonl).
No production or default-preset changes; not Railway RSS.
