# HD quality-first: fractional CRF, P3/P4, and temporal-filter tradeoffs

![Measured preset and banding tradeoffs](av1-hd-quality-first-preset-banding-tradeoffs.svg)

![Actual decoded passing-sample crops](av1-hd-quality-first-preset-banding-tradeoffs-actual-crops.svg)

Exact source/stage/filtered-input and x265 packet/metric parity from both previous HD 1080p H.264 to 720p studies. Compare fractional CRF 33.5/33.75, P3 Q34 and P4 Q34 TF strength 0 against P4 Q34. Each option measures both VMAF models and both original scale-only and common-filter domains, all five local metrics, 120 aligned frames, and original full-reference CAMBI. No tolerance is substituted for the strict joint gates.

| Source | Option | Size Δ | Original VMAF V0/V1 Δ | Filtered VMAF V0/V1 Δ | Weak + negative local count (all domains) | FR CAMBI mean/worst Δ | Gate |
|---|---|---:|---|---|---:|---|---|
| grid | P4 Q34 | -6.525% | +2.458/+2.195 | +2.444/+2.172 | 0 | +0.00000112/+0.00000447 | BANDING |
| grid | P4 Q33.5 | -2.923% | +2.535/+2.275 | +2.518/+2.268 | 0 | +0.00000000/+0.00000000 | PASS |
| grid | P4 Q33.75 | -3.592% | +2.466/+2.248 | +2.449/+2.221 | 0 | +0.00000000/+0.00000000 | PASS |
| grid | P3 Q34 | -9.048% | +2.579/+2.334 | +2.568/+2.310 | 0 | +0.00000000/+0.00000000 | PASS |
| grid | P4 Q34 TF0 | +6.413% | +2.417/+2.274 | +2.398/+2.253 | 0 | +0.00000000/+0.00000000 | SIZE |
| pan | P4 Q34 | -5.610% | +2.835/+2.621 | +2.815/+2.605 | 0 | +0.00000000/+0.00000000 | PASS |
| pan | P4 Q33.5 | -0.633% | +2.984/+2.791 | +2.966/+2.760 | 0 | +0.00000448/+0.00001790 | BANDING |
| pan | P4 Q33.75 | -3.155% | +2.947/+2.678 | +2.924/+2.655 | 0 | +0.00001689/+0.00006757 | BANDING |
| pan | P3 Q34 | -8.691% | +3.174/+2.820 | +3.155/+2.810 | 0 | +0.00001586/+0.00006343 | BANDING |
| pan | P4 Q34 TF0 | -1.103% | +2.866/+2.689 | +2.843/+2.666 | 0 | +0.00000000/+0.00000000 | PASS |

Every rejected sample remains rejected. A lower CRF or slower preset need not monotonically reduce banding; select source-specific trials and require all sampled gates, not only average VMAF. Child RSS and run time are local evidence; no live configuration or production activation. [Raw measurements](av1-hd-quality-first-preset-banding-tradeoffs.json).
