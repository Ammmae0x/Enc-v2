# Verified lossless prefilter stages for UHD AV1 assessments

**Research only — no production defaults, codec selection, queue, or deployment changes.**

![Measured 4K prefilter staging comparison](./av1-uhd-verified-lossless-stage.svg)

## Why this matters

A 3840×2160 H.264 source downscaled to 720p incurs repeated UHD decoding/filtering in independent x265 and AV1 comparisons. The existing lossless FFV1 shared-sample idea reduces peak encoder memory, but its repeated reads can dominate elapsed time. This test evaluates a strictly lossless, independently verified H.264 intermediate, not a lossy proxy and not a replacement for the actual final encode.

## Controlled experiment

- Local FFmpeg 8.1 and SVT-AV1 4.3, pinned to two CPUs; glibc arena limit 2, mmap/trim threshold 131072. Synthetic sources only, no production/user media. Eight-second 3840×2160 progressive H.264 8-bit, 30 fps, SAR 1:1, GOP 120; four-second sample starting at second four, all 120 frames.
- A: `testsrc2=s=3840x2160:r=30:d=8`, `setsar=1`. B: `testsrc=s=3840x2160:r=30:d=8`, `eq=contrast=0.74:brightness=-0.04:enable='between(t,3,6)',setsar=1`. Generate with libx264 ultrafast CRF20, 2 threads and yuv420p.
- Shared exact filter: `scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4`, output yuv420p10le. x265 reference is effective CRF26, preset fast, `pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0`. AV1 P9 Q38 tune4, LP1, lookahead8, hierarchical levels4, existing low-memory governor. No audio for controlled video-only comparisons.
- Decode/filter once, split the filtered pixels: encode one output with `libx264 -preset ultrafast -qp 0`, second output with `rawvideo -f framehash -hash sha256`. Read the lossless output back independently and compare every raw frame SHA-256 and normalized presentation timestamp against both the split witness and original FFV1 reference. Require 120 rows, 2,764,800 bytes per frame and matching normalized PTS. A missing or mismatched row must reject the stage; do not accept a stage merely because its encoder returned success.

Example witness (replace paths, run with the stated local binaries and CPU limits):

```sh
ffmpeg -threads 2 -ss 4 -i input.mkv -filter_complex_threads 2 \
  -filter_complex "[0:V:0]scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4,format=yuv420p10le,split=2[v][pixels]" \
  -map '[v]' -t 4 -an -sn -dn -fps_mode passthrough -enc_time_base demux \
  -c:v libx264 -preset ultrafast -qp 0 -g 120 -pix_fmt yuv420p10le -threads 2 stage.mkv \
  -map '[pixels]' -t 4 -an -fps_mode passthrough -enc_time_base demux \
  -c:v rawvideo -pix_fmt yuv420p10le -threads 1 -f framehash -hash sha256 original.sha256
ffmpeg -threads 1 -i stage.mkv -map 0:V:0 -an -sn -dn \
  -fps_mode passthrough -enc_time_base demux -c:v rawvideo -pix_fmt yuv420p10le \
  -threads 1 -f framehash -hash sha256 decoded.sha256
```

Normalize each row's PTS using its declared rational time base and subtract its first PTS. Compare the complete ordered (timestamp, byte count, digest) sequences; separately inspect decoded timestamps with ffprobe. Use no frame-rate resampling. The measurements exclude source fixture generation. Wall-clock values are single local measurements, not a production SLA.

## Results

| Source | Direct total (s) | FFV1 total (s) | Verified H.264 total (s) | vs direct | vs FFV1 |
|---|---:|---:|---:|---:|---:|
| A motion | 27.654 | 37.906 | 24.934 | -9.84% | -34.22% |
| B distinct | 22.614 | 23.632 | 20.992 | -7.17% | -11.18% |

Total includes the sample stage/witness (or direct source witness), two encodes and a complete full-frame VMAF/SSIM/PSNR comparison; route timing also includes its own required checks. The normalized metadata packet-verification experiment below was separate, not included in these wall measurements.

| Source | FFV1 stage + 3 reads | H.264 stage + 3 reads | FFV1 bytes | H.264 bytes | Direct x265 peak KiB | Verified stage x265 peak KiB |
|---|---:|---:|---:|---:|---:|---:|
| A | 13.974 s | 4.431 s | 31,457,627 | 15,225,389 | 429,964 | 353,292 |
| B | 6.779 s | 2.913 s | 4,222,256 | 2,275,369 | 429,024 | 352,304 |

The intermediate costs 46–52% less disk and its stage plus three reads costs 57–68% less time. The separate dual-output source verification cost 6.054 seconds (A), 4.899 seconds (B), including validation. The x265 process peak dropped by about 75 MiB in each source. These are subprocess peaks, not full container memory; the dual-output filter itself had a measured 182,156/196,072 KiB process peak. Serial admission, cgroup headroom, and temporary-disk limits still matter. FFV1 range coder/slice alternatives were tested and showed no consistent benefit over default.

## Hidden metadata mismatch: real failure and fix

The verified H.264 stage yielded identical raw pixels and normalized PTS (120/120 per source) and reproduced x265 encoded packet signatures and full frame metric hashes. However, unnormalized downstream SVT-AV1 had one different first packet in each sample, despite identical decoded AV1 frames and identical full metrics. ffprobe showed H.264's decoded `chroma_location=left` vs FFV1's unspecified location. An output-only `-chroma_sample_location unspecified` did **not** fix this. On these exact samples, adding both `-vf setparams=chroma_location=unspecified` and `-chroma_sample_location unspecified` to the AV1 comparison of the H.264 stage restored **zero packet differences**, exact decoded frames and matching stream metadata versus FFV1 for both sources.

This is a metadata-normalization proof for **these inputs with unspecified location**, not permission to erase explicitly meaningful source chroma/color metadata. Unknown or explicit incompatible metadata must fail closed. Verifying pixels alone is insufficient.

## AV1 selection remains gated

Worst 30-frame-window candidate-minus-reference deltas across **every** frame of the sample; weak count = VMAF decrease greater than 2 on one frame. Accept only when all five worst deltas are nonnegative, weak=0, size is no greater and encode is faster.

| P9 Q38 T4 LP1 | Size delta | Encode time reduction | VMAF | SSIM | PSNR Y | PSNR Cb | PSNR Cr | Weak | Decision |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| A | -23.66% | 62.19% | +0.49468 | +0.0000018 | +0.46281 | -0.07953 | -0.83862 | 0 | Reject chroma |
| B | +9.60% | 62.74% | +0.03827 | -0.00001267 | +2.35422 | +2.15167 | +2.10840 | 0 | Reject size and SSIM |
| A Q36 | -10.17% | 61.13% | +0.54288 | +0.00008333 | +0.68137 | +0.40866 | -0.46687 | 0 | Reject Cr |
| A Q35.5 | -10.17% | 59.31% | +0.54288 | +0.00008333 | +0.68137 | +0.40866 | -0.46687 | 0 | Reject Cr; output packet signature identical to Q36 |
| A Q34 | +3.06% | 60.65% | +0.77635 | +0.00017317 | +0.87911 | +0.75421 | -0.02485 | 0 | Reject size and Cr |
| A Q33 | +11.37% | 59.05% | +0.86825 | +0.00021807 | +1.04751 | +1.02494 | +0.25097 | 0 | Reject size |

Quality values above are local sample evidence, not full-length qualification. The faster comparison route is promising independently of which codec wins; it cannot justify automatically replacing x265 or changing a preset. Future work must prove bounded subprocess cleanup, exact source lineage, appropriate chroma metadata, full quality gates, memory admission on actual Railway limits, and independent long-source validation before runtime integration.
