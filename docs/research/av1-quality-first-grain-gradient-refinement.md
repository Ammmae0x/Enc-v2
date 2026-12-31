# AV1 grain temporal strength: independent dark-gradient CRF and grain refinement

![Measured fidelity vs size](av1-quality-first-grain-gradient-refinement.svg)

![Actual neutral low-contrast crops](av1-quality-first-grain-gradient-refinement-actual-crops.svg)

The independent dark moving gradient previously rejected P5 Q34 grain8/denoise1/Tune1/TF strength0 even though bytes were 25.977% below x265 Q26 and average VMAF improved. Test lower Q31.5 at identical grain8, and Q31.5 with grain4 (only grain strength changed between the new variants). Reuse the exact gradient source x265 Q26 reference packet signatures, bytes and both model metrics; each candidate has 192 exact normalized decoded timestamps. Keep all earlier five metrics, VMAF v0 and v1, plus V0 full-reference CAMBI. Grain on/off hash witnesses actual synthesis. This is refinement of the existing separate fixture, not independent validation of a new passing recipe.

| Recipe | Bytes Δ | Model | Mean VMAF Δ | Weak | Negative one-second V/S/Y/Cb/Cr | FR CAMBI mean Δ | Decision |
|---|---:|---|---:|---:|---|---:|---|
| P5-Q34-TFstrength0 | -25.977% | V0 | +0.708219 | 4 | 2/8/3/1/4 | -0.131743 | Reject |
| P5-Q34-TFstrength0 | -25.977% | V1 | +2.136525 | 1 | 0/8/3/1/4 | -0.131743 | Reject |
| P5-Q31.5-TFstrength0-grain8 | -20.406% | V0 | +1.320483 | 3 | 2/6/2/0/3 | -0.131743 | Reject |
| P5-Q31.5-TFstrength0-grain8 | -20.406% | V1 | +2.593996 | 1 | 0/6/2/0/3 | -0.131743 | Reject |
| P5-Q31.5-TFstrength0-grain4 | -22.482% | V0 | +1.797925 | 1 | 1/0/0/0/0 | -0.131743 | Reject |
| P5-Q31.5-TFstrength0-grain4 | -22.482% | V1 | +3.638154 | 0 | 0/0/0/0/0 | -0.131743 | Reject |

All results remain synthetic research-only, using full sequence comparisons, no new preset/admission or deployment, no claim of natural film grain fidelity or production memory. [Exact raw evidence](av1-quality-first-grain-gradient-refinement.json).

**Decision:** Q31.5/Grain8 spends part of the original byte margin (−20.406%) and improves both model averages (+1.320/+2.594), but six negative SSIM blocks, other negative PSNR blocks, and three/one paired weak frames remain; reject. At identical Q31.5, Grain4 is smaller (−22.482%) and improves VMAF +1.798/+3.638, all 8 local SSIM and chroma/luma PSNR windows, and removes measured FR CAMBI increase. V1 has zero weak frames and no negative block, but V0 still flags frame 0 (−2.838) and the first one-second VMAF block (−0.089444). Strict reject. This favors smaller synthesis strength on this particular controlled low-noise gradient but does not establish a general grain classifier or preset. A further slower/lower-CRF candidate can test whether the first-frame deficit resolves while preserving the measured byte margin.
