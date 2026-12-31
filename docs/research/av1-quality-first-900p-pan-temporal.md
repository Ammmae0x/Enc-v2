# AV1 quality-first: 900p pan preset / temporal filter comparison

![Measured resolution and quality comparison](av1-quality-first-900p-pan-temporal.svg)

![Actual 1080p display crops](av1-quality-first-900p-pan-temporal-actual-crops.svg)

This is a **new resolution-retention experiment**, not a comparison of codec efficiency at identical output geometry. The same regenerated 8-second 1080p30 neutral pan fixture and x265 Q26 720p output match the earlier pan holdout source and reference packet signatures, byte count, exact cadence and both model metric means. The earlier P5 Q40.5 900p was 16.575% smaller but had one weak paired frame in each model. The Q39.75 P5 refinement still had a v1 loss at frame 105. Test a slower P4 Q40 candidate and separately disable temporal filtering on the original P5 Q40.5 recipe; these are distinct interventions and not assumed to cause or cure the weak frame. The crops show that previously observed frame, not necessarily a weak frame in the new candidates. Compare all outputs at a common 1920×1080 display against the actual decoded original 1080p source, rather than first downscaling the reference. AV1 omits denoise, while the reference retains the established Lanczos/standard denoise chain. Both AV1 encodes use the actual bounded governor, SVT P4 or P5/Tune1/QPC3, LP1 and lookahead8. No changes to the existing 720p preset or production filters.

| Recipe | Dimensions | Bytes Δ | Encode s | Local FFmpeg peak KiB | V0 mean VMAF | V1 mean VMAF | Result |
|---|---|---:|---:|---:|---:|---:|---|
| x265-Q26-720p | 1280×720 | +0.000% | 40.200 | 388,220 | 82.496223 | 84.065033 | Reference |
| AV1-P4-Q40-900p | 1600×900 | -14.248% | 76.514 | 471,120 | 87.227049 | 87.936616 | Reject |
| AV1-P5-Q40.5-900p-TFoff | 1600×900 | -8.445% | 55.959 | 346,516 | 86.417751 | 87.430118 | Reject |

## Paired full-frame quality

| Candidate | Model | Mean Δ VMAF | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Worst 1s Δ VMAF |
|---|---|---:|---:|---|---:|
| AV1-P4-Q40-900p | vmaf_v0.6.1 | +4.730827 | 1 | 0/0/0/0/0 | +3.649769 |
| AV1-P4-Q40-900p | vmaf_v1.0.16_3d0h | +3.871582 | 1 | 0/0/0/0/0 | +2.671169 |
| AV1-P5-Q40.5-900p-TFoff | vmaf_v0.6.1 | +3.921528 | 2 | 0/0/0/0/0 | +2.579334 |
| AV1-P5-Q40.5-900p-TFoff | vmaf_v1.0.16_3d0h | +3.365085 | 2 | 0/0/0/0/0 | +1.894196 |

## Banding and paired weak-frame diagnostics

| Candidate | Full-ref CAMBI mean Δ | Worst 1s CAMBI Δ | V0 weak indices/deltas | V1 weak indices/deltas |
|---|---:|---:|---|---|
| AV1-P4-Q40-900p | +0.000000 | +0.000000 | 105: -2.098665 | 105: -2.525647 |
| AV1-P5-Q40.5-900p-TFoff | +0.000000 | +0.000000 | 105: -3.848052; 165: -2.153043 | 105: -4.058037; 165: -2.613226 |

The exploratory full-reference CAMBI gate requires non-positive mean and worst local 1-second deltas. The no-reference CAMBI diagnostic is separately recorded in raw data. Neither proves banding safety for real content. V1 uses the [Netflix 1080p standard model](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v1.md) with explicit output-specific encode dimensions and 10-bit CAMBI. The exact feature key was verified on all frames. Compare values within a model. Source resolution retention may require more memory; local encode process RSS does not include bot or cgroup page cache. This experiment cannot establish production memory admission, full-video generalization, or a safe higher-resolution preset. [Raw data and exact encode arguments](av1-quality-first-900p-pan-temporal.json).

**Decision:** neither new candidate passes. P4 Q40 retained the 900p resolution and was 14.248% smaller with stronger average scores and no negative five-metric blocks, but both models flag frame 105 (−2.099/−2.526 VMAF). Disabling temporal filtering retained only an 8.445% byte reduction and introduced a second weak frame at 165 (in addition to 105), while lowering peak process RSS to 346,516 KiB. With the same exact source/reference replay, neither slower preset nor this temporal-filter change resolves the worst-frame problem. Preserve the existing quality gate and don't activate these recipes. This is not a claim that the differences are perceptible in private or production content.
