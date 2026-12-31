# AV1 quality-first HD sample staging: exact reference parity

![Measured proof and cost of one-stage vs dual-stage reference preparation](av1-quality-first-single-stage-proof.svg)

Earlier two-stage tests measured a quality/size improvement in 1080p H.264 pan and grid samples, but total preview time exceeded its 120 s deadline. Replacing a separately encoded and verified filtered lossless stage with one verified scale-only stage might reduce duplicated work without changing fidelity evidence. This experiment tests that **before** changing the runtime: 2 neutral H.264 8-bit sources, 120 frames each, 1280×720 10-bit output, x265 CRF26 with exact settings and filter order, independent SHA-256 frame and PTS witness.

The separate stage and reference route first matched x265 packet signatures, output bytes and decoded frame hashes. A stricter inline-hash variant then hashes the direct filtered source and the exact pixels supplied to x265 in the same encoding operation. A combined stage then produces the original and standard-filter witnesses in one input decode; all 120 original and filtered frame hashes must equal independently measured witnesses. The full raw-frame comparison is required; mean similarity or a shared file name is not enough. No new production route is enabled.

| Fixture | Inline input witness | Output packet & decoded frame witness | Bytes | Dual path | Single path | Saved | Dual→single encode peak |
|---|---|---|---:|---:|---:|---:|---:|
| grid | True | True | 613,290 | 34.084s | 28.918s | +5.166s | 355.0→394.9 MiB |
| pan | True | True | 806,179 | 38.300s | 33.039s | +5.261s | 356.9→393.3 MiB |

The timed cost includes both old stages and verification versus one combined stage and verification, plus the actual x265 encode in each route. It excludes AV1 encode, scout/full metrics and orchestration. The newly added inline hashing is included in the single encode. Its independently produced filtered-source hash is included in the combined stage. Actual end-to-end deadline and full fidelity/size checks remain mandatory; no new gate, budget increase, or production changes.

[Exact raw parity rows, packet and timing evidence](av1-quality-first-single-stage-proof.json). FFmpeg 8.1.3 pinned, two local lab cores.

## Interpretation and next gate

The combined route saves 5.166 s (15.2%) and 5.261 s (13.7%) in the two reference paths while preserving both input witness sets and exact coded output. Three comparable samples would project roughly 15–16 s less work, but this is not measured full-preview time. Peak x265 process RSS rises by roughly 36–40 MiB and must therefore remain subject to the existing headroom checks. Stage process peak is 197.2/191.2 MiB for grid/pan; these are process peaks, not total cgroup usage. Next, repeat the complete three-window quality+size comparisons on the exact previous independent HD fixtures and require identical AV1 and x265 packets, all five metric values and local gates under the existing 120 s deadline. Reject any mismatch, insufficient headroom or deadline miss.
