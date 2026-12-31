# HEVC10 low-light quality-first: slower P3 test

![Measured fidelity, compression and banding gates](av1-quality-first-p3-hevc10-low-light.svg)

![Actual matching decoded crops](av1-quality-first-p3-hevc10-low-light-actual-crops.svg)

The earlier P4 Q28 and Q27 recipes failed the HEVC10 holdout quality/size test despite better mean fidelity. Here the slower P3 Q29 mild-denoise recipe is tested on the exact same 24-second source. Repeated source packet signature, x265 reference packet signature, reference bytes and all mean metrics are equal to the earlier experiment. The older P4 rows are historical quality controls, not same-session timing comparisons.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/3 original strict quality-size comparisons pass; 0/3 pass including the additional exploratory banding gate.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 189,991 | — | 94.511975 | — | — | 2.850144 | — | 72.843 | 417,008 | Reference |
| AV1-P4-Q28-T1-QPC3-h4-mild | 204,821 | +7.806% | 95.555434 | 2 | 1/0/0/0/0 | 2.580852 | +0.095166 | 61.144 | 377,340 | Reject original |
| AV1-P4-Q27-T1-QPC3-h4-mild | 222,460 | +17.090% | 95.685203 | 1 | 1/0/0/0/0 | 2.508892 | +0.072867 | 59.788 | 377,120 | Reject original |
| AV1-P3-Q29-T1-QPC3-h4-mild | 199,338 | +4.920% | 95.902872 | 0 | 0/0/0/0/0 | 2.499302 | -0.008920 | 118.624 | 379,468 | Reject original |

## Decision

P3 Q29 is the first tested recipe on this exact HEVC10 holdout with no weak frames, no negative one-second blocks across five metrics, and improvement in both mean and worst-second full-reference CAMBI. Its mean VMAF gain is +1.390897 and output remains 4.920% larger than the x265 reference, so it still fails the strict size condition. An adjacent P3 Q29.5/Q30 point is a reasonable next test for quality and compression, but this result does not qualify a runtime preset. Encoding took 118.624s versus 72.843s for repeated x265, acceptable as a reported research trade-off, not a speed victory.

## Reproducibility

Synthetic source: FFmpeg gradients 1920×1080, 30 fps, 24 s, radial gradient, four colors (181c30, 0b1117, 423428, 192630), seed 516901, speed 0.011; moving text, 117×93 grid, thin box, amount-2 uniform temporal noise seed 68391. Source encoded as HEVC 10-bit, x265 fast CRF18, 2 pools/1 frame thread, GOP120. All metrics compare against the decoded source scaled to 720 pixels high with Lanczos only. Reference uses the established x265 fast CRF26/LA14/AQ2/no-SAO/deblock -1:-1/strong-intra-smoothing=0 and hqdn3d 1.2:1.2:4:4. Candidates use mild hqdn3d 0.6:0.6:2:2, SVT P4 or P3/tune1/QPC3 with actual governed parameters recorded in JSON. No audio, GOP120, 2 decoder/output threads except governor restrictions.

[Exact measured rows and comparisons](av1-quality-first-p3-hevc10-low-light.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
