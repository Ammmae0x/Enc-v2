# AV1 grain temporal strength: alternate live x265 Q28 reference

![Measured fidelity vs size](av1-quality-first-grain-x265q28-alternate.svg)

![Actual neutral noisy-source crops](av1-quality-first-grain-x265q28-alternate-actual-crops.svg)

Read-only Railway checks identified five recent x265 Q26 launches and one separate Q28 launch at 10:23 UTC Dec 31. The latter used fast, pools2, frame-threads1, lookahead12, AQ2, no SAO, deblock −1/−1, strong-intra-smoothing0, yuv420p10le and the standard denoise chain. Reproduce these reference parameters on the same synthetic noisy replay source, not private media; local native480p24 fixture with 192 matching normalized decoded PTS. The historical Q26 reference used lookahead14 and is not silently reused. Compare three AV1 P5 Tune1 grain8/denoise1 TF strength0 candidates at CRF35.5, CRF37 and CRF37.25. Repeated Q28 source/reference packet signatures, byte counts and both model means must match. The two VMAF models and four other full metrics are measured on grain-enabled decoded full frames, with V0 full-reference CAMBI and grain on/off SHA-256 witness.

| Recipe | Bytes Δ | Model | Mean VMAF Δ | Weak | Negative one-second V/S/Y/Cb/Cr | FR CAMBI mean Δ | Decision |
|---|---:|---|---:|---:|---|---:|---|
| P5-Q35.5-TFstrength0 | +14.597% | V0 | +2.587306 | 0 | 0/0/0/0/0 | -0.644080 | Reject |
| P5-Q35.5-TFstrength0 | +14.597% | V1 | +3.182721 | 0 | 0/0/0/0/0 | -0.644080 | Reject |
| P5-Q37-TFstrength0 | +0.261% | V0 | +2.127632 | 0 | 0/0/0/0/0 | -0.644080 | Reject |
| P5-Q37-TFstrength0 | +0.261% | V1 | +2.776167 | 0 | 0/0/0/0/0 | -0.644080 | Reject |
| P5-Q37.25-TFstrength0 | -2.374% | V0 | +1.990344 | 0 | 0/0/0/0/0 | -0.644080 | Sample pass |
| P5-Q37.25-TFstrength0 | -2.374% | V1 | +2.696067 | 0 | 0/0/0/0/0 | -0.644080 | Sample pass |

All results remain synthetic research-only, using full sequence comparisons, no new preset/admission or deployment, no claim of natural film grain fidelity or production memory. [Exact raw evidence](av1-quality-first-grain-x265q28-alternate.json).

**Decision:** the Q28 reference is 545,776 bytes and differs from the earlier Q26 reference. Q35.5 improves both model means (+2.587/+3.183) with no weak frames, no negative one-second block and zero measured FR CAMBI, but is 14.597% larger. Q37 preserves the fidelity gates (+2.128/+2.776) but is still 0.26073% larger; reject both strictly. Q37.25 yields 532,819 bytes (−2.37405%), VMAF +1.990/+2.696, the worst one-second VMAF +1.451/+2.410, zero weak frames and no negative five-metric block in either model, FR CAMBI decreases −0.644080 mean and −0.488757 worst local. Local FFmpeg peak 183,364 KiB; time 27.881 s vs reference 14.015 s. This is a dual-model **one synthetic sample pass** for the Q28 reference, not a production activation or a source-family guarantee. It requires an independent Q28 source holdout before further consideration. Speed tradeoff is explicitly reported because quality/compression are current priorities.
