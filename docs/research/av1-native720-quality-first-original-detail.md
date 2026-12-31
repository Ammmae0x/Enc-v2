# Native 720p quality-first proposal: original detail and banding

![Measured three-window quality and size outcomes](av1-native720-quality-first-original-detail.svg)

![Actual neutral decoded 720p crops](av1-native720-quality-first-original-detail-actual-crops.svg)

The current P9 Q38/Tune4 preview candidate loses local fidelity on the first 720p source. Test the bounded slower P5 Q35/Tune1/QPC3 candidate using the exact existing preview extraction and encode command builders (common standard filter). Source A has a partially tagged matrix, useful for research but outside the new exact BT.709 proposal. Independent source B has complete BT.709 tags and integer30, zero origin, square pixels, HEVC8, native 720p and 48 seconds. Its two distinct staged windows are dark (offset8) and brighter (offset24). The source B packet signatures repeat; its stage signatures differ. Every source-stage decoded frame hash for each window matches, all 120 normalized PTS align with the outputs, and the quality-first display-color presence guard passes. No film grain, external media or production encoding changes.

| Source / candidate | Size Δ | Filtered VMAF Δ V0/V1 | Original VMAF Δ V0/V1 | Original weak V0/V1 | FR CAMBI mean/worst Δ | Verdict |
|---|---:|---|---|---|---|---|
| Native HEVC8 source A · dark motion / P9-Q38-T4 | -3.138% | +0.062/-0.560 | +0.055/-0.558 | 21/39 | +0.000000/+0.000000 | Reject |
| Native HEVC8 source A · dark motion / P5-Q35-T1-QPC3 | -1.417% | +1.661/+1.234 | +1.645/+1.197 | 0/0 | +0.000000/+0.000000 | Sample pass |
| Independent BT.709 source B · dark motion / P5-Q35-T1-QPC3 | -3.681% | +1.633/+1.250 | +1.611/+1.233 | 0/0 | +0.000000/+0.000000 | Sample pass |
| Same BT.709 source B · brighter interval / P5-Q35-T1-QPC3 | -1.591% | +1.687/+1.342 | +1.668/+1.321 | 0/0 | +0.000000/+0.000000 | Sample pass |

The optional Quality-first preview proposes P5 Q35 only on the exact measured native720 BT.709/Q26 scope. It uses the unfiltered lossless stage, requires all existing filtered and original-scale full-reference metrics and banding gates, preserves display-color verification, and does not select/persist a codec or change the ordinary preview. Runtime full metrics remain pinned V0; the independent V1 results in this research are additional evidence. The existing resource/preview deadlines remain unchanged. Peak RSS is local FFmpeg process memory, not Railway cgroup memory. The three independent 4-second window results are not a runtime full-preview time guarantee, nor production admission. [Raw command, timing and metric evidence](av1-native720-quality-first-original-detail.json).
