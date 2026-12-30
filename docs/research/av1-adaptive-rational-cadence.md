# Exact fractional cadence in adaptive AV1 previews

![Measured default and corrected fractional-frame clocks](../images/av1-adaptive-rational-cadence.svg)

Common NTSC-derived rates must not be rounded to a nominal integer when
checking sample timestamps. The report-only preview now recognizes
24000/1001, 30000/1001 and 60000/1001 only when average and nominal
source metadata agree with the exact ratio. A rounded FPS label alone
is insufficient. Decoded sample PTS still have to match the exact clock
(to the bounded 1 ms representation error) and match between source,
reference, and candidate **exactly**.

## Actual measured clock witness

Real pinned FFmpeg 8.1 / SVT 4.3 on 640×360 neutral four-second samples,
H.264 input, both x265 and SVT outputs:

| Exact source rate | Decoded sample frames | Max source/output delta before | Max delta with source timebase |
| --- | ---: | ---: | ---: |
| 24000/1001 | 96 | 0 ms | 0 ms |
| 30000/1001 | 120 | 0 ms | 0 ms |
| 60000/1001 | 240 | 1 ms | 0 ms |

The observed source and output clocks individually stayed within 0.5 ms
of the ideal rational clock, but default encoded samples at 60000/1001
could still disagree with each other by one millisecond of container
rounding. For the disposable rational-rate encodes, `-fps_mode passthrough`
and `-enc_time_base demux` preserve the clock. Integer-rate recipes remain
unchanged. The bounded shared PSNR scout successfully evaluated all three
exact-clock pairs and rejected each due measured fidelity loss.

Additionally, real 30000/1001 prefiltered HD samples were verified:
- 1920×1080 → 1280×720: all 120 decoded PTS exact, SAR 1:1 across source/reference/candidate.
- 1080×1920 → 406×720: all 120 decoded PTS exact, SAR 405:406 across all three,
  retaining 9:16 display aspect.

The HD shared PSNR scout rejected the landscape candidate for chroma loss.
The portrait sample was not rejected by the cheap scout, but requires
full quality evidence; a non-rejection is never admission. A third, whole
29.97 FPS portrait preview with actual extraction, encodes and witnesses
rejected the first sample on size (x265 170430 bytes, AV1 174475 bytes,
8.336s total). The local whole-preview harness simulated headroom/preflight
and supplied known source metadata; the production guard remains in place.
These are
local neutral generated samples with real FFmpeg and shared metric
evaluation, not Railway or user media. Production default/preset,
memory floors and actual AV1 eligibility remain unchanged.
