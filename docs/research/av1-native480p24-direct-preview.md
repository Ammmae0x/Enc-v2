# Direct native 480p24 HEVC10 preview

![Measured direct-seek preview timings versus FFV1 staging](../images/av1-native480p24-direct-preview.svg)

Two neutral source families, independently derived at 854×480 HEVC10/24fps (45s and 60s), were tested at two four-second windows each. FFmpeg 8.1/SVT4.3, two CPU cores, encoder and decoder threads 2, identical filter chain (720p ceiling, hqdn3d), 10-bit, GOP96. Compared x265 effective CRF26/LA14 and report-only AV1 P9/Q36/LP1/LA8/H4/T4. For staged path, lossless FFV1 extraction and decoded timestamp witness precede both encodes. Direct path instead uses a bounded source seek and independent decoded source timestamp witness.

| Source / seek | Staged pair wall time | Direct pair wall time | Reduction | x265 peak KiB staged→direct | AV1 peak KiB staged→direct |
|---|---:|---:|---:|---:|---:|
| A · 6s | 7.633s | 4.667s | 38.9% | 222980→226692 | 146896→150560 |
| A · 22s | 6.964s | 4.153s | 40.4% | 224380→227788 | 146172→150112 |
| B · 9s | 7.555s | 4.764s | 37.0% | 225792→228940 | 147020→151496 |
| B · 30s | 7.330s | 4.518s | 38.4% | 226244→228488 | 145632→152132 |

Pair wall time includes the source and output timestamp witness, extraction if staged, and both encodes; it does not include quality analysis. All eight codec/window comparisons had identical video packet hashes, output bytes and exact aligned 96 decoded PTS. At the first window of both families, shared PSNR files and individual full per-frame VMAF/SSIM/PSNR JSON frame hashes were identical between the two source paths. Peak FFmpeg encoder RSS rose modestly (up to 6,500 KiB), not a total cgroup measurement. The direct scouts retain the same existing memory admission and source identity checks.

This evidence supports only the existing report-only preview shortcut for exact native 854×480 progressive square-pixel HEVC10 at integer 24fps, with source duration ≥45 seconds and zero origin, independently decoded cadence and direct seek witness. A failed/ambiguous witness still falls back to lossless staging. No live AV1 preset or source eligibility for production encoding changes. In fact, the tested P9/Q36/T4 candidate exceeded x265 size in all four windows; refer to [whole-clip quality tradeoffs](av1-native480p24-hevc10-tradeoffs.md) for the wider AV1 sweep.

