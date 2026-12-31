# Direct source instead of FFV1 for native HEVC8 720p30 AV1 preview

![Measured six quick and full-preview comparisons](av1-native720p30-hevc8-direct-preview.svg)

**Report-only exact optimization; no production admission or codec switch.** Two synthetic 60 s HEVC8 1280×720 square-pixel integer30 sources, three four-second windows each (9/30/51). Match the actual bounded quick/full proposal P9 CRF38 Tune4 LP1/H4/LA8, x265 fast CRF26 LA14 FT2, cap720 Lanczos + hqdn3d, YUV420P10LE output, GOP120. In all six windows x265 **and** AV1 bytes, packet fingerprints, 120 normalized PTS, paired PSNR stats and full all-frame metric rows are identical between staged and direct paths. Every quick and full laboratory wall time improves. This is path equivalence, not evidence that AV1 beats x265 on the whole source. Source generation used libx265 ultrafast CRF20 on independent testsrc2 motion and testsrc distinct (contrast 0.72, brightness −0.04, t=12–47, noise seed71083), native yuv420p, square, GOP120, tv/left. Independent matching generated source probe verified [the exact metadata](av1-native720p30-hevc8-direct-preview-metadata.json); code checks the actual source and decoded window witness before direct use.

| Family/offset | FFV1 quick (s) | Direct quick (s) | Faster | FFV1 full (s) | Direct full (s) | Faster | Exact |
|---|---:|---:|---:|---:|---:|---:|---|
| motion 9s | 15.335 | 14.062 | 8.30% | 27.256 | 26.326 | 3.41% | yes |
| motion 30s | 15.656 | 13.904 | 11.19% | 27.642 | 25.728 | 6.92% | yes |
| motion 51s | 15.608 | 14.205 | 8.99% | 28.145 | 26.425 | 6.11% | yes |
| distinct 9s | 12.019 | 8.078 | 32.79% | 24.183 | 18.995 | 21.45% | yes |
| distinct 30s | 12.124 | 8.583 | 29.20% | 24.423 | 19.854 | 18.71% | yes |
| distinct 51s | 12.449 | 8.719 | 29.97% | 24.608 | 20.095 | 18.34% | yes |

FFV1 path includes the lossless trim. Direct path independently seeks the native file and verifies all 120 matching timestamps. Quick wall includes witnesses, both encodes, packet signatures and paired PSNR; full additionally evaluates independent full VMAF/float SSIM/PSNR Y/Cb/Cr for both outputs. Actual preview retains the early rejection path; it may skip metrics on a size or speed loss. Local encode-process peak RSS rose modestly: x265 ~2.4–3%, AV1 ~3.5–4.1%; no Railway memory or foreground throughput claim. No resource floor changed.

Scope only verified progressive square 1280×720 HEVC8, integer30 raw + top cadence, one non-attached selected stream, tv range/left chroma and absent unmeasured color tags, zero video/container origin, exact P9/Q38/T4 implicit QPC proposal. Other recipes and metadata retain staging. A failed direct seek witness falls back to FFV1 before comparison, and all existing size, speed, resource, exact timestamp and quality gates remain.

[Raw six measured rows](av1-native720p30-hevc8-direct-preview.jsonl).
