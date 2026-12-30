# Direct source full-fidelity preview

![Measured full metric scout speed and exactness](../images/av1-direct-full-fidelity.svg)

The [native direct-seek preview](av1-direct-source-preview.md) originally
used a lossless staged clip for the full fidelity mode. Independent
full-metric experiments on the same measured family support seeking the
original in this mode too, without a second staging pass.

Pinned FFmpeg 8.1, two CPU affinity, effective CRF26 reference. Each probe
produces exactly 96 fully aligned decoded metric rows and computes VMAF,
float SSIM, PSNR Y, Cb and Cr without subsampling.

| Neutral source/codec | Staged metric seconds | Direct metric seconds | Peak RSS staged / direct (KiB) | Canonical per-frame metric JSON |
| --- | ---: | ---: | ---: | --- |
| A / x265 | 6.113 | 5.229 | 220072 / 241592 | exact |
| A / AV1 | 5.982 | 5.161 | 235720 / 247512 | exact |
| B / x265 | 6.016 | 5.192 | 226052 / 243864 | exact |
| B / AV1 | 5.883 | 5.079 | 216452 / 246996 | exact |

Canonical ordered frame JSON SHA-256:
- A x265: `f891817a72c17afaa864bc429b27adbd3b36ecd1d1b60c5cab9fd4f86e9592ef`
- A AV1: `0bf032e20a1bb3fe5d8235886d30f0f8c97aeb8f2b7fced2a1c0e60a504103e9`
- B x265: `d815ace72bfa9f8c10bc76053f9f281f91d7001af01af243786639c83fedb76f`
- B AV1: `171da774acdbc9a97b7e48d96487d9fc56f408b853d331744d6a0f4c50218001`

14% faster metric graph alone, with a modest increase in RSS and all
five metrics identical in all 384 compared frame rows. The same bounded
native scope and independent PTS witnesses are required. The full graph
uses a four-second source input seek only, never on the encoded input.
The existing 512 MiB raw memory floor, 25-second per-metric timeout,
strict full evidence criteria, and 120-second total deadline are unchanged.
Keep staged fallback on missing source witness. Local neutral tests
are not Railway container peak, nor proof that AV1 is suitable for every
video. No production source eligibility or defaults change.

Integrated local direct path with real encoder/metric tools and simulated
512 MiB raw headroom preserved the known full-sample decisions: offset 4s
`full_sample_passed` (zero weak frames), offset 37s `rejected` (Cr delta
−0.141002625 dB), with 96 matched PTS each. Full metric pair took 10.709s
and 10.259s respectively. No Railway validation implied.


See also: [paired full graph exactness and memory trade-off](av1-paired-full-graph-tradeoff.md).
