# Quality-first native720 H.264 60fps gradient-grid holdout

Continuous neutral synthetic 48s source, with gradients, grid in the middle, and noise late. Native 720p60 H.264/BT.709. An actual preview selected 24s first; current P4/Q41 rejected after the local full-quality check despite a 41.3% smaller result. Independent replay matched source signature and exact reference/candidate bytes. Full replay shows both original-scale and common-filter weak-frame counts.

![Measured comparison and actual aligned crop](av1-native720-h264-60fps-gradient-grid-quality-refinement.svg)

| 24s candidate | Size Δ | Original VMAF Δ V0/V1 | Weak filtered V0/V1; original V0/V1 | Negative local blocks | Gate |
|---|---:|---|---|---:|---|
| P4-Q41-T1-QPC3-TF0-H2 | -41.325% | +1.859/+0.328 | 3/6; 4/9 | 2 | Reject |
| P3-Q40.5-T1-QPC3-TF0-H2 | -40.971% | +2.416/+0.928 | 2/0; 2/4 | 1 | Reject |
| P3-Q38.25-T1-QPC3-TF0-H2 | -28.143% | +3.322/+1.959 | 0/0; 0/0 | 0 | Pass |

## Same P3/Q38.25 candidate on all three offsets

| Offset | Size Δ | Original VMAF Δ V0/V1 | Weak hits/negative blocks | FR CAMBI worst Δ | Gate |
|---:|---:|---|---|---:|---|
| 7s | -31.166% | +1.317/+1.015 | 14/4 | +0.000000 | Reject |
| 24s | -28.143% | +3.322/+1.959 | 0/0 | +0.000000 | Pass |
| 40s | -32.213% | +1.872/+1.852 | 4/4 | +0.000000 | Reject |

Weak hits are summed across the four model/view evaluations, not unique frames. Aggregate bytes change -30.234%; 1/3 strict windows pass. The input family is not globally qualified, and no production settings changed. A rejected window must remain rejected; no aggregation can conceal individual failures. [Raw trace and replay rows](av1-native720-h264-60fps-gradient-grid-quality-refinement.json).

## Early gradient follow-up

![Measured weak-frame refinement](av1-native720-h264-60fps-gradient-grid-quality-refinement-early7.svg)

| Candidate | Size Δ | Original VMAF V0/V1 Δ | Weak filtered V0/V1; original V0/V1 | Gate |
|---|---:|---|---|---|
| P3-Q35.5-T1-QPC3-TF0-H2 | -14.932% | +1.840/+1.872 | 0/0; 1/0 | Reject |
| P3-Q34-T1-QPC3-TF0-H2 | -2.183% | +2.200/+2.495 | 1/0; 1/0 | Reject |
| P3-Q35.5-T0-QPC3-TF0-H2 | -13.695% | +1.802/+1.754 | 1/0; 1/0 | Reject |
| P2-Q35.5-T1-QPC3-TF0-H2 | -7.097% | +2.488/+3.004 | 0/0; 0/0 | Pass |

[Exact replays, weak-frame indices and local metrics](av1-native720-h264-60fps-gradient-grid-quality-refinement-early7.json). Only this one rejected offset was refined; a local passing candidate still requires the other two windows and actual preview before wider qualification.

## Same P2/Q35.5 on all three windows

![Measured common recipe, including the late Cb loss](av1-native720-h264-60fps-gradient-grid-quality-refinement-p2-common.svg)

| Offset | Size Δ | Original VMAF V0/V1 Δ | Weak hits / negative blocks | Worst original Cb Δ | Gate |
|---|---:|---|---|---:|---|
| 7s | -7.097% | +2.488/+3.004 | 0/0 | +0.626937 dB | Pass |
| 24s | -11.710% | +4.918/+3.671 | 0/0 | +1.437509 dB | Pass |
| 40s | -13.488% | +3.175/+3.404 | 0/2 | -0.134114 dB | Reject |

Aggregate bytes -11.016%, 2/3 strict windows. No weak frames, but original-scale Cb loses 0.134114 dB in one 1s window of the last sample, detected in both VMAF model reports. This is a genuine gate rejection despite gains in other metrics. [Exact measurements](av1-native720-h264-60fps-gradient-grid-quality-refinement-p2-common.json).

## Late Cb refinement and common P2/Q34.5

![Measured late chroma refinement and all windows](av1-native720-h264-60fps-gradient-grid-quality-refinement-p2-refined.svg)

| Late candidate | Size Δ | Original worst Cb Δ | Weak hits / negative blocks | Gate |
|---|---:|---:|---|---|
| P2-Q35-T1-QPC3-TF0-H2 | -9.774% | -0.114579 dB | 1/2 | Reject |
| P2-Q34.5-T1-QPC3-TF0-H2 | -5.063% | +0.043109 dB | 0/0 | Pass |

| Offset | Size Δ | Original VMAF V0/V1 Δ | Weak hits / negative blocks | Worst original Cb Δ | Gate |
|---|---:|---|---|---:|---|
| 7s | +1.216% | +2.580/+3.348 | 0/0 | +0.762238 dB | Reject |
| 24s | -2.858% | +5.384/+3.958 | 0/0 | +1.538307 dB | Pass |
| 40s | -5.063% | +3.402/+3.558 | 0/0 | +0.043109 dB | Pass |

Aggregate bytes -2.444%, 2/3 strict windows. [Exact measurements](av1-native720-h264-60fps-gradient-grid-quality-refinement-p2-refined.json). No activation or full-video claim.

## Fractional CRF P2/Q34.75 common recipe

![Fractional CRF actual measured comparison](av1-native720-h264-60fps-gradient-grid-quality-refinement-p2-q34-75.svg)

| Offset | Size Δ | Original VMAF V0/V1 Δ | Weak hits / negative blocks | Worst original Cb Δ | Gate |
|---|---:|---|---|---:|---|
| 7s | -1.121% | +2.503/+3.155 | 0/0 | +0.666927 dB | Pass |
| 24s | -5.405% | +5.281/+3.991 | 0/0 | +1.528359 dB | Pass |
| 40s | -7.249% | +3.335/+3.435 | 0/0 | +0.013189 dB | Pass |

Aggregate bytes -4.821%, 3/3 strict sampled windows. A lab-only actual-preview replay remains necessary before considering a report-only recipe. [Exact measurements](av1-native720-h264-60fps-gradient-grid-quality-refinement-p2-q34-75.json). No production settings changed.
