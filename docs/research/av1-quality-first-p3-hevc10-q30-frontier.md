# HEVC10 low-light quality-first: P3 compression frontier

![Measured fidelity, compression and banding gates](av1-quality-first-p3-hevc10-q30-frontier.svg)

![Actual matching decoded crops](av1-quality-first-p3-hevc10-q30-frontier-actual-crops.svg)

P3 Q29 mild and Q29.5 both improved every fidelity block and banding on this HEVC10 holdout, but output was respectively 4.92% and 2.20% larger than x265 Q26. P3 Q30 is measured on the exact repeated 24-second source to find the adjacent quality/compression frontier. All three repeated source and x265 reference packet signatures, byte sizes, and metric means match. The Q29/Q29.5 rows are historical quality controls, not same-session speed comparisons.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/3 original strict quality-size comparisons pass; 0/3 pass including the additional exploratory banding gate.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 189,991 | — | 94.511975 | — | — | 2.850144 | — | 72.944 | 414,780 | Reference |
| AV1-P3-Q29-T1-QPC3-h4-mild | 199,338 | +4.920% | 95.902872 | 0 | 0/0/0/0/0 | 2.499302 | -0.008920 | 118.624 | 379,468 | Reject original |
| AV1-P3-Q29.5-T1-QPC3-h4-mild | 194,177 | +2.203% | 95.882870 | 0 | 0/0/0/0/0 | 2.526323 | -0.053962 | 122.282 | 378,604 | Reject original |
| AV1-P3-Q30-T1-QPC3-h4-mild | 187,966 | -1.066% | 95.788626 | 1 | 1/0/0/0/0 | 2.530324 | +0.001738 | 115.879 | 378,568 | Reject original |

## Reproducibility

Synthetic source: FFmpeg gradients 1920×1080, 30 fps, 24 s, radial gradient, four colors (181c30, 0b1117, 423428, 192630), seed 516901, speed 0.011; moving text, 117×93 grid, thin box, amount-2 uniform temporal noise seed 68391. Source encoded as HEVC 10-bit, x265 fast CRF18, 2 pools/1 frame thread, GOP120. All metrics compare against the decoded source scaled to 720 pixels high with Lanczos only. Reference uses the established x265 fast CRF26/LA14/AQ2/no-SAO/deblock -1:-1/strong-intra-smoothing=0 and hqdn3d 1.2:1.2:4:4. Candidates use mild hqdn3d 0.6:0.6:2:2, SVT P3/tune1/QPC3 with actual governed parameters recorded in JSON. No audio, GOP120, 2 decoder/output threads except governor restrictions.

[Exact measured rows and comparisons](av1-quality-first-p3-hevc10-q30-frontier.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.

## Decision

Q30 crosses size parity (1.066% smaller than x265) and retains a mean VMAF gain of 1.276651, but introduces one weak frame, one negative VMAF block, and a small positive worst-one-second full-reference CAMBI delta (+0.001738). Its mean full-reference CAMBI is lower by 0.319820. Q30 is therefore rejected, not a qualified preset. Q29.5 is the closest previously tested fidelity-preserving candidate, at a 2.203% size premium. Q30 took 115.879 s versus 72.944 s for this repeated reference; speed is secondary to quality and compression. The adjacent frontier is specific to this synthetic holdout and cannot establish general AV1 superiority.
