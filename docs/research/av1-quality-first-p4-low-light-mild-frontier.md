# Low-light quality-first refinement including banding

![Measured fidelity, compression and banding gates](av1-quality-first-p4-low-light-mild-frontier.svg)

![Actual matching decoded crops](av1-quality-first-p4-low-light-mild-frontier-actual-crops.svg)

The previous matched-CRF study found that Q29 mild denoise reduced bytes by 15.15% versus x265 Q26 (scale-only Q29 saved 4.65%) while improving mean full-reference CAMBI, but retained three weak frames and a negative VMAF block. This test reinvests those savings in lower Q27 and Q28 with identical mild hqdn3d (0.6:0.6:2:2) and matching governed encoder parameters. All source and repeated Q26 reference signatures, bytes and metric means match the preceding experiment exactly.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**2/2 original strict quality-size comparisons pass; 0/2 pass including the additional exploratory banding gate.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 208,540 | — | 93.931323 | — | — | 0.038127 | — | 35.418 | 382,856 | Reference |
| AV1-P4-Q27-T1-QPC3-h4-mild | 208,062 | -0.229% | 95.046459 | 0 | 0/0/0/0/0 | 0.039674 | +0.028044 | 32.162 | 344,152 | Original pass / band fail |
| AV1-P4-Q28-T1-QPC3-h4-mild | 190,319 | -8.737% | 94.927804 | 0 | 0/0/0/0/0 | 0.039049 | +0.020025 | 32.615 | 344,632 | Original pass / band fail |

## Same-filter Q29 mild control

| Setting change | Control bytes → candidate bytes | Control weak frames → candidate | Mean VMAF Δ vs control | CAMBI FR Δ vs control |
|---|---:|---:|---:|---:|
| AV1-P4-Q29-T1-QPC3-h4-mild → AV1-P4-Q27-T1-QPC3-h4-mild | 176,955 → 208,062 | 3 → 0 | +0.257805 | +0.001933 |
| AV1-P4-Q29-T1-QPC3-h4-mild → AV1-P4-Q28-T1-QPC3-h4-mild | 176,955 → 190,319 | 3 → 0 | +0.139150 | +0.001308 |

[Exact measured rows and comparisons](av1-quality-first-p4-low-light-mild-frontier.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
