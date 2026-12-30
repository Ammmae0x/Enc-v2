# P7 480p: LP1 remains the better proven allocation

![Measured LP1 vs LP2: same bitstream, more resource cost](../images/av1-native480p24-p7-lp.svg)

This follows [the governed P7 native-480p proposal](av1-native480p24-p7-governed.md). Only LP (logical processors) changes in the identical SVT P7/Q32.5/Tune1/QPC2/LA8/H4 recipe. Decoder and encoder threads 2; filter threads 1. Two-core affinity, same pinned FFmpeg/SVT, same allocator settings. Source A and B are the same neutral full clips in the linked report, which share slow-motion material.

| Fixture / repetitions | LP1 wall / LP2 wall | LP2 change | LP1 / LP2 peak RSS | LP1 / LP2 CPU |
|---|---:|---:|---:|---:|
| A 24s (two alternating pairs, medians) | 10.8445 / 11.333s | +4.50% (slower) | 185,242 / 210,910 KiB (+13.86%) | 12.316 / 17.635s (+43.19%) |
| B 60s (one sequential pair) | 28.580 / 28.087s | −1.72% (faster) | 187,240 / 214,512 KiB (+14.57%) | 32.497 / 44.066s (+35.60%) |

All six encodes matched their family's exact video packet hash, size and decoded normalized PTS:
- A: 1,216,163 bytes, 576 frames, packet SHA-256 `5c1c74a2d79f87c7c9b99dd267ed19f6cfb2c528a247c33dbfa2fdd1f8ee11dd`.
- B: 3,172,821 bytes, 1,440 frames, packet SHA-256 `cc4868229030fbe4bf9530292d1e4f4abcb3c5932d560616e939b1dbceb9df8d`.

The same bitstreams preserve the already measured decoded quality on these fixtures. But the extra allocation does not establish a reliable speed gain: repeated A was slower and the single B result is too small to separate from runtime variation. LP2 uses roughly 25–27 MiB additional process peak and more CPU. **Retain LP1** for this report-only P7 proposal and its existing raw-memory admission floor. The earlier P9 LP2 result must not be generalized to P7. No live setting or deployment change.
