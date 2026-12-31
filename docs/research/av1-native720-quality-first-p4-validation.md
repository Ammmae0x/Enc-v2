# Native720 quality-first P4: cross-source validation and actual completion

![Measured compression and fidelity](av1-native720-quality-first-p4-validation.svg)

![Actual decoded aligned crops](av1-native720-quality-first-p4-validation-actual-crops.svg)

Previous [native720 P5 proposal](av1-native720-quality-first-original-detail.md) and [actual full preview](av1-native720-quality-first-deadline.md) showed small byte savings with strong fidelity. The [independent moving crop](av1-native720-quality-first-pan-holdout.md) demonstrated more savings with slower P4. Re-evaluate the exact frozen B dark and brighter windows, preserving source/stage raw frame hashes, known SDR BT.709 declarations, decoded PTS, reference byte counts, packet signatures and every reference metric mean. C is a truly distinct controlled source. Local testing uses actual preview encode/filter/metrics and bounded SVT LP1/LA8/H4, no film grain. Modern V1 is an independent research witness; runtime V0 remains pinned. Effective current Railway x265 Q26 / fast / pools2 / frame-threads1 / LA14 / filter threads2 matches the reference seen in logs; no production test or deployment.

| Source | Candidate | Size Δ | Original VMAF Δ V0 / V1 | Filtered VMAF Δ V0 / V1 | Weak original + filtered | FR CAMBI Δ mean/worst | Verdict |
|---|---|---:|---|---|---|---|---|
| B · dark motion · offset 8s | P5-Q35-T1-QPC3 | -3.681% | +1.611/+1.233 | +1.633/+1.250 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| B · dark motion · offset 8s | P4-Q36-T1-QPC3 | -17.930% | +1.419/+1.019 | +1.442/+1.058 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| B · dark motion · offset 8s | P4-Q35.5-T1-QPC3 | -13.219% | +1.505/+1.167 | +1.530/+1.181 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| B · brighter interval · offset 24s | P5-Q35-T1-QPC3 | -1.591% | +1.668/+1.321 | +1.687/+1.342 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| B · brighter interval · offset 24s | P4-Q36-T1-QPC3 | -15.757% | +1.481/+1.135 | +1.496/+1.151 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| B · brighter interval · offset 24s | P4-Q35.5-T1-QPC3 | -11.237% | +1.581/+1.245 | +1.595/+1.264 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| C · independent moving crop · offset 17s | P5-Q35-T1-QPC3 | -1.313% | +2.164/+1.923 | +2.212/+1.953 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| C · independent moving crop · offset 17s | P4-Q36-T1-QPC3 | -16.638% | +2.031/+1.813 | +2.078/+1.843 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| C · independent moving crop · offset 17s | P4-Q35.5-T1-QPC3 | -12.043% | +2.211/+1.928 | +2.257/+1.967 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |

The full actual P4/Q35.5 preview uses the merged 210s opt-in deadline, the same three packet-ordered 7/40/24-second windows and exact source B signature. Reference bytes reproduce the actual P5 run. The same real FFmpeg tool paths are used with local admission telemetry, semaphore and subprocess adapters (not Railway OOM validation). Actual wall 169.724s vs previous P5 156.919s, aggregate size 3,030,292→2,632,357 B (-13.132%) compared with P5 2,913,415 B (-3.857%); every strict gate passes.

| Offset | P5 bytes | P4 bytes | P4 size vs x265 | P4 original VMAF Δ | Weak original / filtered | FR CAMBI Δ |
|---|---:|---:|---:|---:|---|---|
| 7s | 903,853 | 810,130 | -15.214% | +1.4590 | 0/0 | 0/0 |
| 40s | 1,000,626 | 912,190 | -13.088% | +1.7136 | 0/0 | 0/0 |
| 24s | 1,008,936 | 910,037 | -11.237% | +1.5814 | 0/0 | 0/0 |

Use P4 Q35.5 only as the existing exact-source **optional** native720 quality-first proposal: Q36 saves more bytes but has lower mean quality than Q35.5. Default quick/full, 480p, Q28, other metadata/geometry/cadence, and all local gates and resource limits are unchanged. No automatic selection, persistence or production activation. [Raw dual-model and execution data](av1-native720-quality-first-p4-validation.json).
