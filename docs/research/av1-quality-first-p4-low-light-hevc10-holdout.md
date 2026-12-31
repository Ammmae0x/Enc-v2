# Independent HEVC10 low-light quality-first holdout

![Measured fidelity, compression and banding gates](av1-quality-first-p4-low-light-hevc10-holdout.svg)

![Actual matching decoded crops](av1-quality-first-p4-low-light-hevc10-holdout-actual-crops.svg)

Earlier Q27/Q28 P4 variants with mild hqdn3d (0.6:0.6:2:2) passed the original five-metric quality/size gates on a synthetic H.264 dark-gradient fixture. Both failed the additional exploratory banding gate. Here the same recipes are tested on a genuinely independent 10-bit HEVC radial-gradient source with moving text, subtle grid and deterministic grain, using 720 frames at 30 fps. The source was locally generated with a different seed and has a different source packet signature. The in-experiment source and x265 reference are shared across both candidate encodes. All normalized timestamps and 1280×720 10-bit geometry match across the candidates.

Additional metric: [Netflix CAMBI](https://github.com/Netflix/vmaf/blob/master/resource/doc/cambi.md) detects banding (lower is better); full-reference CAMBI subtracts pre-existing source banding and clamps at zero. We record both no-reference and full-reference CAMBI on every decoded frame. The added research gate requires non-increasing mean and worst one-second full-reference CAMBI in addition to all existing quality/size conditions. The same-input witness returned zero full-reference CAMBI. The synthetic source itself has substantial measured banding before re-encoding; source CAMBI is included so the absolute scores are not mistaken for compression-introduced banding. The additional strict banding gate is exploratory, not validated on diverse natural footage. No new production gate is introduced by this documentation.

**0/2 original strict quality-size comparisons pass; 0/2 pass including the additional exploratory banding gate.**

| Recipe | Bytes | Size Δ | VMAF | Weak frames | Negative V/S/Y/Cb/Cr blocks | CAMBI full-ref | Worst 1s CAMBI FR Δ | Seconds | Peak KiB | Result |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|
| x265-Q26-standard | 189,991 | — | 94.511975 | — | — | 2.850144 | — | 71.250 | 417,700 | Reference |
| AV1-P4-Q28-T1-QPC3-h4-mild | 204,821 | +7.806% | 95.555434 | 2 | 1/0/0/0/0 | 2.580852 | +0.095166 | 61.144 | 377,340 | Reject original |
| AV1-P4-Q27-T1-QPC3-h4-mild | 222,460 | +17.090% | 95.685203 | 1 | 1/0/0/0/0 | 2.508892 | +0.072867 | 59.788 | 377,120 | Reject original |

## Decision

Both mild-denoise candidates improve mean VMAF and mean incremental banding on this independent source, but Q28 produces 7.81% more bytes and Q27 produces 17.09% more bytes than x265 Q26. Q28 has two locally weak frames and Q27 has one; each has one negative VMAF block. Worst-second CAMBI increases for both. The earlier success on a different H.264 fixture therefore does **not** generalize to this HEVC10 source. Keep both recipes research-only; do not widen a source eligibility gate or use mean VMAF alone as a quality guarantee.

## Reproducibility

Synthetic source: FFmpeg gradients 1920×1080, 30 fps, 24 s, radial gradient, four colors (181c30, 0b1117, 423428, 192630), seed 516901, speed 0.011; moving text, 117×93 grid, thin box, amount-2 uniform temporal noise seed 68391. Source encoded as HEVC 10-bit, x265 fast CRF18, 2 pools/1 frame thread, GOP120. All metrics compare against the decoded source scaled to 720 pixels high with Lanczos only. Reference uses the established x265 fast CRF26/LA14/AQ2/no-SAO/deblock -1:-1/strong-intra-smoothing=0 and hqdn3d 1.2:1.2:4:4. Candidates use mild hqdn3d 0.6:0.6:2:2, SVT P4/tune1/QPC3 with actual governed parameters recorded in JSON. No audio, GOP120, 2 decoder/output threads except governor restrictions.

[Exact measured rows and comparisons](av1-quality-first-p4-low-light-hevc10-holdout.json). The baseline is the established Q26 research reference, not a claim about all live worker parameters. Same pinned FFmpeg 8.1.3/SVT4.3, two local lab cores. Synthetic research only; no new runtime admission, preset changes, deployment, or Railway proof.
