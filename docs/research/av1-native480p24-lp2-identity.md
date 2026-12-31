# Native 480p24 LP2 experiment — exact output, resource trade-off

![Measured LP1 and LP2 wall, RSS, CPU](av1-native480p24-lp2-identity.svg)

**Decision: retain LP1.** This narrowly scoped offline experiment does not support expanding LP2 to native 480p24 or changing the production governor.

## Raw measurements

| Source | LP | Wall (s) | Peak RSS (KiB) | CPU (s) | Bytes | Exact to LP1 |
|---|---:|---:|---:|---:|---:|---|
| distinct | 1 | 18.769 | 177,836 | 21.041 | 389,280 | yes |
| distinct | 2 | 18.750 | 202,556 | 29.191 | 389,280 | yes |
| distinct | 2 | 18.773 | 203,876 | 29.422 | 389,280 | yes |
| distinct | 1 | 18.486 | 177,276 | 20.822 | 389,280 | yes |
| motion | 1 | 40.848 | 178,540 | 43.377 | 8,808,404 | yes |
| motion | 2 | 38.941 | 205,724 | 61.231 | 8,808,404 | yes |

Distinct interleaved LP1/LP2/LP2/LP1 medians: 18.6275 → 18.7615 s (+0.72% time), 177,556 → 203,216 KiB (+14.45% RSS), 20.9315 → 29.3065 CPU s (+40.01%). Motion single pair: 40.848 → 38.941 s (4.67% faster), 178,540 → 205,724 KiB (+15.23% RSS), 43.377 → 61.231 CPU s (+41.16%). Motion is unreplicated. Exact packet/stream/decoded-frame fingerprints and normalized PTS were verified at all 1,440 frames; file bytes count is identical. Output identity is relative to LP1, not a new comparison against x265.

## Reproduction
Neutral 60s native 854×480 progressive, integer 24fps, SAR 1:1. Motion testsrc2; distinct testsrc with eq contrast=.74 brightness=-.035 enabled 11–44s and temporal uniform noise alls4 seed75821. Source encoded H264 ultrafast CRF20 GOP96 threads2 yuv420p. FFmpeg 8.1, Lanczos cap720 + hqdn3d=1.2:1.2:4:4, yuv420p10le, SVT preset7 CRF32.5 T1/QPC2/H4/LA8, bounded filter_threads1. LP2 explicitly overridden **offline only**. Allocator environment MALLOC_ARENA_MAX=2, MALLOC_TRIM_THRESHOLD_=131072, MALLOC_MMAP_THRESHOLD_=131072. RSS is wait4 process peak in KiB, not total cgroup usage.

[Six raw measured rows](av1-native480p24-lp2-identity.jsonl).
