# SVT-AV1: account for the quality grid

![Measured SVT quarter-step plateaus and illustrative target-size model](../images/av1-svt-crf-precision.svg)

## What was measured

A neutral 320×180, 2-second fixture (48 video packets per encode) was encoded with the pinned FFmpeg 8.1 / SVT-AV1 4.3 research build. Each requested value was passed as nested `crf` in the same SVT parameter position. The encoder log gives the effective BRC rate. Values within each row produced identical video packet hashes and identical file sizes.

| Requested CRF | Logged effective CRF | Output bytes | Packet hash prefix |
|---|---:|---:|---|
| 33, 33.1, 33.2 | 33.00 | 79,359 | 898e0cff6a25 |
| 33.25, 33.3, 33.4 | 33.25 | 78,555 | d3575ea7a1b4 |
| 33.5, 33.6, 33.7 | 33.50 | 78,167 | 427a86e18a0e |
| 33.75, 33.8, 33.9 | 33.75 | 78,087 | f9a4864dfd7e |
| 34 | 34.00 | 76,165 | f1b7c98058d0 |

The wrapper's separate `-crf` accepts integers in this build. The nested dictionary floors to the lower quarter step. Consequently, a nominal decimal displayed by the old sizing model may not be the rate the final encoder applies.

Reproduce the fixture with the matching build (repeat the second command for each requested rate, capturing stderr and hashing the demuxed video packets):

```sh
ffmpeg -f lavfi -i 'testsrc2=s=320x180:r=24:d=2' -an -c:v libx264 -threads 2 neutral.mkv
ffmpeg -threads 1 -i neutral.mkv -t 2 -an -c:v libsvtav1 -preset 9 \
  -svtav1-params 'crf=33.3:lp=1:lookahead=8:tune=4' \
  -pix_fmt yuv420p10le -threads 2 crf33.3.mkv
ffprobe -v error -select_streams v:0 -show_packets -show_data_hash sha256 \
  -show_entries packet=data_hash -of compact crf33.3.mkv
```

## Practical example (model, not a measured full output)

Using independent four-second nested AQ1 probes at CRF 28 (1,147,362 bytes) and CRF 38 (574,415 bytes), a log-linear model for an illustrative 800,000-byte video budget gives raw CRF 33.2121. The previous estimate rounded to 33.2 while predicting 800,000 bytes. But the wrapper would apply 34, and nested 33.2 actually applies 33.00. Selecting the next supported value toward the budget gives:

| Path | Chosen CRF | Predicted video bytes |
|---|---:|---:|
| Previous continuous model | 33.2 | 800,000 |
| Wrapper integer grid | 34 | 757,558 |
| Nested quarter grid | 33.25 | 797,905 |

These are model estimates from two probes, not promises of size, quality, or speed on unseen video. Audio and mux overhead are budgeted separately by Enc-v2. Explicit requested dictionary text remains untouched on read. Adaptive nested nudges stay within their configured maximum on the quarter grid.

No production preset, AV1 admission criteria, default codec, or deployment is changed. This corrects prediction and quality-control accounting only.
