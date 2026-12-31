# Low-light quality-first refinement including banding

![Measured fidelity, compression and banding gates](av1-quality-first-p4-low-light-moderate-frontier.svg)

![Actual matching decoded crops](av1-quality-first-p4-low-light-moderate-frontier-actual-crops.svg)

The previous mild-denoise Q27/Q28 variants both passed all original quality/size gates, with zero weak frames and zero negative local blocks. They still failed the additional exploratory banding gate. This comparison increases hqdn3d from mild (0.6:0.6:2:2) to moderate (0.9:0.9:3:3), testing Q27 and Q26. Q27 isolates same-CRF filter effects; Q26 also spends any compression savings to increase fidelity. All source and repeated Q26 reference packet signatures, bytes and metric means match the previous experiments.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/2 original strict quality-size comparisons pass; 0/2 pass including the additional exploratory banding gate.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 208,540 | — | 93.931323 | — | — | 0.038127 | — | 34.651 | 383,244 | Reference |
| AV1-P4-Q27-T1-QPC3-h4-moderate | 209,600 | +0.508% | 95.064545 | 0 | 0/0/0/0/0 | 0.040092 | +0.025656 | 31.706 | 344,252 | Reject original |
| AV1-P4-Q26-T1-QPC3-h4-moderate | 226,068 | +8.405% | 95.103803 | 0 | 0/0/0/0/0 | 0.039687 | +0.023868 | 32.463 | 344,356 | Reject original |

## Comparison with original-gate pass Q27 mild

| Setting change | Control bytes → candidate bytes | Control weak frames → candidate | Mean VMAF Δ vs control | CAMBI FR Δ vs control |
|---|---:|---:|---:|---:|
| AV1-P4-Q27-T1-QPC3-h4-mild → AV1-P4-Q27-T1-QPC3-h4-moderate | 208,062 → 209,600 | 0 → 0 | +0.018086 | +0.000418 |
| AV1-P4-Q27-T1-QPC3-h4-mild → AV1-P4-Q26-T1-QPC3-h4-moderate | 208,062 → 226,068 | 0 → 0 | +0.057344 | +0.000013 |

[Exact measured rows and comparisons](av1-quality-first-p4-low-light-moderate-frontier.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
