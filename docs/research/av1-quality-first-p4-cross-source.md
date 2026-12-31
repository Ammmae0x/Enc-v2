# Cross-source SVT-AV1 P4 quality-first validation

![Measured four paired quality-size gates](av1-quality-first-p4-cross-source.svg)

![Actual representative aligned decoded crops](av1-quality-first-p4-cross-source-actual-crops.svg)

Two independent deterministic 1080p30 H.264 clips decoded to 720p, square pixels, 10-bit 4:2:0. Both are 24 seconds and compare all 720 exactly aligned decoded timestamps. The grid/text source and its Q26 reference repeat prior packet signatures, output bytes and all five quality means exactly. The pan/texture rows are taken from #1078. Candidate recipe, governed SVT parameters, filter threads and filter match between the two sources. AV1 uses scale only; x265 effective Q26 uses the measured standard denoise. Same original scale-only decoded fidelity target for each.

**3/4 strict comparisons pass.** No larger bytes, zero per-frame VMAF losses greater than 2, no negative 1-second blocks in mean VMAF, SSIM, Y PSNR, Cb PSNR and Cr PSNR. Slower encodes are reported as a tradeoff, not a gate, in quality-first research only.

| Source | Recipe | Bytes | Size Δ | VMAF | VMAF Δ | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Seconds | Peak FFmpeg KiB |
|---|---|---:|---:|---:|---:|---:|---|---:|---:|
| Pan/texture | x265-Q26-standard | 5,169,545 | — | 91.931942 | — | — | — | 53.686 | 392,712 |
| Pan/texture | AV1-P4-Q34-T1-QPC3-h4-off | 4,941,124 | -4.419% | 94.898563 | +2.966621 | 0 | 0/0/0/0/0 | 98.202 | 347,000 |
| Pan/texture | AV1-P4-Q34.5-T1-QPC3-tf1-off | 4,885,908 | -5.487% | 94.784279 | +2.852337 | 0 | 0/0/0/0/0 | 94.742 | 347,036 |
| Grid/text | x265-Q26-standard | 3,618,055 | — | 94.289581 | — | — | — | 41.443 | 386,008 |
| Grid/text | AV1-P4-Q34-T1-QPC3-h4-off | 3,478,593 | -3.855% | 96.664115 | +2.374534 | 0 | 0/0/0/0/0 | 75.782 | 345,488 |
| Grid/text | AV1-P4-Q34.5-T1-QPC3-tf1-off | 3,691,948 | +2.042% | 96.506841 | +2.217260 | 0 | 0/0/0/0/0 | 82.002 | 346,184 |

[Full exact measured evidence, recipe and pixel crop coordinates](av1-quality-first-p4-cross-source.json). This is synthetic source-specific evidence and not proof of general production admission. No runtime, preset, Railway or deployment change. Additional verified lossless-stage sample tests are separate from full-source outcomes.

## Decision

P4/Q34/H4 (Tune1, QPC3, LP1, lookahead8, scale-only) is the only recipe here that passes on both sources. It reduces video-only bytes by 3.85–4.42%, raises mean VMAF by 2.37–2.97, and reduces local FFmpeg peak RSS by roughly 10.5–11.6%, at about 1.83× the HEVC wall time. All 1,440 decoded frames were compared at matching timestamps. No frame exceeded the permitted paired loss; that does not claim every frame was improved individually. Q34.5/TF1 does not generalize on size despite passing the fidelity gates on both. Do not adopt it globally.

The evidence supports continued controlled validation of P4/Q34/H4, not bypassing the scout or changing the current production preset. The verified HD lossless sampling route needs its own tests against the unfiltered source and filtered x265 reference, under existing headroom/deadline constraints.
