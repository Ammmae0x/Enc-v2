# Low-light quality-first refinement including banding

![Measured fidelity, compression and banding gates](av1-quality-first-p4-low-light-filter-refinement.svg)

![Actual matching decoded crops](av1-quality-first-p4-low-light-filter-refinement-actual-crops.svg)

The preceding low-light CRF frontier showed that Q28/Q29/Q30 retain three weak frames each, despite raising mean VMAF. This test changes only the temporal filter strength to 1 at Q30, and independently changes only the pre-encode filter from scale-only to mild hqdn3d (0.6:0.6:2:2) at Q29; this isolates each change from its measured identical-CRF control. The repeated source and Q26 reference packet signatures, bytes and five original metric means match the preceding CAMBI experiment exactly.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/2 strict-plus-banding comparisons pass.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 208,540 | — | 93.931323 | — | — | 0.038127 | — | 34.867 | 383,352 | Reference |
| AV1-P4-Q30-T1-QPC3-tf1-off | 181,599 | -12.919% | 94.681508 | 5 | 3/0/0/0/0 | 0.040362 | +0.025320 | 33.405 | 342,844 | REJECT |
| AV1-P4-Q29-T1-QPC3-h4-mild | 176,955 | -15.146% | 94.788654 | 3 | 1/0/0/0/0 | 0.037741 | +0.019442 | 32.787 | 344,556 | REJECT |

## Matched-CRF causal comparisons

| Setting change | Control bytes → candidate bytes | Control weak frames → candidate | Mean VMAF Δ vs control | CAMBI FR Δ vs control |
|---|---:|---:|---:|---:|
| AV1-P4-Q30-T1-QPC3-h4-off → AV1-P4-Q30-T1-QPC3-tf1-off | 182,848 → 181,599 | 3 → 5 | -0.010774 | -0.000092 |
| AV1-P4-Q29-T1-QPC3-h4-off → AV1-P4-Q29-T1-QPC3-h4-mild | 198,846 → 176,955 | 3 → 3 | -0.015459 | -0.005073 |

[Exact measured rows and comparisons](av1-quality-first-p4-low-light-filter-refinement.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
