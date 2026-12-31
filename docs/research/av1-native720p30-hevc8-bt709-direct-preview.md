# Native HEVC8 720p30 complete BT.709 direct preview

![Measured exact BT.709 direct-path comparison](av1-native720p30-hevc8-bt709-direct-preview.svg)

**Report-only exact path improvement.** Existing native HEVC8 1280×720 integer30 direct route used sources with absent color tags. This independently measures *all three* explicit BT.709 tags (color space, transfer and primaries) with square pixels, progressive, tv range, left chroma, zero origin and no attached picture. Two synthetic 60-second HEVC8 sources, six four-second windows. Source generation applied `setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709` and explicit x265 parameters/flags, verifying actual FFprobe source metadata. An earlier fixture with only output flags exposed missing primary/transfer and was rejected before any comparison; no claim from that fixture. Both sources use independent neutral patterns (motion contrast .91 brightness −.01 and distinct testsrc contrast .72 brightness −.04 plus noise seed89117). Actual bounded P9/Q38/T4 fixed proposal and x265 CRF26/fast/LA14/FT2, GOP120, cap720 Lanczos+hqdn3d. No CRF28 direct route.

| Family/seek | Staged quick s | Direct quick s | Faster | Staged full s | Direct full s | Faster | All parity |
|---|---:|---:|---:|---:|---:|---:|---|
| motion 9s | 15.453 | 13.062 | 15.48% | 27.297 | 24.609 | 9.85% | exact |
| motion 30s | 15.474 | 13.528 | 12.58% | 27.281 | 25.248 | 7.45% | exact |
| motion 51s | 15.428 | 14.262 | 7.56% | 27.224 | 26.722 | 1.84% | exact |
| distinct 9s | 11.562 | 8.642 | 25.25% | 23.376 | 19.832 | 15.16% | exact |
| distinct 30s | 11.476 | 8.010 | 30.20% | 23.162 | 19.019 | 17.89% | exact |
| distinct 51s | 11.667 | 8.186 | 29.84% | 23.368 | 19.284 | 17.48% | exact |

All six windows matched both encoded codecs' bytes and packet signatures, 120 normalized PTS, paired PSNR and full metric row hashes, plus complete output stream metadata. Quick lab path 7.56–30.20% faster; full 1.84–17.89% faster. Full lab metric evaluation is path parity, **not** a quality pass vs x265 or full-video fidelity guarantee. Actual preview may stop early; no loosened gates or new memory-floor assumption.

Permit only the existing exact native720p30 HEVC8 CRF26-reference direct route when the raw color triple is either entirely absent (prior measured policy) or exactly BT.709 for all three. Partial/mixed/contradictory tags retain staging; nonzero origin, non-integer cadence, unverified source/seek witness, other recipes, CRF28 alternate reference and other stage families retain their prior behavior. The same guard applies to the decoded witness and selected source. No production/default/settings/deploy changes.

[Raw six measured rows including actual source and output tags](av1-native720p30-hevc8-bt709-direct-preview.jsonl).
