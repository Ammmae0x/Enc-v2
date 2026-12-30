# AV1 alternatives on a low-resolution source

![Measured native 360p encode time, RAM, size and fidelity for SVT and libaom](../images/av1-native360-encoder-holdout.svg)

The source was a new synthetic 36-second 640×360 30 FPS H.264 8-bit
clip (seed 92720, mixed contrast and noise). Pinned FFmpeg 8.1/SVT 4.3,
two CPU affinity, x265 effective CRF26 LA14 G120 and the same scale/denoise
filter. All 1080 decoded output timestamps were independently matched to
the source. A second paired libaom rerun regenerated the identical source
recipe; its x265 reference packet signature and aggregate quality metrics
exactly matched the SVT experiment, though the container SHA differs.

| Encoder | Wall seconds | Peak process RSS KiB | Video bytes | Mean VMAF | Cr PSNR dB | Weak frames |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 | 17.520 | 168320 | 2348702 | 95.881083 | 40.851047 | reference |
| SVT P9 Q42 | 12.290 | 114120 | 2274360 | 95.644988 | 39.167665 | 197/1080 |
| SVT P10 Q42 | 9.761 | 113680 | 2486514 | 95.295477 | 38.476713 | 281/1080 |
| libaom Q38 CPU8 | 74.317 | 122460 | 1290679 | 96.026271 | 41.153954 | 13/1080 |

SVT P9 Q42 saves 29.9% wall time and 32.2% peak process RSS, with slightly
smaller output, but 197 paired frames lose more than 2 VMAF points.
P10 Q42 saves 44.3% wall time but produces a larger output, and 281 weak
frames. Neither preserves the requested fidelity.

libaom good-quality CPU-used 8, CRF38, row-mt=1, lag 8, two threads:
45.0% smaller output and higher mean VMAF/SSIM, but 74.317s versus a
matched x265 rerun of 17.267s (4.30× slower), with local quality regression
in 13 frames. All candidates are rejected under the hard speed/size/fidelity
gate. A smaller video alone is not a reason to switch implementation.

These are local synthetic measurements, not Railway or user media.
No AV1 default or production command changes. The present source-family
research should continue with more diverse real measurements rather than
automatically generalizing a single quality setting.
