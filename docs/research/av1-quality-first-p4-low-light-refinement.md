# Low-light quality-first refinement including banding

![Measured fidelity, compression and banding gates](av1-quality-first-p4-low-light-refinement.svg)

![Actual matching decoded crops](av1-quality-first-p4-low-light-refinement-actual-crops.svg)

The original low-light experiment rejected P4 Q34 and Q35 despite 36.56–40.91% smaller video bytes. It had 11 and 31 weak frames respectively. This repetition tests lower Q30 and Q32 plus an exact Q34 witness, against the exact same effective-Q26 research reference and all 720 decoded timestamps. The source and repeated reference/AV1 Q34 packet signatures, bytes and five original metric means are identical to the initial experiment.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/3 strict-plus-banding comparisons pass.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 208,540 | — | 93.931323 | — | — | 0.038127 | — | 35.814 | 383,312 | Reference |
| AV1-P4-Q30-T1-QPC3-h4-off | 182,848 | -12.320% | 94.692282 | 3 | 2/0/0/0/0 | 0.040454 | +0.029609 | 34.490 | 342,268 | REJECT |
| AV1-P4-Q32-T1-QPC3-h4-off | 149,255 | -28.429% | 94.324400 | 13 | 5/3/0/0/0 | 0.038486 | +0.030563 | 32.499 | 342,692 | REJECT |
| AV1-P4-Q34-T1-QPC3-h4-off | 132,292 | -36.563% | 94.223718 | 11 | 8/9/0/0/0 | 0.038989 | +0.034936 | 30.929 | 342,436 | REJECT |

[Exact measured rows and comparisons](av1-quality-first-p4-low-light-refinement.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
