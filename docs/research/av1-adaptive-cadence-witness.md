# Adaptive AV1 preview: source cadence witness

[PR #964](https://github.com/Ammmae0x/Enc-v2/pull/964) fixes a source-sampling
edge case. The old FFV1 extraction could round irregular source presentation
timestamps onto a constant frame grid. That could conceal VFR before the
quality scout. The fix is report-only: it does not alter the active encoder.

![Measured before and after frame intervals showing false CFR and preserved VFR](../images/av1-adaptive-cadence-witness.svg)

**Actual local measurements**, not a production screenshot: synthetic
320×180, nominal 24 fps, 17 ms jitter on every fourth frame, pinned FFmpeg
8.1. The chart plots the first 12 of 95 measured frame gaps from the four-second
window beginning at 1 s. All 95 fixed-extraction gaps exactly match the
original source window. The old extraction produced only 41–42 ms gaps;
the original and fixed extraction contain 24–59 ms gaps.

| Frame gap | Before (ms) | Source = after (ms) |
|---:|---:|---:|
| 1 | 42 | 59 |
| 2 | 41 | 24 |
| 3 | 42 | 42 |
| 4 | 42 | 42 |
| 5 | 41 | 58 |
| 6 | 42 | 25 |
| 7 | 42 | 42 |
| 8 | 41 | 41 |
| 9 | 42 | 59 |
| 10 | 42 | 25 |
| 11 | 41 | 41 |
| 12 | 42 | 42 |

The source sample now explicitly uses `-fps_mode passthrough` and
`-enc_time_base demux`. The existing decoded timestamp witness rejects the
irregular samples instead of accidentally accepting a rounded CFR sequence.
Independent local fixtures at 24, 30 and 60 fps accepted real CFR and rejected
7 ms jitter at each nominal rate. The regression suite covers these six
cases. No real user's video was used; no production codec was switched.

See also: [exact 23.976 / 29.97 / 59.94 FPS cadence proof](av1-adaptive-rational-cadence.md).
