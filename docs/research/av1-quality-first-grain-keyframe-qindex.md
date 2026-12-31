# AV1 quality-first gradient keyframe quantizer offset

![Measured keyframe quantizer and independent source results](av1-quality-first-grain-keyframe-qindex.svg)

Earlier [gradient refinement](av1-quality-first-grain-gradient-refinement.md) retained a weak frame at the first keyframe despite space savings. On the frozen 854×480p24 synthetic gradient, x265 fast Q26/LA14/FT1/pools2, filter threads2, 96-frame GOP and original-detail metrics, test P4 Q30 grain4, P5 Q29 grain4, P5 Q29 grain2, and finally the identical P5 Q29 grain4 recipe with SVT's documented fixed Q-index offset mode 2 and key-frame offset −24. No claim is made that the entire rate-control algorithm is unchanged: the flags are applied as a package and the data below compares actual outputs. See the [SVT-AV1 parameter guide](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.3.0/Docs/Parameters.md). All frozen source/reference signatures and mean metrics match among four reruns. The independent continuous 24-second synthetic gradient spans six 4-second GOP intervals, with 576 aligned decoded frames; the first holdout size failure is then retuned at the exact same reference and source. Grain-enabled decode is used; on/off hashes verify synthesis.

| Recipe | Bytes Δ | VMAF Δ V0/V1 | Weak V0/V1 | Negative 1s V/S/Y/Cb/Cr (V0; V1) | FR CAMBI mean / worst Δ | Result |
|---|---:|---|---|---|---|---|
| P4 Q30 grain4 | -17.345% | +2.167/+4.303 | 2/0 | 1/0/0/0/0; 0/0/0/0/0 | -0.131743 / -0.001340 | Reject |
| P5 Q29 grain4 | -14.022% | +2.051/+4.170 | 1/0 | 1/0/0/0/0; 0/0/0/0/0 | -0.131743 / -0.001340 | Reject |
| P5 Q29 grain2 | -19.975% | +2.209/+4.390 | 3/2 | 1/0/0/0/0; 0/0/0/0/0 | -0.131710 / -0.001340 | Reject |
| P5 Q29 grain4 + key offset −24 | -12.530% | +2.372/+4.532 | 0/0 | 0/0/0/0/0; 0/0/0/0/0 | -0.131743 / -0.001340 | Sample pass |
| 24s independent gradient · P5 Q29 offset −24 | +17.515% | +5.498/+7.593 | 0/0 | 0/0/0/0/0; 0/0/0/0/0 | -0.021386 / +0.000000 | Reject |
| 24s independent gradient · P5 Q31.5 offset −24 | +3.581% | +4.440/+6.266 | 2/0 | 0/0/0/0/0; 0/0/0/0/0 | -0.021386 / +0.000000 | Reject |
| 24s independent gradient · P5 Q33 offset −36 | -1.426% | +3.936/+5.705 | 0/0 | 0/0/0/0/0; 0/0/0/0/0 | -0.021386 / +0.000000 | Sample pass |

No speed threshold because quality and compression take priority; all local timings and peak RSS remain in the raw evidence. No live presets, source admission or deploy changed. [Exact raw evidence](av1-quality-first-grain-keyframe-qindex.json).

## Same Q33 offset recipe on a separate source and decoder settings

![Actual same-frame grain on/off crops and measurements](av1-quality-first-grain-keyframe-qindex-decoder.svg)

| Source / grain synthesis | Bytes Δ | VMAF Δ V0/V1 | Weak V0/V1 | FR CAMBI Δ mean / worst 1s | Verdict |
|---|---:|---|---|---|---|
| Frozen dark gradient · 8 s / on | -21.976% | +1.751/+3.564 | 0/0 | -0.131743 / -0.001340 | Sample pass |
| Frozen dark gradient · 8 s / off | -21.976% | +1.799/+1.686 | 0/0 | +0.725350 / +0.991118 | Reject |
| Independent HEVC8 dark gradient · 20 s / on | -13.242% | +2.873/+5.108 | 0/0 | -0.014786 / +0.000000 | Sample pass |
| Independent HEVC8 dark gradient · 20 s / off | -13.242% | +2.993/+3.471 | 0/0 | +0.003740 / +0.030350 | Reject |

Decoder grain synthesis is a quality dependency for these artificial-noise trials; the exact same output packets are decoded with film grain enabled and disabled. Higher mean VMAF with grain ignored does not override a banding regression. No guarantee about Telegram or device rendering; all results remain source-specific offline evidence.
