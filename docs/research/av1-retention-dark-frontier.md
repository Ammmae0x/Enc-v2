# Original-display AV1: low-light retention frontier

**Report only, no default change.** Two independently generated 1080p30 limited-range BT.709 H.264 synthetic 12-second clips, with four-second windows at offset 4s (120 aligned frames each). Fixtures differ in color, gradient direction, grid, noise and seed. This is not a natural-content dataset or full-video guarantee.

![Measured comparisons](av1-retention-dark-frontier.svg)

## Same-source paired results

| Fixture | Candidate | x265 bytes | AV1 bytes | Size saved | VMAF v0 / v1 Δ | Weak frames v0+v1 | Regressing metric-windows | Result |
|:--|:--|--:|--:|--:|--:|--:|--:|:--|
| A | P4 Q43.75 default TF | 24,752 | 13,034 | 47.34% | -0.341 / +0.352 | 1 | 8 | REJECT |
| A | P4 Q40 TF0 | 24,752 | 15,401 | 37.78% | -0.360 / +0.745 | 0 | 4 | REJECT |
| A | P4 Q40 default TF | 24,752 | 15,747 | 36.38% | +0.918 / +1.778 | 0 | 0 | PASS |
| B | P4 Q40 default TF | 24,156 | 21,488 | 11.04% | +17.976 / +17.113 | 0 | 0 | PASS |
| B | P4 Q39.5 default TF | 24,156 | 23,067 | 4.51% | +18.122 / +17.701 | 0 | 0 | PASS |

Q40 with the standard temporal filter passed both fixtures, saving **36.38%** and **11.04%** versus the observed x265 Q28/LA12 reference. Q43.75 on A was smaller but failed: older VMAF lost in all four windows, SSIM in three, Cb in one, and newer VMAF lost more than two points on frame 119. Disabling temporal filtering at Q40 on A failed all four older-model VMAF windows even with no individually weak frames. On B, Q39.5 improved mean VMAF further but made the output larger than Q40 (still smaller than x265). It was not tested on A.

Both Q40 accepted samples had no negative per-second window on either VMAF model, float SSIM, or Y/Cb/Cr PSNR; zero frames with >2 VMAF loss; and no increase in full-reference CAMBI across the measured windows. The unusually large VMAF gain on B is specific to this controlled original-display resolution comparison; it must not be extrapolated to real footage.

## Commands and scope

- Pinned runner: [0460e08f](https://github.com/Ammmae0x/Enc-v2/tree/0460e08ff75ef7f0b1b5b862200dfc64288257ea), `bot/utils/av1_resolution_preview.py`, original-pixel FFV1 stage and independently witnessed PTS/color.
- Reference: x265 fast CRF28, 720p, Q28/LA12/FT1 recipe; candidate SVT-AV1 P4 at 900p, lp1, lookahead8, hierarchical-levels4, tune1, qp-scale-compress-strength3, luminance-qp-bias10; only candidate Q and explicit TF0 changed.
- Local FFmpeg 8.1.3, SVT 4.3, CPU affinity 0–1, real local child invocations. The local harness reused the bounded command builder and a stubbed admission result; it did **not** measure live cgroup headroom or certify Railway fit.
- Bytes are video-only Matroska output, not final audio/subtitle-inclusive file sizes. Q40 encode A 5.804s → 9.618s; B 6.117s → 18.424s. Full subprocess sums 86.016s and 110.037s including stage and metrics. Timings vary; quality and size are prioritized.
- Exact generated source SHA-256, fixture generator expressions, per-window decisions, banding and timing data: [raw JSON](av1-retention-dark-frontier.json). Each temporary stage was cleaned up.

## Decision

Keep Q40 as a **source-scoped research candidate** for additional dark-content holdouts. Do not replace Q43.75 globally, switch the production codec, assert full-length quality, or relax the existing 768 MiB headroom / exact source checks. Next test contiguous, mixed-motion dark sequences and scene transitions with both models and full-reference CAMBI, then verify the actual deployment resource budget separately.
