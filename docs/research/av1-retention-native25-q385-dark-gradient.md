# Independent dark-gradient and fine-grid motion — 25fps Q38.5 retention holdout

**Report only; no runtime or default changes.** This is a third, independently authored synthetic holdout for the existing command:

```
/crftest retention --offset 0 --container mp4 --fps 25 --reference q26-la14 --candidate q38.5
```

![Actual decoded neutral frame previews and measured file/quality outcomes](av1-retention-native25-q385-dark-gradient.svg)

The silent authored fixture contains a dark, slowly rotating radial gradient and a moving low-contrast fine-grid card (native H.264 8-bit 1920×1080, 25 fps, explicit BT.709 and limited range). Unlike the two earlier flat-art windows, this probes gradient banding plus thin moving detail at the same time. It is **not** a ground truth for natural texture, footage, or a complete video. The first fixture generation was correctly rejected because original transfer/primaries were absent; only the generator was corrected to declare its known authored color metadata (no forcing missing metadata in real input). The actual current report path then verified the exact 100-frame source/stage/output clock, FFV1 stage pixel hashes, geometry, color, selected MP4 packet counts, and full paired quality results.

| Measured | 720p x265 Q26/LA14 | 900p AV1 P4 Q38.5 | Candidate outcome |
|---|---:|---:|---|
| Complete MP4 bytes | 50,257 | 27,535 | −45.21% |
| Selected video packet bytes | 45,764 | 26,272 | −42.59% |
| Mean VMAF V0/V1 delta | baseline | +9.4018 / +7.8167 | PASS |
| Worst one-second VMAF V0/V1 delta | baseline | +8.7222 / +7.4250 | PASS |
| Mean SSIM / Y / Cb / Cr PSNR delta | baseline | +0.00082329 / +2.43465 / +1.94133 / +1.25594 | PASS |
| Negative one-second metric cells; weak frames V0/V1 | baseline | 0; 0/0 | PASS |
| Full-reference CAMBI worst second increase; positive windows | baseline | 0; none | PASS |
| Encode elapsed | 13.038 s | 16.985 s | Local speed tradeoff |
| Encode individual child RSS | 360,720 KiB | 381,648 KiB | Local measurement only |

The strict report decision and both size gates passed. End-to-end local report elapsed **146.547 s** (within the unchanged 210 s total); largest measured individual child RSS **523,100 KiB** (metric stage). Tested on two pinned local cores, FFmpeg 8.1.3/SVT, actual current report code at `20c3e60` with a local bounded subprocess adapter and archived low-memory governor; not Railway admission, aggregate cgroup memory, end-to-end long-video performance, or automatic quality proof. No cap/deadline/default relaxed. Frame previews were actually decoded from frame 50 (2.00 s), uniformly scaled for visual context; quality gates used full-resolution original display measurements, not the preview JPEGs.

[Exact report, generation/encoder arguments, encoded SHA-256 witnesses and timing/RSS records](av1-retention-native25-q385-dark-gradient.json). See [previous Q38.5 proof](av1-retention-native-mp4-h264-25fps-q385.md) and [one-metric-worker equality study](av1-retention-native-mp4-h264-25fps-q385-workers.md). Continue to reject unsupported cadence/geometry/color and any candidate that fails a local metric, weak-frame, banding or size gate. A third controlled sample is not a global activation justification.

## Independent one-worker replay — memory benefit with narrow deadline margin

![Actual measured one-worker memory and latency margin](av1-retention-native25-q385-dark-gradient-workers.svg)

With the same source SHA-256, exact report path and encoder options, changing **only** the explicit existing `--metric-workers 1` report option reproduced all **34/34 report fields** other than the worker setting and two encode durations exactly (including all quality, packet/file size, sample and identity fields). Overall largest local child peak RSS fell **523,100→381,064 KiB (−27.15%)**; metric-only child peak **523,100→364,176 KiB (−30.38%)**. End-to-end elapsed increased **146.547→201.854 s (+37.74%)**. The slowest one-worker metric took 51.791 s against its unchanged 55 s timeout; total remaining margin was only **8.146 s** against 210 s. Both reports passed strict quality and size; this is conditional lower-memory evidence, not a reason to select one worker automatically or relax deadlines. Production headroom/whole-container memory and long video quality remain unverified. [Exact one-worker measurements and report-field equality](av1-retention-native25-q385-dark-gradient-workers.json).
