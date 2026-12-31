# AV1 film-grain synthesis with controlled artificial temporal noise

![Measured grain and compression outcomes](av1-quality-first-grain-synthesis-refine.svg)

![Actual decoded grain on/off frames](av1-quality-first-grain-synthesis-refine-actual-crops.svg)

Separate research on the [SVT-AV1 documented film-grain and denoise options](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Parameters.md). Artificial temporal/uniform noise is not natural film grain. Use a neutral 8s 854×480p24 H.264 clip with deterministic noise amount12/seed690731, reduced contrast, grid, square pixels, CRF18. Reference x265 Q26 fast, standard Lanczos/hqdn3d. Earlier grain8/denoise1 at P5 Q34 achieved 11.213% smaller bytes and zero measured FR CAMBI but two weak frames. Spend part of that margin with P5 Q33.5/Q33 and slower P4 Q33.5, keeping grain8/denoise1, Tune1/QPC3/H4, LP1/LA8, scale-only. Exact source/reference packet signatures, size and metrics must match the previous lab. These are refinements on the same fixture, not independent holdouts. All decoded timestamp sequences exactly match 192 frames. Measure the actual displayed (grain-enabled libdav1d) decoded output against the original decoded source using VMAF v0, SSIM, Y/Cb/Cr PSNR and full-reference CAMBI; compare the grain-enabled and disabled decoded hashes to verify whether synthesis is actually present.

| Recipe | Bytes Δ | Mean VMAF Δ | Weak | Negative windows V/S/Y/Cb/Cr | CAMBI FR mean Δ | Worst 1s FR delta | Grain on/off difference | Peak KiB | Strict |
|---|---:|---:|---:|---|---:|---:|---|---:|---|
| P5-Q33.5-grain8-denoise1 | -7.501% | +1.150127 | 2 | 0/0/0/0/0 | -0.146707 | -0.049682 | True | 183,032 | Reject |
| P5-Q33-grain8-denoise1 | -3.048% | +1.221931 | 2 | 0/0/0/0/0 | -0.146707 | -0.049682 | True | 183,156 | Reject |
| P4-Q33.5-grain8-denoise1 | -12.517% | +1.203464 | 2 | 0/0/0/0/0 | -0.146707 | -0.049682 | True | 187,068 | Reject |

Strict requires no larger bytes, no weak frames or negative 1s blocks across the original five metrics, and nonincreasing mean and worst 1s full-reference CAMBI. These criteria can penalize intentional stochastic grain differences; no subjective validation is claimed. Report failures honestly instead of enabling a global grain value. One synthetic source, no production activation or memory guarantee. [Exact packet, decoded hash, and metric evidence](av1-quality-first-grain-synthesis-refine.json).

**Decision:** all refinements remain strict rejects. P4 Q33.5 delivered 12.517% smaller bytes versus x265, mean VMAF +1.203, no negative five-metric local windows, and zero full-reference CAMBI; both frames 0 and 96 nevertheless lose more than two VMAF points (−3.092 and −2.703). P5 Q33.5 saved 7.501% and Q33 saved 3.048%, and both have the same two weak frame indices. Reduced CRF alone did not resolve localized fidelity loss. These coincide with the configured GOP boundaries; the next experiment should explicitly witness decoded keyframe indices before interpreting a relationship, and compare alternate temporal-filter choices rather than assume a cause. No preset activation.
