# AV1 quality-first: refinements of the independent 900p pan holdout

![Measured resolution and quality comparison](av1-quality-first-900p-pan-refine.svg)

![Actual 1080p display crops](av1-quality-first-900p-pan-refine-actual-crops.svg)

This is a **new resolution-retention experiment**, not a comparison of codec efficiency at identical output geometry. The same regenerated 8-second 1080p30 neutral pan fixture and x265 Q26 720p output match the earlier pan holdout source and reference packet signatures, byte count, exact cadence and both model metric means. The earlier P5 Q40.5 900p was 16.575% smaller but had one weak paired frame in each model. This run reduces only CRF to Q39.75 or Q39.5. Compare all outputs at a common 1920×1080 display against the actual decoded original 1080p source, rather than first downscaling the reference. AV1 omits denoise, while the reference retains the established Lanczos/standard denoise chain. Both AV1 encodes use the actual bounded governor, SVT P5/Tune1/QPC3, LP1 and lookahead8. No changes to the existing 720p preset or production filters.

| Recipe | Dimensions | Bytes Δ | Encode s | Local FFmpeg peak KiB | V0 mean VMAF | V1 mean VMAF | Result |
|---|---|---:|---:|---:|---:|---:|---|
| x265-Q26-720p | 1280×720 | +0.000% | 39.416 | 388,060 | 82.496223 | 84.065033 | Reference |
| AV1-P5-Q39.75-900p | 1600×900 | -4.752% | 48.776 | 458,016 | 87.024030 | 87.647530 | Reject |
| AV1-P5-Q39.5-900p | 1600×900 | -1.022% | 47.801 | 458,188 | 87.075482 | 87.809049 | Reject |

## Paired full-frame quality

| Candidate | Model | Mean Δ VMAF | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Worst 1s Δ VMAF |
|---|---|---:|---:|---|---:|
| AV1-P5-Q39.75-900p | vmaf_v0.6.1 | +4.527807 | 0 | 0/0/0/0/0 | +3.345394 |
| AV1-P5-Q39.75-900p | vmaf_v1.0.16_3d0h | +3.582497 | 1 | 0/0/0/0/0 | +2.254269 |
| AV1-P5-Q39.5-900p | vmaf_v0.6.1 | +4.579259 | 0 | 0/0/0/0/0 | +3.514287 |
| AV1-P5-Q39.5-900p | vmaf_v1.0.16_3d0h | +3.744016 | 1 | 0/0/0/0/0 | +2.376536 |

## Banding and paired weak-frame diagnostics

| Candidate | Full-ref CAMBI mean Δ | Worst 1s CAMBI Δ | V0 weak indices/deltas | V1 weak indices/deltas |
|---|---:|---:|---|---|
| AV1-P5-Q39.75-900p | +0.000000 | +0.000000 | None | 105: -3.713446 |
| AV1-P5-Q39.5-900p | +0.000000 | +0.000000 | None | 105: -2.822030 |

The exploratory full-reference CAMBI gate requires non-positive mean and worst local 1-second deltas. The no-reference CAMBI diagnostic is separately recorded in raw data. Neither proves banding safety for real content. V1 uses the [Netflix 1080p standard model](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v1.md) with explicit output-specific encode dimensions and 10-bit CAMBI. The exact feature key was verified on all frames. Compare values within a model. Source resolution retention may require more memory; local encode process RSS does not include bot or cgroup page cache. This experiment cannot establish production memory admission, full-video generalization, or a safe higher-resolution preset. [Raw data and exact encode arguments](av1-quality-first-900p-pan-refine.json).

## Decision

Q39.75 and Q39.5 both remove the old-model weak-frame loss while retaining all positive one-second windows and full-reference CAMBI parity. However, both still lose perceptual fidelity at the **same v1 decoded frame 105 (3.500 seconds)**: −3.713446 and −2.822030 VMAF respectively. Even the Q39.5 recipe is only 1.022% smaller than the existing x265 byte budget. Further lowering CRF can consume the remaining compression margin; test a different coding preset or temporal-filter policy and capture actual frame 105 before any recipe is proposed more broadly. Both candidates remain rejected, no production change.
