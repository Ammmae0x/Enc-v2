# AV1 neutral feasibility: fidelity tails and decoder concurrency

These are **offline synthetic video-only measurements**, not a production
workload prediction or a statement that an AV1 preset is quality-equivalent
for all media. No live configuration or default changes are proposed here.
The experiments use the pinned FFmpeg 8.1 build (SVT-AV1 4.3.0-152) on two
allowed CPU cores. RSS is the child process peak, not the whole container;
a 1 GiB Railway service needs additional headroom for the bot, I/O,
and background tasks. Time varies with the host, so repeat and alternate
runs before using small timing differences to select a decoder budget.

The common output is 10-bit 720-height video with the same Lanczos scale
and denoise filter, two filter/encoder threads, and a four-second GOP:

```text
-vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"
-pix_fmt yuv420p10le -filter_threads 2 -threads 2
```

The reference encodes use two decoder threads, libx265 fast CRF26,
`pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`.
The AV1 runs use libsvtav1, P8, mini-GOP16 (`hierarchical-levels=4`),
LP1, lookahead 8, as otherwise indicated below. No audio is included
in these size comparisons. All decoded samples are judged against the
same filtered source at matching timestamps using libvmaf (every sixth
frame), PSNR-Y and floating-point SSIM. A paired loss counts a sampled
frame whose AV1 VMAF is more than two points below the reference encode's
score at that frame. A higher *mean* does not rule out such losses.

## Hard low-contrast 1080p30 HEVC10 source

The synthetic mandelbrot source uses 1920x1080 at 30fps, duration 12s,
contrast 0.62, brightness -0.04, saturation 0.82 and seeded noise
(`noise=alls=2:allf=t+u:all_seed=2029`). It was encoded to HEVC
10-bit using libx265 ultrafast CRF18 with two threads, GOP120 and
BT.709 matrix; its decoded video is the common input for all candidates.
The retained source SHA-256 was
`10e175b567386d9ec5b3dfdce3c35210cb6ba748d7ebc095538e52e8335db277`.
The repeat of the x265 reference produced identical packet data and
timestamps and exactly the same three quality metrics. To generate the
neutral reference input with the pinned build:

```sh
ffmpeg -f lavfi -i mandelbrot=size=1920x1080:rate=30 \
  -vf "eq=contrast=0.62:brightness=-0.04:saturation=0.82,noise=alls=2:allf=t+u:all_seed=2029" \
  -filter_threads 2 -t 12 -an -c:v libx265 -preset ultrafast -crf 18 \
  -x265-params pools=2:frame-threads=1:rc-lookahead=8:colorprim=bt709:transfer=bt709:colormatrix=bt709 \
  -threads 2 -g 120 -pix_fmt yuv420p10le -colorspace bt709 \
  -color_primaries bt709 -color_trc bt709 neutral-source.mkv
```

For each video-only output, use `-threads 2 -i neutral-source.mkv`
then the common 720-height filter, the selected encoder arguments and
`-g 120 -an`. For QPSC trials append
`:qp-scale-compress-strength=N` with N equal to 1, 2 or 3 to the
AV1 parameter string `lp=1:lookahead=8:hierarchical-levels=4`.
Use the CRF from the table; omit QPSC for the stock rows.
Decode the output/reference with aligned starting PTS and evaluate
libvmaf on 720-height 10-bit frames using `n_subsample=6` and
`feature='name=psnr|name=float_ssim'`.

[SVT-AV1 4.3.0 parameter documentation](https://gitlab.com/AOMediaCodec/SVT-AV1/-/raw/v4.3.0/Docs/Parameters.md)
describes temporal QP scale compression as a way of reducing quantizer
variation among layers. We tested strengths 1, 2 and 3 explicitly, both
at fixed CRF38 and with lower CRF values selected to approximately match
the reference size. The pinned encoder accepted each setting; none
improved the per-frame loss count versus stock P8/38 on this fixture.

| Encoder / temporal setting | Wall seconds | Peak RSS KiB | Bytes | Mean VMAF | PSNR-Y | SSIM | Paired loss >2 / 60 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 | 34.349 | 408928 | 1,198,754 | 87.507218 | 42.701014 | 0.997379 | — |
| P8q36-LP1-H4 | 20.666 | 315944 | 1,454,275 | 88.994930 | 43.593869 | 0.997701 | 7 |
| P8q37-LP1-H4 | 26.052 | 315916 | 1,315,812 | 88.683919 | 43.372477 | 0.997604 | 8 |
| P8q38-LP1-H4 | 22.174 | 315368 | 1,179,036 | 88.186539 | 43.112206 | 0.997485 | 9 |
| P8q39-LP1-H4 | 20.933 | 315552 | 1,066,463 | 87.793930 | 42.907877 | 0.997360 | 10 |
| P8q40-LP1-H4 | 20.690 | 315400 | 978,915 | 87.503077 | 42.738583 | 0.997260 | 10 |
| P8q38-LP1-H4-QPSC1 | 18.219 | 315052 | 946,279 | 87.217202 | 42.599986 | 0.997150 | 9 |
| P8q38-LP1-H4-QPSC2 | 17.214 | 315136 | 778,625 | 86.183705 | 42.145147 | 0.996763 | 15 |
| P8q38-LP1-H4-QPSC3 | 18.139 | 314132 | 665,878 | 85.269572 | 41.747435 | 0.996365 | 31 |
| P8q36-LP1-H4-QPSC1 | 18.406 | 314872 | 1,149,240 | 87.968058 | 43.028600 | 0.997396 | 9 |
| P8q34-LP1-H4-QPSC2 | 18.410 | 315204 | 1,176,634 | 87.978911 | 43.035783 | 0.997397 | 9 |
| P8q32-LP1-H4-QPSC3 | 18.845 | 315276 | 1,224,467 | 87.995101 | 43.058939 | 0.997387 | 9 |

Fixed-CRF temporal compression reduced bytes substantially but also
reduced quality. At approximately matching bitrate, the temporal variants
were faster but had nine paired losses, the same as stock P8/38.
Additionally, lowering the stock CRF to 36 increased output size by
21% and still left seven sampled losses. The experiment rejects both an
automatic temporal-quality override and a universal CRF decrease.
If the original x265 output or its worst-scene fidelity is required,
keep the existing x265 recipe for that source; a limited sample cannot
establish a full-video guarantee.

## Decoder concurrency: independent neutral H.264 1080p30 sources

All candidate encodes below used the same P8/38 H4 LP1 filter and output
settings. Only the decoder input threads changed; F2 and encoder
threads2 were held fixed. The first fixture was 12s; the second, 60s,
had a distinct noise seed and timed contrast change. Each combined
a static test-bar pattern with moving test detail. Generate each fixture
by blending 1920x1080 30fps `smptehdbars` and `testsrc2` with
`blend=all_expr='if(lt(X,W/2),A,B)'` and
`noise=alls=7:allf=t+u:all_seed=924` (12s) or seed702 (60s). The
12s fixture uses contrast 0.85/brightness -0.03 throughout; the 60s
fixture enables that transform only between 20 and 40 seconds.
Encode the source with libx264 veryfast CRF18, threads2, GOP120 and
`yuv420p`. Use the same baseline/filter/GOP for each run. The 12s decoder
orders were 2,1,1,2,2,1 and the 60s orders 2,1,1,2. The 60s
benchmark was interrupted between pairs and resumed from the same
retained source, so mixed host conditions may introduce extra timing
variation.

| Fixture | Decoder threads | Run seconds | Median seconds | Median peak RSS KiB |
| --- | ---: | --- | ---: | ---: |
| 12s | 1 | 13.966, 15.017, 13.701 | 13.966 | 283568 |
| 12s | 2 | 14.438, 14.39, 15.129 | 14.438 | 292408 |
| 60s | 1 | 67.758, 69.452 | 68.605 | 285946 |
| 60s | 2 | 71.025, 67.477 | 69.251 | 294792 |

All six 12s trials yielded the same 360 packet data/timestamp signature;
all four 60s trials yielded the same 1,800 packet data/timestamp
signature within their source. The 60s candidate took about 45% less
time than x265 but was about 1.9% larger. It had a higher mean VMAF
(96.121306 versus 95.552865) with zero of 300 paired losses above two
points, but a slightly lower SSIM. That is only one source.

Decoder1 saved roughly 8.6 MiB process RSS in both repeated tests.
Its median speedup narrowed from 3.3% on the short test to under 1%
on the longer test, with at least one slower individual run.
This is not adequate evidence to change a user's explicitly selected
decoder threads or create a new default. Preserve the existing
measured admission floors and decoder settings.

## Next decision

Keep the measured opt-in HQ Low RAM and existing x265 alternatives.
Any further candidate needs independent sources, size/quality,
paired loss and allocation checks. Retain adverse results when
publishing favorable benchmarks. Process RSS does not establish
production cgroup safety or eliminate the need for admission control.
