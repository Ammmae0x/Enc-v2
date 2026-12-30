# Non-16:9 AV1 geometry investigations (effective CRF26)

**Offline research only; no change to eligibility, preset defaults, cgroup floors, or deployment.** The current trial requires exact 1920×1080 H.264 geometry. A live rejection logged `reason=geometry`; it did not disclose dimensions. PR #956 adds a coarse geometry class, not a new qualified source. These synthetic sources are independent test inputs and must not be interpreted as the actual rejected media.

## Method

Pinned FFmpeg n8.1.3, SVT-AV1 4.3.0-152, two lab CPU cores, `MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=131072 MALLOC_MMAP_THRESHOLD_=131072`. Both encoders use two decoder and filter threads, yuv420p10le, GOP 120, identical Lanczos scaling capped at 720 pixels in height, and `hqdn3d=1.2:1.2:4:4`. x265 reference: fast CRF26, pools=2, frame-threads=1, rc-lookahead=14, aq-mode=2, no-sao=1, deblock=-1,-1, strong-intra-smoothing=0. AV1: LP1, hierarchical-levels=4, lookahead=8, tune=4. Video-only MKV, no audio/subtitles. All 720 (24 s) / 1800 (60 s) normalized decoded PTS matched exactly. Every frame evaluated against the filtered source.

Peak is child-process RSS, not complete Railway memory. Wall time and CPU time are paired within each run; host performance varied between runs. Negative one-second windows and individual VMAF losses greater than 2 are explicit non-regression checks. SSIM and luma/chroma PSNR are independent checks. A mean-only gain is not a fidelity pass.

## 1920×800, 24 s

Input H.2648 30 fps; output 1728×720. Seed 38654. Original source SHA-256 `693f05c4ee5261f9e00dd8a8893f3e0ab3904f1705ae01da3a96bb4aa7fea482`; near-size refinement regenerated container SHA-256 `618fbf99ae9ce78fe5425853c809145dad489924a682479d422b98d94d14d0e3`, same reference packet fingerprint and metrics.

| Recipe | Wall s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Y PSNR | Frames losing >2 VMAF |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| x265 | 56.101 | 108.996 | 461184 | 6374542 | 94.047801 | .998363 | 43.216833 | — |
| P9 Q38 | 30.788 | 38.606 | 333116 | 5547576 | 93.118990 | .998206 | 42.459077 | 279 |
| P9 Q39 | 30.779 | 38.344 | 333568 | 5011839 | 92.795358 | .998098 | 42.198572 | 303 |
| P9 Q40 | 29.784 | 37.293 | 333056 | 4499699 | 92.565362 | .998012 | 41.981158 | 339 |
| x265 refinement control | 58.597 | 113.399 | 460272 | 6374542 | 94.047801 | .998363 | 43.216833 | — |
| P9 Q37 | 43.313 | 54.833 | 333052 | 6192943 | 93.488320 | .998326 | 42.741322 | 233 |
| P8 Q38 | 52.047 | 63.909 | 354272 | 6669666 | 93.713698 | .998478 | 43.267831 | 239 |
| P8 Q37 | 54.800 | 66.316 | 354288 | 7393580 | 94.026287 | .998572 | 43.573726 | 212 |

No combination met the joint speed, size and fidelity target. Do not infer a lower memory floor or broaden the trial based on these numbers.

## H.2648 1440×1080 4:3, 24 s

Output 960×720. Seed 71229. Original source SHA-256 `f0cc065fbf85b0b85a45bbc54d8c2f15a6699e874fc6304666db909cd1e8e39e`; regenerated P8 refinement SHA-256 `1a16fde15879631ea066d3e9c6ee0d7059d417a96a3e980dcfbd9ad5e0c14059`, same reference packet fingerprint `9dde04b864bee18b8c00329f9d7bbf7aad9cddd75c7a0fb03a2f1d3305d1b29a`. P7 run on subsequent host uses newly generated input SHA-256 `6b8d7bf8ea42cff6da886ffaae0dc8e8335cfe1cb3fb06777e4d5b881ad4eba8`; its x265 baseline is independently measured.

| Recipe | Wall s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Y PSNR | Frames losing >2 VMAF |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| x265 | 55.315 | 106.118 | 319500 | 2722960 | 94.552342 | .998624 | 43.826820 | — |
| P9 Q36 | 26.046 | 36.363 | 230268 | 2837508 | 94.966388 | .998684 | 43.957581 | 62 |
| P9 Q37 | 26.028 | 36.144 | 229484 | 2593148 | 94.793273 | .998627 | 43.756926 | 65 |
| P9 Q38 | 25.530 | 35.600 | 229936 | 2384672 | 94.570265 | .998562 | 43.600404 | 91 |
| x265 P8 control | 55.329 | 105.879 | 319184 | 2722960 | 94.552342 | .998624 | 43.826820 | — |
| P8 Q38 | 29.521 | 39.284 | 240988 | 2808888 | 95.416629 | .998783 | 44.357484 | 31 |
| P8 Q39 | 28.281 | 38.380 | 241196 | 2549324 | 95.268371 | .998721 | 44.145462 | 29 |
| x265 P7 control | 19.516 | 37.096 | 319540 | 2722952 | 94.552366 | .998624 | 43.826855 | — |
| P7 Q40 | 21.519 | 25.912 | 275280 | 2045697 | 95.349298 | .998789 | 44.115261 | 24 |
| P7 Q41 | 21.273 | 25.614 | 274748 | 1858084 | 95.194927 | .998722 | 43.918569 | 33 |

P8 Q39 reduced time 48.9%, bytes 6.4%, and peak RSS 24.4% versus its own control. It improved mean VMAF, SSIM and Y PSNR but Cr PSNR fell from 41.122432 to 40.140823, and 3 VMAF, 8 Y PSNR and 7 SSIM one-second windows were negative. P7 Q40 reduced bytes 24.9% but elapsed time was **10.3% slower** on its host. Its 24 weaker frames and lower Cr PSNR still fail the fidelity requirement.

## Independent 60-second 4:3 test

Seed 91377; different contrast/noise settings and duration. Source SHA-256 `1b5a85ccdc1b2a1f146bdc560167826e5b0123d0d28310478b7750b0b8aa3d24`. All 1800 PTS matched. Reference packet fingerprint `45bd314858951a93309ee0a88119d62879f0bc707b564dd22376a065cf86b6c3`.

| Recipe | Wall s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Y PSNR | Frames losing >2 VMAF |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| x265 | 47.310 | 91.323 | 320604 | 6823687 | 94.575019 | .998685 | 44.229744 | — |
| P8 Q39 | 42.801 | 52.056 | 241316 | 6433625 | 95.287671 | .998787 | 44.575384 | 108 |

P8 Q39 was 9.5% faster, 5.7% smaller, 24.7% lower peak RSS; it confirmed the direction of mean VMAF/SSIM/Y PSNR gains, but 108/1800 VMAF frame losses exceeded 2, and 13/60 VMAF, 31/60 Y PSNR, 17/60 SSIM windows were negative. Cr PSNR dropped from 41.219473 to 40.188992. The speed gain is host/content-dependent; **no 4:3 rollout or automatic default change** is supported by these tests.

## Reproduction

Use synthetic source generation, for example for the independent 60-second test:

```sh
taskset -c 0-1 ffmpeg -f lavfi -i testsrc2=s=1440x1080:r=30:d=60 \
  -vf "eq=contrast=0.53:brightness=-0.05:enable='between(t,20,40)',noise=alls=3:allf=t+u:all_seed=91377" \
  -filter_threads 2 -an -c:v libx264 -preset veryfast -crf 18 -threads 2 -g 120 -pix_fmt yuv420p source.mkv
```

For the 24-second tests substitute duration 24, contrast 0.62, brightness -0.06, enable between 8 and 16 seconds, noise 4, and seed 38654 (1920×800) or 71229 (1440×1080). Apply the encoder parameters and comparison method above, also described in [the effective CRF26 research](av1-effective-crf26-research.md). Recreated containers may differ in byte hash. Inspect frame alignment before evaluating quality. Do not compare absolute encode times across machines.
