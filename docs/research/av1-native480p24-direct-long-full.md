# Native 854×480 H2648 integer24 — direct long full preview

![Measured direct versus staged long full preview](av1-native480p24-direct-long-full.svg)

**Decision:** enable direct seek specifically for the exact already-measured long native H2648 480p24 full preview proposal (P7/Q32.5/T1/QPC2). Existing source metadata, duration≥600, zero-origin, selected raw cadence, memory, PTS, and full-quality checks remain mandatory. All other H264 full modes and failed direct witnesses retain the lossless stage. No production activation.

## Reproduction
Two neutral 600-second native 854×480p24 H2648 progressive square-pixel sources, one testsrc2 motion and one testsrc with contrast .72/brightness −.04 at t=120–470 and temporal uniform noise alls4 seed93287. H264 ultrafast CRF20 GOP96, tv range and left chroma. Independent one-second synthetic fixture with same source settings verified FFprobe raw H264/yuv420p, 854×480, progressive 1:1, tv/left, exact avg/nominal24/1, attached_pic0, no color space/primaries/transfer tags, format start_time0.000000. Three windows 90/300/510s per long source. x265 CRF26 fast pools2/frame-threads1/rc-lookahead14 and bounded SVT P7/Q32.5/T1/QPC2 LP1/H4/LA8/filter_threads1. FFV1 8-bit stage vs direct local seek; both routes apply the same Lanczos/denoise and 10-bit outputs.

Wall includes source extraction where applicable, source and output PTS/packet witnesses, both encodes, paired PSNR and sequential full VMAF/float SSIM/PSNR evaluation. Laboratory wall includes packet fingerprint overhead; this is not a live Railway end-to-end estimate. RSS is a local FFmpeg process peak.

| Family | Offset (s) | Staged wall (s) | Direct wall (s) | Faster | Max encoder RSS staged/direct (KiB) | Exact bytes/packets/PTS/PSNR/full metrics |
|---|---:|---:|---:|---:|---|---|
| motion | 90 | 12.778 | 11.400 | 10.78% | 218,616 / 223,216 | yes |
| motion | 300 | 12.365 | 11.395 | 7.84% | 217,788 / 221,784 | yes |
| motion | 510 | 12.379 | 11.095 | 10.38% | 219,352 / 222,816 | yes |
| distinct | 90 | 11.120 | 8.773 | 21.10% | 216,656 / 220,044 | yes |
| distinct | 300 | 10.429 | 8.874 | 14.91% | 216,544 / 219,540 | yes |
| distinct | 510 | 10.567 | 8.710 | 17.57% | 217,828 / 220,560 | yes |

Every source/output has exactly 96 normalized decoded PTS. Both video file sizes and packet signatures match per pair. Exact paired PSNR row hashes and full VMAF/SSIM/Y/Cb/Cr row hashes match. All six windows are 7.84–21.10% faster locally. Controlled real preview entrypoint confirms the full direct route passes the exact source offset to shared/full metrics; failed source witness falls back to FFV1; quick mode remains P9/Q42. No quality decision changes.

[Six exact measured rows](av1-native480p24-direct-long-full.jsonl).
