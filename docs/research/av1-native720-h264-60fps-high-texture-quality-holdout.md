# Native 720p60 high-texture quality holdout

![Measured high-texture comparison](av1-native720-h264-60fps-high-texture-quality-holdout.svg)

![Actual aligned high-texture crops](av1-native720-h264-60fps-high-texture-quality-holdout-crops.svg)

The controlled source is a seeded cellular automaton at 60fps with RGB-to-limited-range BT.709 conversion, nearest-neighbor texture, and moving text. Encoded to native H.264 1280×720 before evaluation. All candidates share the exact same source ID, decoded stage ID and 240 normalized PTS frames. This is deliberately different from earlier moving geometry. Reference x265 Q26/LA14/FT2 and Q28/LA12/FT1 match observed Railway settings. All four quality views use pinned V0/V1 metrics plus local SSIM/Y/Cb/Cr and original FR CAMBI.

| Reference | Candidate | Size Δ | Original V0/V1 Δ | Filtered V0/V1 Δ | Weak/local negative | Gate |
|---|---|---:|---|---|---|---|
| Q26 | P3-Q38.25-T1-QPC3-TF0-H2 | -25.206% | +11.449/+8.758 | +11.600/+8.927 | 0/0 | Sample pass |
| Q28 | P4-Q41-T1-QPC3-TF0-H2 | +8.313% | +15.392/+12.017 | +15.479/+12.192 | 0/0 | Reject |
| Q28 | P3-Q38.25-T1-QPC3-TF0-H2 | -8.795% | +17.995/+14.209 | +18.102/+14.400 | 0/0 | Sample pass |
| Q28 | P4-Q42.5-T1-QPC3-TF0-H2 | -0.252% | +13.960/+9.812 | +14.075/+9.987 | 0/0 | Sample pass |

P3 Q38.25 against Q26 measured 118.767s, almost the 120-second scoped candidate cap. The Q28 P4 Q41 attempt was rejected for +8.313% bytes despite substantial quality gains. Candidate timing and memory are measured local child processes; no Railway, full-video, or global production guarantee. The P3 Q26 and P3 Q28 comparisons are bound to the same output packet signature and exact byte count. No defaults, timeouts or size/quality gates are altered.

[Raw evidence](av1-native720-h264-60fps-high-texture-quality-holdout.json).

## Actual guarded 48s first-window retry

![Actual bounded retry](av1-native720-h264-60fps-high-texture-quality-holdout-actual-preview.svg)

Result `rejected` / `sample_size`, 416.255s / 780s, 2 completed windows. The P4 Q41 first attempt uses the existing 90s candidate/420s total bound. Only a verified first-window size rejection may choose P3 Q38.25 once, with a measured proposed 150s candidate/780s overall deadline from the original start. All existing later-window, source, memory, quality and size gates remain unchanged. Actual FFmpeg and bot preview control flow used locally; semaphore/watchdog/headroom adapters simulated. [Raw preview trace](av1-native720-h264-60fps-high-texture-quality-holdout-actual-preview.json).

The discarded first attempt was 5,426,048 bytes in 76.765s and is included in the total wall time. All accepted windows use a single P3 recipe, never mixed evidence.

The retry was not qualified. No candidate code change is proposed from this run.
