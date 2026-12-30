# Native 480p24 HEVC10 holdout: AV1 quality versus speed

![Measured 480p speed/size tradeoffs and worst-window quality](../images/av1-native480p24-hevc10-tradeoffs.svg)

## Scope and reference

A synthetic independent HEVC 10-bit 854×480 24 fps clip (24 seconds, 576 decoded frames) was derived from the graded-contrast/noise 720p24 HEVC fixture. Neither production videos nor downloaded media were used. Each of the five batches rebuilt the same source; x265 produced identical 1,400,488-byte files and identical video packet hash `d14c2cf573792f442c8fe5617ca837ff1243170b7047f74d9973859a3a101318`. Reference elapsed time ranged 13.631–14.105 seconds; local FFmpeg peak RSS 225–227 MiB. The speed and size deltas below use each batch's own reference, not a pooled speed.

Reference: effective live x265 CRF26, preset fast, pools=2, frame-threads=1, rc-lookahead=14, aq-mode=2, no-sao=1, deblock=-1,-1, strong-intra-smoothing=0. Both paths use identical scale-to-at-most-720p and hqdn3d filters (including the 480p source), 10-bit output, two decoder/encoder/filter threads, GOP 96, no audio. AV1 variants use LP1, LA8, H4, the specified preset, CRF, tune and QP scale compression strength (QPC). Two CPU affinity cores, pinned FFmpeg 8.1 / SVT-AV1 4.3, glibc allocator tuning matching low-RAM practice. All 576 normalized PTS matched in every run.

Quality is assessed on every frame against the same filtered source; report VMAF, SSIM, chroma and luma PSNR, the worst aligned one-second mean difference, and the number of frames losing more than two VMAF points. Negative means worse. Strict admission requires no local quality regression, same-or-smaller output, and speed gain.

| AV1 recipe | Encode s | Time Δ | Size Δ | RSS MiB | Frames VMAF loss >2 | Worst 1s VMAF Δ | Worst 1s SSIM Δ | Worst 1s Cr PSNR Δ (dB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| P9-Q36-T4 | 8.025 | -43.11% | +25.82% | 156.9 | 15 | -0.0419 | +0.0007960 | +0.9120 |
| P9-Q38-T4 | 8.048 | -42.94% | +8.84% | 157.1 | 31 | -0.4002 | +0.0005323 | +0.2872 |
| P9-Q40-T4 | 8.213 | -41.77% | -6.00% | 156.6 | 51 | -0.6814 | +0.0003332 | -0.5239 |
| P8-Q36-T4-QPC2 | 9.409 | -31.14% | -13.39% | 160.8 | 54 | -1.1955 | +0.0002926 | -0.6489 |
| P8-Q35-T4-QPC3 | 9.291 | -32.00% | -17.08% | 160.4 | 56 | -1.5152 | +0.0001831 | -0.7372 |
| P9-Q36-T5-QPC2 | 6.797 | -50.25% | -5.83% | 154.7 | 0 | +2.2063 | -0.0004202 | -0.3229 |
| P9-Q36-T4-QPC2 | 7.855 | -43.76% | -1.51% | 156.8 | 35 | -0.4347 | +0.0004744 | -0.0831 |
| P9-Q36-T4-QPC3 | 7.749 | -44.52% | -11.83% | 156.5 | 44 | -0.8081 | +0.0003167 | -0.6138 |
| P9-Q35-T4-QPC3 | 7.953 | -43.06% | -3.54% | 155.1 | 32 | -0.4859 | +0.0004159 | -0.2563 |
| P9-Q35.5-T5-QPC2 | 6.686 | -50.95% | -1.41% | 155.6 | 0 | +2.2831 | -0.0003773 | -0.2727 |
| P9-Q35.25-T5-QPC2 | 6.686 | -50.95% | +0.55% | 156.0 | 0 | +2.3961 | -0.0002647 | -0.0651 |
| P9-Q35.5-T5-QPC3 | 6.524 | -52.14% | -12.07% | 155.4 | 0 | +1.8738 | -0.0006178 | -0.5135 |
| P9-Q36.5-T5-QPC2-sharpness=3 | 6.624 | -51.74% | -1.06% | 154.5 | 0 | +2.4691 | -0.0002956 | -0.6451 |
| P9-Q37.5-T5-QPC2-sharpness=7 | 6.472 | -52.85% | -3.59% | 155.9 | 0 | +1.9177 | -0.0004651 | -1.2543 |
| P9-Q35.5-T5-QPC2-tf-strength=1 | 6.593 | -51.97% | -0.58% | 156.5 | 0 | +2.4006 | -0.0003727 | -0.0807 |

## Decision

All 15 candidates failed the complete gate. Tune 4 variants sometimes save substantial size, but lose local VMAF or chroma quality. Tune 5 variants improve VMAF in every one-second window and have no frame falling more than two points, but all lose local SSIM. Near-size Q35.5/T5/QPC2 with TF1 is the closest in this set: 13.727→6.593 seconds, 1,400,488→1,392,434 bytes, 231,100→160,236 KiB peak encoder RSS, mean VMAF 93.720052→96.677602; its weakest SSIM window loses 0.0003727 and weakest Cr window 0.0807 dB. Seventeen of 24 SSIM and three Cr windows decline, even though luma and Cb improve in all windows. No general or source-scoped preset promotion. This is a useful optimization frontier, not proof of a production-quality replacement.

## Reproduction outline

Create a neutral parent with `testsrc2=s=1280x720:r=12:d=45`, filter `fps=24,eq=contrast='1+0.25*sin(t/5)':eval=frame,noise=alls=3:allf=t+u:all_seed=5821,format=yuv420p10le`, x265 ultrafast CRF19 with pools=2/frame-threads=1/LA8 and GOP96. Decode seconds 3–27, resize with Lanczos to 854×480, set SAR=1 and re-encode HEVC10 ultrafast CRF18 using the same bounds. Encode the generated native clip with the reference and recipe above. Use normalized decoded PTS and libvmaf frame logs (`n_subsample=1:feature='name=psnr|name=float_ssim'`). Compare aligned 24-frame blocks. The full video is scored in this holdout; no claim is made about unseen footage or Railway total cgroup usage.
