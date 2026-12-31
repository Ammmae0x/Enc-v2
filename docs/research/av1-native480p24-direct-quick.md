# Native 854×480 H2648 integer24 — direct quick preview

![Measured direct vs staged preview wall time](av1-native480p24-direct-quick.svg)

**Decision:** allow direct seeking only for the exact native 480p24 H2648 quick preview scope. Keep full preview staged and retain lossless fallback if seek witness fails. Report-only, no codec activation.

## Reproduction
Two 60-second neutral H2648 native 854×480p24 SAR1:1 progressive sources: motion testsrc2 and distinct testsrc with contrast .72/brightness −.04 enabled t=12–47 and temporal uniform noise alls4 seed56831. H264 ultrafast CRF20 GOP96, threads2. Windows starting 9, 30, 51 seconds. FFV1 8-bit stage vs direct local seek. Both use x265 CRF26 fast (pools2/frame-threads1/rc-lookahead14), and actual bounded SVT-AV1 quick P9/Q42 T4 LP1/H4/LA8/filter_threads1, Lanczos cap720 plus hqdn3d=1.2:1.2:4:4. Measured end-to-end wall includes extraction if used, source/output PTS witnesses, both encodes and paired PSNR. Process RSS is not total Railway memory.

| Source | Offset (s) | Staged wall (s) | Direct wall (s) | Faster | Max encode RSS staged/direct (KiB) | Exact bytes/packets/PTS/PSNR |
|---|---:|---:|---:|---:|---|---|
| motion | 9 | 6.827 | 5.695 | 16.58% | 217,712 / 221,800 | yes |
| motion | 30 | 6.518 | 5.661 | 13.14% | 218,752 / 222,780 | yes |
| motion | 51 | 6.591 | 5.763 | 12.56% | 217,900 / 222,860 | yes |
| distinct | 9 | 5.146 | 3.548 | 31.05% | 216,684 / 221,892 | yes |
| distinct | 30 | 5.011 | 3.544 | 29.28% | 215,672 / 219,060 | yes |
| distinct | 51 | 4.989 | 3.906 | 21.72% | 216,176 / 219,916 | yes |

Each source/output has exactly 96 normalized decoded PTS. Both video file sizes and packet signatures match per pair; paired PSNR statistics hashes/counts identical. Direct path is 12.56–31.05% faster on all six windows, with a small 3–5 MiB increase in max process encode RSS. The existing 512 MiB minimum admission and per-window witness remain in force. No relaxed quality gate.

The real controlled preview entrypoint preserves P9/Q42 for quick mode: direct when exact source metadata/zero-origin/duration≥45 and decoded witness prove it, staged on failed seek, staged for full mode. Native HEVC10 480p24 P7/Q32.5 remains separate; long H2648 full preview keeps its existing measured proposal.

[Six measured rows](av1-native480p24-direct-quick.jsonl).
