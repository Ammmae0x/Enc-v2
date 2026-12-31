# AV1 film-grain synthesis with controlled artificial temporal noise

![Measured grain and compression outcomes](av1-quality-first-grain-synthesis-lab.svg)

![Actual decoded grain on/off frames](av1-quality-first-grain-synthesis-lab-actual-crops.svg)

Separate research on the [SVT-AV1 documented film-grain and denoise options](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Parameters.md). Artificial temporal/uniform noise is not natural film grain. Use a neutral 8s 854×480p24 H.264 clip with deterministic noise amount12/seed690731, reduced contrast, grid, square pixels, CRF18. Reference x265 Q26 fast, standard Lanczos/hqdn3d. AV1 P5 Q34/Tune1/QPC3/H4, bounded LP1/LA8, scale-only, independent grain8/denoise1 or denoise0 settings. All decoded timestamp sequences exactly match 192 frames. Measure the actual displayed (grain-enabled libdav1d) decoded output against the original decoded source using VMAF v0, SSIM, Y/Cb/Cr PSNR and full-reference CAMBI; compare the grain-enabled and disabled decoded hashes to verify whether synthesis is actually present.

| Recipe | Bytes Δ | Mean VMAF Δ | Weak | Negative windows V/S/Y/Cb/Cr | CAMBI FR mean Δ | Worst 1s FR delta | Grain on/off difference | Peak KiB | Strict |
|---|---:|---:|---:|---|---:|---:|---|---:|---|
| P5-Q34-no-grain | -12.073% | +1.309958 | 2 | 0/0/0/0/0 | +0.481428 | +0.584427 | False | 183,504 | Reject |
| P5-Q34-grain8-denoise1 | -11.213% | +1.081376 | 2 | 0/0/0/0/0 | -0.146707 | -0.049682 | True | 182,724 | Reject |
| P5-Q34-grain8-denoise0 | -9.464% | +1.197636 | 2 | 0/0/0/0/0 | -0.146707 | -0.049682 | True | 182,872 | Reject |

Strict requires no larger bytes, no weak frames or negative 1s blocks across the original five metrics, and nonincreasing mean and worst 1s full-reference CAMBI. These criteria can penalize intentional stochastic grain differences; no subjective validation is claimed. Report failures honestly instead of enabling a global grain value. One synthetic source, no production activation or memory guarantee. [Exact packet, decoded hash, and metric evidence](av1-quality-first-grain-synthesis-lab.json).

**Decision:** all three candidates are strict rejects; no change to any preset. Grain8 with denoise1 reduces bytes by 11.213%, with a positive VMAF mean and no negative five-metric one-second blocks. Its full-reference CAMBI falls to zero versus the x265 reference, and the grain-on/off decoded SHA-256 differs. Grain8 without denoise retains a 9.464% saving, improves mean VMAF by 1.198 and also removes measured FR banding, but both have two weak frames. The no-grain candidate saves 12.073% yet increases FR CAMBI and also has two weak frames. These measures are for the deterministic artificial noise fixture, not subjective natural grain fidelity. The next experiment can spend some of the measured byte margin with a lower CRF or slower preset, then verify on an independent source before considering any software change.
