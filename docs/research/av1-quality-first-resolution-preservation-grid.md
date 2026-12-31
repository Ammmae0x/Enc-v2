# AV1 quality-first: retaining more original resolution under a 720p byte budget

![Measured resolution and quality comparison](av1-quality-first-resolution-preservation-grid.svg)

![Actual 1080p display crops](av1-quality-first-resolution-preservation-grid-actual-crops.svg)

This is a **new resolution-retention experiment**, not a comparison of codec efficiency at identical output geometry. The same regenerated 8-second 1080p30 neutral H.264 grid fixture and x265 Q26 720p output have exact matching decoded cadence and packet signatures with the earlier VMAF model experiment. Compare all outputs at a common 1920×1080 display against the actual decoded original 1080p source, rather than first downscaling the reference. AV1 omits denoise, while the reference retains the established Lanczos/standard denoise chain. Both AV1 encodes use the actual bounded governor, SVT P5/Tune1/QPC3, LP1 and lookahead8. No changes to the existing 720p preset or production filters.

| Recipe | Dimensions | Bytes Δ | Encode s | Local FFmpeg peak KiB | V0 mean VMAF | V1 mean VMAF | Result |
|---|---|---:|---:|---:|---:|---:|---|
| x265-Q26-720p | 1280×720 | +0.000% | 28.418 | 385,072 | 84.353761 | 86.378412 | Reference |
| AV1-P5-Q38-900p | 1600×900 | +17.831% | 38.417 | 456,776 | 89.924749 | 90.802701 | Reject |
| AV1-P5-Q41-1080p | 1920×1080 | +70.422% | 62.941 | 602,508 | 93.679136 | 94.500598 | Reject |

## Paired full-frame quality

| Candidate | Model | Mean Δ VMAF | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Worst 1s Δ VMAF |
|---|---|---:|---:|---|---:|
| AV1-P5-Q38-900p | vmaf_v0.6.1 | +5.570988 | 0 | 0/0/0/0/0 | +5.325370 |
| AV1-P5-Q38-900p | vmaf_v1.0.16_3d0h | +4.424289 | 0 | 0/0/0/0/0 | +4.067456 |
| AV1-P5-Q41-1080p | vmaf_v0.6.1 | +9.325376 | 0 | 0/0/0/0/0 | +8.932082 |
| AV1-P5-Q41-1080p | vmaf_v1.0.16_3d0h | +8.122186 | 0 | 0/0/0/0/0 | +7.666085 |

V1 uses the [Netflix 1080p standard model](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v1.md) with explicit output-specific encode dimensions and 10-bit CAMBI. The exact feature key was verified on all frames. Compare values within a model. Source resolution retention may require more memory; local encode process RSS does not include bot or cgroup page cache. This experiment cannot establish production memory admission, full-video generalization, or a safe higher-resolution preset. [Raw data and exact encode arguments](av1-quality-first-resolution-preservation-grid.json).

## Decision

The 900p candidate improved native-source VMAF v1 by +4.424289; the 1080p candidate by +8.122186, both without weak frames or negative blocks on either model. The 900p output is 17.831% larger than the 720p reference; the 1080p output is 70.422% larger and its FFmpeg process alone peaked at 602,508 KiB (~588 MiB). Both fail the required byte budget. The no-reference V1 CAMBI feature increased from 0.003712 at 720p x265 to 0.045781 at 900p and 0.443709 at 1080p. Retain the existing production resolution and headroom constraints, and refine 900p before considering 1080p again. No claim that increased resolution is automatically superior under equal size or memory.

On this exact x265 encode, measuring the decoded native 1080p source yields V1 86.378412 instead of 91.812428 when the original is first reduced to 720p and upscaled. This demonstrates why the resolution loss must be included when evaluating the user's visual-quality objective. It is a change of reference target, not a codec regression or a comparison of unlike model scores.
