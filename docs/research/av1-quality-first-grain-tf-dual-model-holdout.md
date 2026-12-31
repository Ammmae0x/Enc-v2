# AV1 grain temporal strength: dual-model replay and independent holdout

![Measured V0 and V1 results](av1-quality-first-grain-tf-dual-model-holdout.svg)

![Actual decoded crops](av1-quality-first-grain-tf-dual-model-holdout-actual-crops.svg)

The previous neutral artificial-noise sample yielded a V0-only pass for P5 Q34 Tune1 with grain8/denoise1, H4/QPC3, LP1/LA8, and `tf-strength=0`. Re-run the exact encoded source, x265 Q26 reference and AV1 candidate; require source/reference/AV1 signatures, byte counts and original V0 metrics to match. Add explicit VMAF v1.0.16 1080p 3H model on the same 480p grain-enabled decoded frames and the four other full-reference metrics; compare values only within each model. Retain V0 full-reference CAMBI. Then test identical AV1 settings on an independent 8-second 854×480p24 dark moving multicolor gradient, sparse grid and deterministic artificial noise7 (distinct source signature), x265 Q26 reference with the established Lanczos/hqdn3d chain. Exact normalized PTS are witnessed for all 192 frames within each fixture. Grain on/off decoded hashes independently verify actual synthesis.

| Fixture | Bytes Δ | Model | Mean VMAF Δ | Weak frames | Negative one-second V/S/Y/Cb/Cr | FR CAMBI mean Δ | Result |
|---|---:|---|---:|---:|---|---:|---|
| replay | -0.062% | V0 | +1.341902 | 0 | 0/0/0/0/0 | -0.146707 (V0) | Sample pass |
| replay | -0.062% | V1 | +1.845135 | 0 | 0/0/0/0/0 | -0.146707 (V0) | Sample pass |
| gradient | -25.977% | V0 | +0.708219 | 4 | 2/8/3/1/4 | -0.131743 (V0) | Reject |
| gradient | -25.977% | V1 | +2.136525 | 1 | 0/8/3/1/4 | -0.131743 (V0) | Reject |

Strict gate: no larger bytes, zero >2-point paired weak frames in both models, no negative one-second block across five metrics in each, no positive FR CAMBI mean or worst one-second delta. Artificial temporal noise is not real film grain; local RSS is not Railway container memory. No preset, runtime or deployment change. [Full raw evidence](av1-quality-first-grain-tf-dual-model-holdout.json).

**Decision:** the exact replay confirms the original sample pass under both models: VMAF +1.342 (V0) and +1.845 (V1), zero weak frames, no negative one-second blocks, no additional banding and 0.06155% fewer bytes. On the independent gradient the same recipe is 25.977% smaller and removes measured full-reference banding, with mean VMAF +0.708/+2.137. However V0 has four weak frames, V1 has one, both have eight negative SSIM blocks and further negative local PSNR blocks; reject. The new evidence prevents generalizing the first recipe, even though average VMAF and compression looked favorable. A further targeted low-contrast test can spend some of the size margin to address these failures; no runtime settings changed.
