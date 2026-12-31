# Native 854×480 HEVC8 integer24 — direct quick preview

![Measured six-window quick preview comparison](av1-native480p24-hevc8-direct-quick.svg)

**Decision:** enable direct seeking for this measured native HEVC8 quick-preview family only. Exact raw/top integer24 cadence, progressive square pixels, zero origin, duration≥45, decoded witness and headroom checks retained. HEVC8 full remains staged; failed direct witness falls back; HEVC10 P7/Q32.5 stays separate.

## Reproduction
Two 60s neutral native 854×480p24 HEVC 8-bit sources, testsrc2 motion and distinct testsrc contrast .72/brightness −.04 at 12–47s and noise alls4 seed29837. Source libx265 ultrafast CRF20 pools2/frame-threads1/lookahead8 GOP96 threads2, yuv420p. Independent short generator metadata check: HEVC 854×480 1:1 progressive yuv420p, nominal/avg24/1, zero origin. Six 4s windows at 9,30,51s. Same x265 CRF26 and actual bounded SVT quick P9/Q42 T4 LP1/H4/LA8/filter_threads1 in both routes. Lanczos cap720 + hqdn3d=1.2:1.2:4:4. Wall includes extraction where used, source/output PTS and packet signatures, both encodes and paired PSNR. Local process peak RSS not total cgroup memory.

| Family | Offset (s) | Staged wall (s) | Direct wall (s) | Faster | Max encoder RSS staged/direct (KiB) | Exact bytes/packets/PTS/PSNR |
|---|---:|---:|---:|---:|---|---|
| motion | 9 | 8.086 | 6.439 | 20.36% | 216,972 / 221,424 | yes |
| motion | 30 | 6.903 | 6.132 | 11.17% | 218,008 / 222,572 | yes |
| motion | 51 | 6.801 | 6.324 | 7.02% | 217,484 / 222,172 | yes |
| distinct | 9 | 5.103 | 3.504 | 31.34% | 217,552 / 221,640 | yes |
| distinct | 30 | 5.501 | 3.415 | 37.91% | 215,860 / 219,900 | yes |
| distinct | 51 | 5.160 | 3.603 | 30.18% | 215,804 / 220,376 | yes |

Both encoded video sizes, packet signatures, 96 normalized PTS and paired PSNR row hashes/counts exact across all six. Every direct path is 7.02–37.91% faster in laboratory wall (max encoder RSS +1.87–2.16%). Controlled actual entrypoint preserves P9/Q42, quick direct, failed witness fallback, and full staged. No production codec or deployment change.

[Exact six measured raw rows](av1-native480p24-hevc8-direct-quick.jsonl).
