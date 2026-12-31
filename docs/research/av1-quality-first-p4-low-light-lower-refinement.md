# Low-light quality-first refinement including banding

![Measured fidelity, compression and banding gates](av1-quality-first-p4-low-light-lower-refinement.svg)

![Actual matching decoded crops](av1-quality-first-p4-low-light-lower-refinement-actual-crops.svg)

The preceding low-light comparison rejected Q30, Q32 and Q34 on fidelity/banding. Q30 cut weak frames to three while remaining 12.32% smaller. This further refinement tests Q28 and Q29, keeping every other candidate setting fixed. The repeated source and Q26 reference packet signatures, bytes and five original metric means match the preceding CAMBI experiment exactly.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/2 strict-plus-banding comparisons pass.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 208,540 | — | 93.931323 | — | — | 0.038127 | — | 35.513 | 382,944 | Reference |
| AV1-P4-Q28-T1-QPC3-h4-off | 213,806 | +2.525% | 94.883880 | 3 | 3/0/0/0/0 | 0.044364 | +0.050237 | 33.387 | 342,492 | REJECT |
| AV1-P4-Q29-T1-QPC3-h4-off | 198,846 | -4.649% | 94.804113 | 3 | 3/0/0/0/0 | 0.042814 | +0.042431 | 33.635 | 342,352 | REJECT |

[Exact measured rows and comparisons](av1-quality-first-p4-low-light-lower-refinement.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
