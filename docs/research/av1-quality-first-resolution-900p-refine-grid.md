# AV1 quality-first: refining 900p under a 720p byte budget

![Measured resolution and quality comparison](av1-quality-first-resolution-900p-refine-grid.svg)

![Actual 1080p display crops](av1-quality-first-resolution-900p-refine-grid-actual-crops.svg)

This is a **new resolution-retention experiment**, not a comparison of codec efficiency at identical output geometry. The same regenerated 8-second 1080p30 neutral H.264 grid fixture and x265 Q26 720p output have exact matching decoded cadence and packet signatures with the earlier VMAF model experiment. Compare all outputs at a common 1920×1080 display against the actual decoded original 1080p source, rather than first downscaling the reference. AV1 omits denoise, while the reference retains the established Lanczos/standard denoise chain. Both AV1 encodes use the actual bounded governor, SVT P4 or P5/Tune1/QPC3, LP1 and lookahead8. No changes to the existing 720p preset or production filters.

| Recipe | Dimensions | Bytes Δ | Encode s | Local FFmpeg peak KiB | V0 mean VMAF | V1 mean VMAF | Result |
|---|---|---:|---:|---:|---:|---:|---|
| x265-Q26-720p | 1280×720 | +0.000% | 28.718 | 383,756 | 84.353761 | 86.378412 | Reference |
| AV1-P5-Q40.5-900p | 1600×900 | -20.566% | 41.235 | 458,468 | 89.026075 | 90.011450 | PASS sample only |
| AV1-P4-Q40-900p | 1600×900 | -18.139% | 59.806 | 470,580 | 89.388035 | 90.298738 | PASS sample only |

## Paired full-frame quality

| Candidate | Model | Mean Δ VMAF | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Worst 1s Δ VMAF |
|---|---|---:|---:|---|---:|
| AV1-P5-Q40.5-900p | vmaf_v0.6.1 | +4.672315 | 0 | 0/0/0/0/0 | +4.381669 |
| AV1-P5-Q40.5-900p | vmaf_v1.0.16_3d0h | +3.633038 | 0 | 0/0/0/0/0 | +3.242289 |
| AV1-P4-Q40-900p | vmaf_v0.6.1 | +5.034274 | 0 | 0/0/0/0/0 | +4.763819 |
| AV1-P4-Q40-900p | vmaf_v1.0.16_3d0h | +3.920326 | 0 | 0/0/0/0/0 | +3.665557 |

V1 uses the [Netflix 1080p standard model](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v1.md) with explicit output-specific encode dimensions and 10-bit CAMBI. The exact feature key was verified on all frames. Compare values within a model. Source resolution retention may require more memory; local encode process RSS does not include bot or cgroup page cache. This experiment cannot establish production memory admission, full-video generalization, or a safe higher-resolution preset. [Raw data and exact encode arguments](av1-quality-first-resolution-900p-refine-grid.json).

## Decision

Both refined 900p AV1 encodes pass the original byte and five-metric gates at the native 1080p display on this exact repeated neutral test. P5 Q40.5 provides 1600×900 pixels (56.25% more pixels than 1280×720), 20.566% fewer video bytes and mean VMAF v1 +3.633038. P4 Q40 provides 18.139% fewer bytes and +3.920326 VMAF v1; both had zero weak frames and no negative one-second blocks in either model. P5 Q40.5 is the stronger balanced candidate for the independent holdout: slightly smaller, lower FFmpeg peak (458,468 vs 470,580 KiB) and lower no-reference CAMBI (0.049512 vs 0.065289), though both exceed the x265 CAMBI baseline of 0.003712. Speed is secondary; both are slower than x265. No full-reference banding conclusion, no source-generalization or live memory claim. A distinct pan/texture holdout and full-reference CAMBI are the next research step.
