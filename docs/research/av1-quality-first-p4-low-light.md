# Low-light SVT-AV1 P4 quality-first validation

![Measured two paired quality-size gates](av1-quality-first-p4-low-light.svg)

![Actual representative aligned decoded crops](av1-quality-first-p4-low-light-actual-crops.svg)

![Worst paired frames with actual decoded crops](av1-quality-first-p4-low-light-weak-frames.svg)

Independent deterministic 24-second, 1080p30 H.264 clip of dark moving gradients, subtle time-varying grain and text, compared at 720p square-pixel 10-bit 4:2:0. All 720 normalized decoded timestamps and geometry match. AV1 uses scale only; effective x265 Q26 uses the standard denoise. Both are evaluated against the original scale-only decoded fidelity target. This is a distinct synthetic source, not footage collected from a production queue. The pinned local binary is FFmpeg 8.1.3/SVT-AV1 4.3, two lab cores. Reference recipe is x265 fast Q26, pools2/frame-threads1/lookahead14, AQ2, no-SAO, deblock -1,-1, strong-intra-smoothing0; this is the established Q26 research reference, not an assertion that every live command uses identical worker settings.

**0/2 strict comparisons pass.** No larger bytes, zero per-frame VMAF losses greater than 2, no negative 1-second blocks in mean VMAF, SSIM, Y PSNR, Cb PSNR and Cr PSNR. Slower encodes are reported as a tradeoff, not a gate, in quality-first research only.

| Source | Recipe | Bytes | Size Δ | VMAF | VMAF Δ | Weak frames | Negative 1s blocks V/S/Y/Cb/Cr | Seconds | Peak FFmpeg KiB |
|---|---|---:|---:|---:|---:|---:|---|---:|---:|
| Low light / subtle grain | x265-Q26-standard | 208,540 | — | 93.931323 | — | — | — | 35.224 | 384,060 |
| Low light / subtle grain | AV1-P4-Q34-T1-QPC3-h4-off | 132,292 | -36.563% | 94.223718 | +0.292395 | 11 | 8/9/0/0/0 | 30.993 | 342,940 |
| Low light / subtle grain | AV1-P4-Q35-T1-QPC3-h4-off | 123,227 | -40.910% | 93.961946 | +0.030624 | 31 | 10/10/2/0/0 | 31.136 | 342,232 |

## Reproducibility

Fixture: `gradients=s=1920x1080:r=30:d=24:c0=0x101726:c1=0x29334c:c2=0x463037:c3=0x090b14:n=4:seed=766102:speed=0.005:type=linear`, 8-bit 4:2:0, moving DejaVu Sans text, outlined box, temporal uniform grain `noise=alls=4:allf=t+u:all_seed=19371`, x264 veryfast Q18, two threads, GOP120. All candidate and reference video packet signatures, exact governed AV1 options, frame timestamps and per-frame loss counts are included in the JSON.

[Full exact measured evidence, recipe and pixel crop coordinates](av1-quality-first-p4-low-light.json). This is synthetic source-specific evidence and not proof of general production admission. No runtime, preset, Railway or deployment change. Previous full-source quality results are in #1078 and #1079; previews and deadline constraints are in #1080. No runtime admission changes.

Both Q34 and Q35 fail the strict gate. Their size reduction is substantial, leaving room for a controlled lower-CRF refinement rather than accepting weak temporal blocks.
