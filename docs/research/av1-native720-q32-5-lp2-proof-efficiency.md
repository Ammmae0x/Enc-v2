# AV1 P2/Q32.5: identical LP2 packets and expensive full proof

![Measured encoder and proof costs](av1-native720-q32-5-lp2-proof-efficiency.svg)

All measurements use the identical neutral 48s native 720p60 H.264 BT.709 gradient/grid/noise source and fixed x265 CRF26 reference. LP2 lab overrides do not change the runtime governor. The local allocator settings match the tested deployment configuration, but local process peaks are not the Railway container memory.

| Offset | LP1 mean | LP2 mean | Change | LP1/LP2 peak KiB | Output/cadence/pixel identity |
|---:|---:|---:|---:|---|---|
| 24s | 103.5875s | 80.799s | 21.9993% faster | 230,016/278,160 | Exact, 154,016 bytes |
| 40s | 93.6950s | 80.878s | 13.6795% faster | 225,280/270,092 | Exact, 112,666 bytes |

Actual preview path on source A: both LP1 and LP2 finished encoding all three matching byte-size windows and completed 2/3 full proofs. LP2 reduced candidate encode time from 304.160 to 249.708 seconds (54.452s), but the third original-scale proof was canceled at 540s. The existing 120s sample and 540s overall guards remain unchanged. The LP2 lab used a simulated 640 MiB candidate floor and an 800 MiB available-memory adapter, not production admission.

| Target | Sequential proof | Shared-source graph | Change | Peak sequential/shared KiB | Exact all-frame metrics |
|---|---:|---:|---:|---|---|
| filtered | 32.420s | 37.961s | 17.0913% slower | 286,124/325,296 | Same per-frame JSON SHA-256 |
| original | 41.679s | 45.787s | 9.8563% slower | 297,836/339,684 | Same per-frame JSON SHA-256 |

The shared graph (two simultaneous libvmaf instances, one thread each) was rejected: exact 240-frame metrics but worse time and RAM in both filtered and original+FR CAMBI domains. LP2 has local encode savings but the full preview remains inconclusive and independent source B already failed fidelity. Do not activate or widen the candidate.

[Exact local evidence](av1-native720-q32-5-lp2-proof-efficiency.json).
