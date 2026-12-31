# AV1 H2 TF0 against the stronger x265 Q26

![Exact Q26 challenge frontier](av1-native720-h264-q26-h2-tf0-quality-frontier.svg)

![Actual aligned frame45](av1-native720-h264-q26-h2-tf0-quality-frontier-actual-crops.svg)

The active Railway bot uses content-dependent settings, including x265 Q26/LA14/FT2. The marked H.264 native720p30 BT.709 moving-pan challenge at offset24 is a controlled synthetic source that previously exposed weak local frames. We replay the exact source, lossless stage hashes, normalized timestamps and x265 bytes/packet signature. Candidate VMAF V0 and V1 in original/filtered domains, all local 1s metrics, and original FR CAMBI must pass. All measurements are local, not live production data.

| Candidate | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | FR CAMBI mean/worst Δ | Gate |
|---|---:|---|---|---|---|---|
| P3-Q35.5-T1-QPC3 (H4) | -3.744% | +3.179/+2.100 | +3.223/+2.191 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q36-T1-QPC3 (H4) | -9.475% | +2.972/+1.884 | +3.010/+1.978 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q36-T1-QPC3-TF0-H2 | -16.726% | +2.840/+1.595 | +2.883/+1.690 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q35.5-T1-QPC3-TF0-H2 | -10.230% | +3.089/+1.890 | +3.129/+1.974 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q35-T1-QPC3-TF0-H2 | -3.669% | +3.152/+2.007 | +3.197/+2.105 | 2/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q34.5-T1-QPC3-TF0-H2 | +2.460% | +3.415/+2.167 | +3.466/+2.256 | 0/0 | +0.00000000/+0.00000000 | Reject |
| P3-Q34.75-T1-QPC3-TF0-H2 | -0.970% | +3.298/+2.144 | +3.342/+2.248 | 1/0 | +0.00000000/+0.00000000 | Reject |
| P2-Q35-T1-QPC3-TF0-H2 | -3.301% | +3.526/+2.235 | +3.571/+2.335 | 0/0 | +0.00000000/+0.00000000 | Sample pass |

No source-specific sample authorizes changing the live preset. The existing Q28 report-only feature remains separate. [Raw frontier data](av1-native720-h264-q26-h2-tf0-quality-frontier.json).

## Independent detail holdout

![Independent detail proof](av1-native720-h264-q26-h2-tf0-quality-frontier-independent.svg)

The prior detail source at offset21 is independent of the pan challenge. Exact source/stage evidence and the x265 Q26 reference size match the prior detail holdout. The P2 tests are slower deliberately; no live preset or throughput guarantee.

| Candidate | Size Δ | Original VMAF V0/V1 Δ | Weak/negative | FR CAMBI mean/worst Δ | Verdict |
|---|---:|---|---|---|---|
| P2-Q35-T1-QPC3-TF0-H2 | -13.962% | +2.438/+1.813 | 0/0 | +0.00000000/+0.00000000 | Sample pass |
| P2-Q35.5-T1-QPC3-TF0-H2 | -18.012% | +2.245/+1.651 | 0/0 | +0.00000000/+0.00000000 | Sample pass |

[Raw independent measurements](av1-native720-h264-q26-h2-tf0-quality-frontier-independent.json).

## Actual guarded Q26 preview

![Actual bounded P2 preview](av1-native720-h264-q26-h2-tf0-quality-frontier-actual-preview.svg)

P2 samples measured 75–76s locally, so the explicitly opt-in research recipe was evaluated with a 120s candidate timeout and 420s maximum full deadline. Default tool limits, the earlier Q28 report-only recipe, and all memory/size/quality/source-identity gates are unchanged. Result `quality_size_sample_evidence` / `quality_size_sample_only`, 387.327s and 3 completed windows. This uses actual FFmpeg subprocesses and bot control flow; the local memory/watchdog/semaphore adapters are simulated, not Railway. [Raw preview trace](av1-native720-h264-q26-h2-tf0-quality-frontier-actual-preview.json).

## Exact actual-window dual-model replay

![Dual model replay of all actual selected windows](av1-native720-h264-q26-h2-tf0-quality-frontier-dual-replay.svg)

All 7s,24s,40s windows selected by the actual preview were independently replayed using the same scoped encode command and governor, actual Q26 reference and exact source/stage/timestamp evidence. Reference and candidate byte counts must match the actual control flow for each window. Two VMAF models across both original-scale and common-filter domains are evaluated across 360 frames.

| Offset | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/negative | FR CAMBI Δ mean/worst | Gate |
|---:|---:|---|---|---|---|---|
| 7s | -5.298% | +2.824/+1.719 | +2.863/+1.756 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 24s | -13.938% | +2.372/+1.844 | +2.420/+1.884 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 40s | -9.984% | +2.712/+1.601 | +2.764/+1.622 | 0/0 | +0.00000000/+0.00000000 | Pass |

Aggregate bytes -9.546%, 3/3 windows pass. The candidate is a source-scoped, report-only preview, never an active preset or a production quality guarantee. [Raw replay evidence](av1-native720-h264-q26-h2-tf0-quality-frontier-dual-replay.json).
