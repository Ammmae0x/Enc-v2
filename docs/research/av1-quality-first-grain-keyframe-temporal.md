# AV1 grain synthesis: keyframe and temporal-filter evidence

![Measured aligned comparison](av1-quality-first-grain-keyframe-temporal.svg)

![Actual frame 96 crops](av1-quality-first-grain-keyframe-temporal-actual-crops.svg)

A follow-up to prior artificial grain refinements: their only weak frame indices were 0 and 96. Test the same deterministic 854×480p24 8-second neutral noisy clip, exact original/x265 reference and grain8 P5 Q34 baseline packet signatures, bytes, and metric means, and decoded PTS. Read actual decoded AV1 keyframe flags before assigning a relationship. The x265 encode is Q26 fast with existing Lanczos/hqdn3d reference, AV1 scale-only native 480p. All candidates keep P5 Q34, grain8/denoise1, bounded LP1/LA8 H4/QPC3. Compare temporal filtering disabled, lower temporal strength with Tune1, and a distinct Tune0/strength0 recipe; the last variant changes both tuning and filter setting, not an isolated parameter comparison. See [SVT documented temporal filtering parameters](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Parameters.md). Full-reference CAMBI is measured on grain-enabled decoded frames, not grain-disabled diagnostic hashes.

| Recipe | Bytes Δ | Mean VMAF Δ | Actual keyframes | Weak indices/deltas | Negative 1s V/S/Y/Cb/Cr | CAMBI FR Δ | Result |
|---|---:|---:|---|---|---|---:|---|
| P5-Q34-grain8-baseline | -11.213% | +1.081376 | [0, 96] | 0: -3.714251, 96: -3.246618 | 0/0/0/0/0 | -0.146707 | Reject |
| P5-Q34-grain8-TFoff | +3.847% | +1.266119 | [0, 96] | None | 0/1/0/0/0 | -0.146707 | Reject |
| P5-Q34-grain8-TFstrength0 | -0.062% | +1.341902 | [0, 96] | None | 0/0/0/0/0 | -0.146707 | Sample pass |
| P5-Q34-grain8-tune0-TFstrength0 | +8.529% | +1.502357 | [0, 96] | None | 0/6/0/0/0 | -0.146707 | Reject |

Strict measurements use same-or-smaller bytes, no negative five-metric one-second blocks, no >2-point paired VMAF loss, no increase in full-reference banding mean or worst local block. Artificial temporal noise is not real film grain; no changes to the production presets or admission, no Railway memory guarantee. [Exact raw evidence](av1-quality-first-grain-keyframe-temporal.json).

**Decision:** the actual x265 and AV1 decoded keyframes are frames 0 and 96, and the exact original grain baseline's only weak frames are those two. P5 Q34 Tune1 with temporal filtering disabled removes both weak frames, but raises bytes by 3.847% and has one negative SSIM block. P5 Q34 Tune1 with `tf-strength=0` keeps the same actual keyframe indices, removes both weak frames, improves mean VMAF by 1.342, has no negative one-second blocks across all five metrics, zero FR CAMBI (mean −0.146707 and worst local delta −0.049682), and is 0.06155% smaller than reference. This is a one-fixture strict V0 sample pass with essentially no size margin, not an admission or generalized quality claim. The separate Tune0/strength0 recipe is 8.529% larger and has six negative SSIM blocks. Re-test the exact passing recipe with VMAF v1 and a separate neutral source before considering any further application. The data suggest a relationship between this source's weak keyframes and the temporal filter, not proof of a universally optimal setting.
