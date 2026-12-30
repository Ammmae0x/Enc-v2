# 25fps temporal quality consistency: QP-scale compression

![Measured frame-phase fidelity distribution and size/speed trade-offs](../images/av1-25fps-phase-quality.svg)

In the [Q35 near-size rerun](av1-1080p25-q35-budget.md), 92 of 109 weak
frames occurred at odd decoded frame indices. Every fourth phase
(index modulo 4 = 0) had no weak frames. This is **observed periodicity**,
not a claim that the phase is an encoder temporal-layer identifier.

The SVT-AV1 upstream [parameter guide](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/master/Docs/Parameters.md)
describes QP-scale compression as narrowing the QP range over temporal
layers. This motivated testing QPC strength 2, then spending the available
byte headroom with Q33 to make a more comparable size test.

All three paired runs regenerated the deterministic 30-second neutral
1080p25 H.264 source pattern. Container SHA-256 values differ, while the
x265 reference packet signature `afe83b18c21f6b146019f844c2b86709607fb63a880dbcf713592f77d222a791`
and aggregate reference quality metrics are identical across all three.
Each candidate aligned exactly all 750 decoded PTS. This is a matched
experiment on one content pattern, **not** three independent holdouts.

| AV1 recipe | AV1 seconds / x265 seconds | Output bytes | Peak RSS KiB | Mean VMAF | Cr PSNR dB | Weak frames |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| P9q35-H4-tune4 | 24.529 / 46.055 | 4193666 | 277584 | 94.517688 | 40.305341 | 109/750 |
| P9q35-H4-tune4-QPC2 | 23.525 / 45.803 | 3554249 | 277748 | 94.217382 | 39.855502 | 138/750 |
| P9q33-H4-tune4-QPC2 | 24.019 / 45.054 | 4401049 | 277256 | 94.685897 | 40.521014 | 92/750 |

x265 output size was 4,247,520 bytes in each measured pair. QPC2 at Q35
uses fewer bytes but increases weak frames and worsens average fidelity.
Q33 QPC2 reduces the number of weak frames to 92, but the output is
3.6% larger than x265 and Cr PSNR remains lower. **No candidate qualifies.**
Do not change a production preset on this evidence.

The chart shows counts by index phase (denominators 188, 188, 187, 187)
and the complete measured speed/size and quality trade-off. The regression
criterion remains paired fidelity, not just average VMAF.
