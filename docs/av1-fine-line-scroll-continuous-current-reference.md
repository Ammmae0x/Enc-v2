# Continuous fine-line retention: observed reference settings and 25fps

![Continuous fine-line source and measured results](assets/av1-fine-line-continuous-current-reference.svg)

The earlier [four-second fine-line frontier](av1-fine-line-scroll-retention-frontier.md) rejected Q40 on size while Q43.75 passed that window. This follow-up uses **continuous 12-second encodes** and validates the three adjacent four-second windows of each continuous output, not separately encoded samples. It also rechecks today's observed reference settings and adds an explicitly qualified 25fps lab cadence.

At 07:16:40 UTC on 2027-01-01, the production 25fps job actually ran libx265 fast CRF26, LA14, pools2, frame-threads1, filter-threads2, 4-second GOP (G100), 720p 10-bit Lanczos + hqdn3d=1.2:1.2:4:4. It selected x265 via the source-rate fallback, despite the AV1 trial preset name. No production footage was accessed for this study.

Three video-only local two-core runs on the synthetic fine-line scrolling source used AV1 900p P4 Q43.75 (LP1, LA8, hierarchy4, tune1, QPC3, luminance-QP-bias10), comparing to x265 720p. The current reference is adapted only by cadence/GOP to the 30fps fixture; the independent 25fps variant matches the observed 4-second GOP exactly. No speed or memory guarantee is inferred.

| Source / reference | Frames | Reference bytes | AV1 bytes | Smaller | Mean Δ VMAF 0 / 1 | Strict windows |
|---|---:|---:|---:|---:|---:|---|
| 30fps / Q28 LA12 | 360 | 417,164 | 375,206 | 10.06% | +12.413 / +14.416 | 3/3 |
| 30fps / Q26 LA14 | 360 | 538,155 | 375,206 | 30.28% | +10.711 / +12.464 | 3/3 |
| 25fps / Q26 LA14 | 300 | 477,357 | 336,002 | 29.61% | +10.649 / +12.136 | 3/3 |

All nine adjacent windows passed the original quality and size predicates: zero weak frames in both VMAF models, zero negative one-second windows for all six local metrics, no positive FR CAMBI regression. Full source/stage pixel hashes and normalized PTS across original, lossless stage, reference, and candidate matched in every frame. The 30fps source decoded witness was identical in both reference runs even though the container hashes differed. The identical AV1 file length alone is not a packet-identity proof.

| Source / reference | Reference seconds | AV1 seconds | Peak reference / AV1 / metric child RSS (KiB) |
|---|---:|---:|---:|
| 30fps / Q28 LA12 | 21.344 | 71.017 | 350,536 / 455,440 / 551,440 |
| 30fps / Q26 LA14 | 22.835 | 81.459 | 366,968 / 455,328 / 546,160 |
| 25fps / Q26 LA14 | 21.749 | 70.830 | 365,468 / 455,932 / 521,284 |

The candidate is slower on this two-core lab. RSS is per individual child, not Railway service cgroup or combined process memory. The original report-only floor and runtime deadlines remain unchanged; continuous experiments used separate offline extended command deadlines.

## Reproducible scope and limits

- Source recipes match the earlier [fine-line generator](av1-fine-line-scroll-retention-frontier.md); the 25fps variant changes both lavfi rates to 25 and source GOP/keyint-min to 100. The measured 30fps source witness is `25a2dc4addd593804d31d6e33a9891ea207f7ace015ff7440d9ba4131a71b8a1` (360 frames); 25fps witness `49e5cf0433e0e1ae30ecf6c397cdaea58db2e66d5e0c0009d4934ba0931ed4b4` (300 frames). The image in the chart is a regenerated six-second still from the exact 25fps source, verified against that full decoded witness.
- The local 25fps experiment adapted only fixed integer-cadence/frame-count expectations (100-frame windows, 300-frame continuous witness, 1/25 PTS cadence). Exact stage pixels, normalized output clocks, local quality windows, both VMAF models, chroma, SSIM, and FR CAMBI checks were not weakened. This is not a change to production eligibility or production nonzero-offset probing.
- Source-specific synthetic evidence only. Do not enable AV1 globally or change admission based on these results. A range of independent source families, real lawful authorized footage, independent nonzero-offset validation and deployed memory eligibility still matter.

[Raw measured proof records](av1-fine-line-scroll-continuous-current-reference.json).


## Independent seek and stage proof at 25fps

![Exact 25fps source window witnesses](assets/av1-fine-line-25fps-offset-witness.svg)

With the same verified 300-frame source (SHA-256 decoded witness above), a separate stage-only offline test retained the original four-second tool deadlines. Explicit 25fps lab adaptation allowed the direct witness selector to access integer 25fps while preserving exact frame count, origin, matching framehash and 1/25 normalized PTS requirements.

| Window start (s) | Frames verified against full source slice | Result |
|---:|---:|---|
| 0 | 100 | Pass |
| 1 | 100 | Pass |
| 3 | 100 | Pass |
| 4 | 100 | Pass |
| 5 | 100 | Pass |
| 7 | 100 | Pass |
| 8 | 100 | Pass |
| 9 | — | Rejected (only three seconds remain) |

The seven valid windows include four non-keyframe starts (GOP 100); all 700 examined source and stage frame hashes matched their specific full-source slices, not merely each other. The final incomplete window was refused during witness verification. All workspaces cleaned. Per-tool peak RSS in valid stage-only calls was at most 155,100 KiB (not a service cgroup measurement). The raw proof includes each invocation. This adds one source-specific witness data point; it does not activate an encoder or modify runtime admission. The support for explicitly opted-in 25fps reporting remains future engineering, with independent holdout validation.
