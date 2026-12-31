# Native720 AV1 quality-first: independent pan holdout

![Measured three-candidate quality comparison](av1-native720-quality-first-pan-holdout.svg)

![Actual decoded aligned crops](av1-native720-quality-first-pan-holdout-actual-crops.svg)

The guarded native720 P5/Q35/Tune1/QPC3 proposal passed the full three-window controlled source B preview. This is a new independent controlled HEVC8 native720 BT.709 source with a moving camera crop, contrast change, and deterministic temporal noise, not a replay of B. Use exactly the source/encode/filter command builders from the preview, verified lossless raw stage frame hashes, complete display metadata, 120 aligned timestamps, both VMAF models, all five local metrics in common-filter and original-target domains and original full-reference CAMBI. Compare current P5/Q35 with slower P4 Q36 and Q35.5. All candidates use T1/QPC3 and existing bounded LP1/LA8/H4, no grain.

| Candidate | Size Δ | Original VMAF Δ V0/V1 | Filtered VMAF Δ V0/V1 | Original weak V0/V1 | Filtered weak V0/V1 | FR CAMBI mean/worst Δ | Verdict |
|---|---:|---|---|---|---|---|---|
| P5-Q35-T1-QPC3 | -1.313% | +2.164/+1.923 | +2.212/+1.953 | 0/0 | 0/0 | +0.000000/+0.000000 | Sample pass |
| P4-Q36-T1-QPC3 | -16.638% | +2.031/+1.813 | +2.078/+1.843 | 0/0 | 0/0 | +0.000000/+0.000000 | Sample pass |
| P4-Q35.5-T1-QPC3 | -12.043% | +2.211/+1.928 | +2.257/+1.967 | 0/0 | 0/0 | +0.000000/+0.000000 | Sample pass |

A sample pass requires size no larger, no >2-point weak frames or negative one-second windows in either model/domain across all five metrics, and no full-reference banding increase. More detail at larger size or average gain with local regression is rejected. No global preset or production change; child RSS is local, not Railway. [Raw evidence](av1-native720-quality-first-pan-holdout.json).
