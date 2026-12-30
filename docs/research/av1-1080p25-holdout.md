# 1080p25 AV1 source holdout against effective x265

![Measured three-way encoding performance and quality gate for 25 fps](../images/av1-1080p25-holdout.svg)

## What was measured

A new, independently generated 30-second neutral H.264 8-bit 1920×1080 25 fps
source, downscaled to 720p. All 750 decoded output presentation timestamps
matched the source for each encoder. Runs were local, pinned FFmpeg 8.1 /
SVT-AV1 4.3, two CPU affinity, two decode/filter threads, and the same
scale/denoise filter. The baseline matches the effective CRF26 x265 recipe
observed on Railway, with an equivalent four-second GOP (100 frames at 25 fps);
it is **not** a measurement on Railway or the user's media.

Source SHA-256: `d4ae077db6d92ee9c362b2a63b07ce84b5a07fda074e64ec577b717b4a4e1a77`.

| Recipe | Encode s | Peak FFmpeg RSS (KiB) | Video bytes | Mean VMAF | SSIM | Cr PSNR (dB) | Paired VMAF loss >2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265-effective-CRF26 | 46.316 | 384148 | 4247520 | 94.423848 | 0.998657 | 41.368471 | reference |
| P8q43-H4-tune5 | 25.530 | 292344 | 2419206 | 95.302140 | 0.997556 | 39.080433 | 56/750 |
| P9q38-H4-tune4 | 24.028 | 277284 | 3182067 | 93.980913 | 0.998537 | 39.433111 | 172/750 |

AV1 P8 Q43 (tune 5) was 44.9% faster,
43.0% smaller, and used 23.9%
less peak process RSS, with higher mean VMAF, but all three PSNR components and
SSIM decreased and 56 frames were weaker by more than 2 VMAF.
P9 Q38 (tune 4) was 48.1% faster,
25.1% smaller and used 27.8%
less peak process RSS, but average VMAF decreased and 172 frames had paired loss >2.

**Decision: reject both candidates for broader production eligibility.**
The quality gate remains unchanged; x265 is still the fallback. One
independent synthetic test is not a population-wide quality guarantee.
The original run's one-second aggregation helper retained 30-frame windows
from a former 30fps fixture (1.2s here); those window aggregates are
intentionally excluded. The frame-level means, paired loss counts and
timestamps above are unaffected.

## Reproduction recipe

Common video filter:
`scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4`
with yuv420p10le, 2 decoder/filter threads, and GOP 100. Source fixture was
`testsrc2=s=1920x1080:r=25:d=30` with a middle low-contrast segment and
seeded noise (82731), H.264 veryfast CRF18. The x265 reference was fast CRF26
with `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`.
AV1 used LP1, lookahead 8, hierarchical levels 4, preset/CRF/tune as listed.
All frames were evaluated against the identical filtered source with
libvmaf, PSNR Y/Cb/Cr and floating-point SSIM.

Follow-up: [Q35 targeted size-budget experiment with matched metrics and chart](av1-1080p25-q35-budget.md).
