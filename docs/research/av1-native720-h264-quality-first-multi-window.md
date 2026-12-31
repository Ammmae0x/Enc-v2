# Native720 H.264 AV1 quality-first: three controlled windows

![Measured three-window quality and compression](av1-native720-h264-quality-first-multi-window.svg)

![Actual decoded sample crops](av1-native720-h264-quality-first-multi-window-actual-crops.svg)

An independently generated 48-second H.264 progressive native720 BT.709 source includes moving-camera crops, contrast changes and deterministic temporal noise. This is a distinct source from the prior HEVC8 experiments. Original decoded stage hashes and normalized timestamps match exactly in all windows. Reference x265 Q26/LA14 uses the previously measured active settings, with the same common filter. The candidate is AV1 P4/Q35.5/T1/QPC3, LP1/LA8/H4. Quality is primary; speed is recorded but not a pass criterion.

| Offset | Size Δ | Original VMAF Δ V0/V1 | Filtered VMAF Δ V0/V1 | Weak/negative | FR CAMBI mean/worst Δ | Sample |
|---:|---:|---|---|---|---|---|
| 3s | -5.427% | +2.648/+1.464 | +2.682/+1.502 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 17s | -17.363% | +2.990/+2.201 | +3.045/+2.246 | 0/0 | +0.00000000/+0.00000000 | Pass |
| 37s | -3.763% | +2.909/+1.763 | +2.943/+1.809 | 0/0 | +0.00000000/+0.00000000 | Pass |

Aggregate sample bytes -8.358%. P4/Q36 at offset 17 also passes all gates with −21.147% bytes, but the less aggressive Q35.5 yields greater measured detail and is used across all three windows. Every sample must be equal or smaller with no weak frames, no negative one-second blocks and no FR CAMBI increase. One controlled source is not a global preset, production or full-video result. [Raw data](av1-native720-h264-quality-first-multi-window.json).

## Current-main actual staged preview (not a passing proposal)

![Actual three-window fail-closed trace](av1-native720-h264-quality-first-multi-window-actual-preview.svg)

After concurrent #1121 changed the preview timing and filter-thread bounds, the tentative H.264 quality-first scope was evaluated through the actual current-main preview control flow using local memory/watchdog/semaphore adapters and actual FFmpeg tools. The 800 MiB headroom adapter exercised the small-cgroup command branch, not actual Railway memory behavior. The source packet signature is identical. Packet-order-selected offsets 40 and 7 pass both runtime domains while offset 24 fails filtered VMAF on frame 45 (−2.353463 points), even though mean filtered VMAF improves +2.660671 and output is 1.912% smaller. Runtime candidate rejected in 164.919s within the 210s cap. No code scope or activation is shipped based on this result. [Exact preview trace](av1-native720-h264-quality-first-multi-window-actual-preview.json).

## Targeted refinement and independent detail

![Targeted temporal filter trial and independent decoded detail](av1-native720-h264-quality-first-multi-window-refinement.svg)

The exact rejected offset 24 was replayed with P4/Q35.5 and `tf-strength=0`, current-main timing and the small-cgroup reference filter thread count of one. x265 reference bytes exactly match the actual rejected window (1,343,887). TF0 increases size +3.105%, and the weak filtered frame 45 remains under both VMAF models; original V1 has two weak frames. Reject. A distinct H.264 controlled detail/noise source with the active Q26/LA14/FT2 reference passed one sample using normal TF: size -9.442%, original VMAF Δ V0/V1 +2.077/+1.560, zero weak or negative local windows, zero CAMBI increase. This does not override the actual failed three-window preview. [Refinement raw data](av1-native720-h264-quality-first-multi-window-refinement.json).
