# Native 720p60 H.264 quality-first AV1 frontier

![Measured two-source frontier](av1-native720-h264-60fps-q26-quality-frontier.svg)

![Actual aligned synthetic crops](av1-native720-h264-60fps-q26-quality-frontier-crops.svg)

Two independent native progressive H.264 8-bit BT.709 720p60 controlled moving textures, 240 aligned frames at offset 7s. Compare to observed x265 Q26/LA14/FT2. Within each source, decoded stage, source and reference encoded packet identities match exactly across tests. Both VMAF models are measured together in each original/filtered domain with local SSIM/Y/Cb/Cr and original full-reference CAMBI.

| Source | Candidate | Size Δ | Original V0/V1 Δ | Original weak V0/V1 | Gate |
|---|---|---:|---|---|---|
| primary | P4-Q35-T1-QPC3-TF0-H2 | +40.263% | +3.900/+3.317 | 0/0 | Reject |
| primary | P4-Q33-T1-QPC3-TF0-H2 | +71.789% | +4.660/+4.018 | 0/0 | Reject |
| primary | P4-Q38.5-T1-QPC3-TF0-H2 | -4.814% | +2.274/+2.023 | 0/0 | Sample pass |
| primary | P4-Q39.5-T1-QPC3-TF0-H2 | -13.192% | +1.745/+1.513 | 1/0 | Reject |
| primary | P4-Q38.25-T1-QPC3-TF0-H2 | -1.822% | +2.428/+2.094 | 0/0 | Sample pass |
| primary | P4-Q38-T1-QPC3-TF0-H2 | +0.379% | +2.416/+2.174 | 0/0 | Reject |
| holdout | P4-Q38.5-T1-QPC3-TF0-H2 | -7.247% | +2.266/+1.669 | 0/1 | Reject |
| holdout | P4-Q39-T1-QPC3-TF0-H2 | -11.755% | +2.089/+1.632 | 0/1 | Reject |
| holdout | P4-Q38.25-T1-QPC3-TF0-H2 | -4.908% | +2.384/+1.811 | 0/0 | Sample pass |
| holdout | P4-Q38-T1-QPC3-TF0-H2 | -2.460% | +2.451/+1.906 | 0/0 | Sample pass |

The Q38.5 candidate passed the primary but failed independent frame 155 in V1. Q38.25 passes both, preserving the quality tail and all local metrics with -1.822% and -4.908% bytes. Local encode peak child RSS 218.9/219.5 MiB vs x265 349.2/351.5 MiB; encode time 34.936/33.349s vs 12.738/12.254s. This is a quality-first, not throughput, comparison.

[Raw evidence](av1-native720-h264-60fps-q26-quality-frontier.json).

## Actual guarded Q26 preview

![Actual bounded P4 preview](av1-native720-h264-60fps-q26-quality-frontier-actual-preview.svg)

P4 samples measured 33–35s locally, so the explicitly opt-in research recipe was evaluated with a 90s candidate timeout and 420s maximum full deadline. Default tool limits, the earlier Q28 report-only recipe, and all memory/size/quality/source-identity gates are unchanged. Result `rejected` / `local_full_quality`, 211.895s and 2 completed windows. This uses actual FFmpeg subprocesses and bot control flow; the local memory/watchdog/semaphore adapters are simulated, not Railway. [Raw preview trace](av1-native720-h264-60fps-q26-quality-frontier-actual-preview.json).

**Rejected:** offset 24s has 1 weak V1 frame(s), [{'frame': 75, 'delta': -2.1805240000000055}]. All local mean windows passed, but the frame-tail gate correctly failed. The third window and independent replay were not reached. No runtime recipe change is proposed.
