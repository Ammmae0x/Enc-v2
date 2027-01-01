# One metric worker vs two — measured Q38.5 low-memory option

Optional `/crftest retention --offset 16 --container mp4 --fps 25 --reference q26-la14 --candidate q38.5 --metric-workers 1`.

**No runtime changes or default changes.** The existing explicit metric-worker selection was independently replayed on the two previously authored silent native H.264 1080p25 MP4 windows, with the same exact scoped Q38.5 P4 AV1 900p and x265 Q26/LA14 720p. All 100 exact source/stage/output PTS, pixel and color proofs still apply. Same strict size, quality, weak-frame and FR CAMBI gates. The 210-second total deadline and existing per-operation limits/floors are unchanged.

![Measured one-worker reduction in child RSS with exact quality report outcomes](av1-retention-native-mp4-h264-25fps-q385-workers.svg)

| Actual report measure | Flat A (offset 0) | Independent B (offset 4) |
|---|---:|---:|
| Two→one worker overall peak child RSS | 528,660→393,328 KiB (−25.60%) | 526,216→382,248 KiB (−27.36%) |
| Two→one worker metric-only peak child RSS | 528,660→368,792 KiB (−30.24%) | 526,216→357,452 KiB (−32.07%) |
| End-to-end local report time | 148.056→169.883 s (+14.74%) | 115.021→135.605 s (+17.90%) |
| Actual file / packet size, x265→AV1 | 33,462→15,990 B / 28,969→14,727 B | 39,559→20,678 B / 35,066→19,415 B |
| Quality and size evidence equality | 14/14 exact | 14/14 exact |
| Strict one-worker outcome | PASS sample | PASS sample |

The equality comparison includes final status, quality/size statuses, weak-frame counts, exact file and video packet sizes, both VMAF model and all mean/one-second metrics, all negative-window indices and full-reference banding. Both independent actual reports completed inside cap; zero weak frames, negative local quality windows or positive FR CAMBI windows. This is report-field equality, not a claim about identical compressed packet content without a direct bitstream hash.

One worker is an explicit lower-child-RSS option for these **controlled short** reports, at a longer elapsed time. Local FFmpeg individual child RSS is not Railway aggregate cgroup memory, and the result does not prove 1 GB Railway admission, whole-video performance, texture or other source profiles. Existing default is two workers. No new limit increases, automatic switches or deployment.

Added explicit CLI/formatter and preview test cases to verify the complete Q38.5/one-worker identity, packet gate and existing 55-second metric cap. 288 isolated focused actual fixture cases passed; six environment-dependent omitted. [Exact one/two-worker evidence](av1-retention-native-mp4-h264-25fps-q385-workers.json).
