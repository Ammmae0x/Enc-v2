# Q38.5 quality margin — explicit native 25fps MP4 samples

**Report only, no default change.** `/crftest retention --offset 16 --container mp4 --fps 25 --reference q26-la14 --candidate q38.5`

![Q38.5 measured holdout banding recovery and file savings](av1-retention-native-mp4-h264-25fps-q385.svg)

The [previous Q40 comparison](av1-retention-native-mp4-h264-25fps.md) showed the independently authored native H.264 8-bit 1080p25 flat-art motion holdout B failed full-reference local banding, despite significant byte savings and positive VMAF. We altered **only the SVT candidate CRF** from 40 to 38.5 (P4, 900p, other parameters identical) and retained the same 720p x265 Q26/LA14 paired reference, exact original-display witness and thresholds. These are silent, controlled synthetic windows, not a natural-video or production claim.

| Measurement | Flat A, offset 0 | Independent flat B, offset 4 |
|---|---:|---:|
| Q40 MP4 files | 33,462 → 16,666 B (−50.19%) | 39,559 → 19,062 B (−51.81%) |
| Q38.5 MP4 files | 33,462 → 15,990 B (−52.21%) | 39,559 → 20,678 B (−47.73%) |
| Q38.5 selected video packets | 28,969 → 14,727 B (−49.16%) | 35,066 → 19,415 B (−44.63%) |
| Q38.5 mean VMAF V0 / V1 | +1.849 / +2.889 | +2.820 / +3.051 |
| Weak frames, negative one-second metric cells | 0, 0 | 0, 0 |
| Q40 FR CAMBI local max increase | 0 | +0.01673876 (4 failing windows) |
| Q38.5 FR CAMBI local max increase | 0 | 0 |
| Q38.5 complete report | 148.056s | 115.021s |
| Peak measured individual child RSS | 528,660 KiB | 526,216 KiB |
| Q40 strict decision | PASS sample | REJECT |
| Q38.5 strict decision | PASS sample | PASS sample |

Both integrated reports used actual encoded native 25fps inputs, exact 100-frame native source/stage/output PTS and geometry/color; all six metrics met all strict local thresholds and both size gates. B was reproduced independently offline and in the integrated report: exact equality of 14 detailed evidence fields including complete file/payload sizes, both VMAF means, weak/local windows and full-reference banding. No deadlines/floors relaxed (210s total); only candidate CRF changed. B trades 1,616 B vs Q40 to remove the failed banding gate, while still beating x265 in both size measures. A's nonmonotonic measured size is reported rather than assuming CRF directly predicts size.

Candidate scope is fixed to native H.264 8-bit **1080p25 MP4 with Q26/LA14**; any other identity fails closed before acquiring media or constructing a report. No automatic codec selection. Texture control at Q40 previously timed out safely; no Q38.5 generalization to texture, 30/60fps, HEVC or long videos. Largest individual child RSS is not cgroup peak or Railway validation. 286 actual isolated focused fixture cases passed, six environment-dependent omitted; full CI required. [Exact integrated and offline measurements](av1-retention-native-mp4-h264-25fps-q385.json).


## Optional lower-memory measurement

[One-worker vs two-worker verification](av1-retention-native-mp4-h264-25fps-q385-workers.md) independently replayed both windows with `--metric-workers 1`: all 14 strict quality and size evidence fields match, while peak local child RSS declined. Existing default remains two workers.
