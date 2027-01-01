# AV1 720p60 raw-video holdout: banding can reject an apparent win

This is an **offline controlled raw-pixel comparison**, not a production preset recommendation. The [Xiph.org Derf collection](https://media.xiph.org/video/derf/) lists FourPeople as public domain. The raw YUV4MPEG file has no audio. We retained the first 240 complete frames (4 s; exact 60 Hz decoded PTS), SHA-256 `cd8d99dba146191c1a5d69d81ee6defc7e54a267e43f46455176faa7e797b721`. Its header is `YUV4MPEG2 W1280 H720 F60:1 Ip A0:0 C420jpeg XYSCSS=420JPEG`: aspect is unspecified, and color primaries, matrix and transfer are absent. No metadata was forced or inferred for admission. The AV1 stream reported SAR 1:1 while the reference did not explicitly report SAR; this alone excludes the sample from native display/source eligibility.

![Actual source frame at 2 s, public-domain Xiph FourPeople](assets/av1-fourpeople-source.jpg)

## Results

| Candidate | File savings | Packet savings | Δ VMAF v0 / v1 | Weak frames v0 / v1 | FR CAMBI mean / worst second | Decision |
|---|---:|---:|---:|---:|---:|---|
| P3 Q38.25 / scale only | 9.835% | 8.913% | +2.882 / +2.514 | 0 / 0 | +0.277 / +0.285 | rejected |
| P3 Q37 / scale only | 2.732% | 1.702% | +3.236 / +2.928 | 0 / 0 | +0.262 / +0.270 | rejected |
| P3 Q38.25 / matched filter | 11.967% | 11.078% | +2.772 / +2.250 | 0 / 0 | +0.278 / +0.286 | rejected |

![Measured file-size and full-reference banding deltas; positive CAMBI is worse](assets/av1-fourpeople-banding.svg)

The reference is x265 fast Q26, LA14, GOP240, 720p, 10-bit, Lanczos + HQDN3D; 404,240 file bytes and 398,191 video-packet bytes. The reference encode took 16.514 s and peaked at 365,104 KiB child RSS on the two-core lab. Each AV1 candidate used P3, LP1, LA8, H3, Tune1, QP-scale compression strength 3, luminance QP bias 10 and TF0. No audio/subtitles, identical duration, 240 packets/decoded frames, exact rational PTS after mux. The scale-only candidates did not denoise; the matched-filter variant applied the same HQDN3D as reference. Candidate filter worker remained one (reference two). Reference binary and metric identity were checked across trials.

**Conclusion:** All three candidates saved video bytes and improved both VMAF models, SSIM and all three PSNR planes in every one-second block. Nevertheless, FR CAMBI rose in every block. Lowering Q38.25 to Q37 reduced the banding penalty slightly but did not clear it, and matching the reference denoising filter did not clear it either. This is a measured rejection, not a candidate to activate.

## Method and cautions

- Same native raw source and exact output clocks, 10-bit decoded comparisons at 720p. No fabricated display metadata or production claims.
- FFmpeg 8.1.3/SVT-AV1 4.3.0; paired VMAF v0.6.1 and v1.0.16, SSIM, Y/Cb/Cr PSNR and full-reference CAMBI, all 240 frames. The existing full-scout strict decision checks four one-second windows, weak paired frames and non-increasing FR CAMBI. Both file and video packet bytes must be no greater than reference.
- Per-frame values, file hashes, exact commands, stage timings and child RSS are recorded in [machine-readable evidence](av1-fourpeople-raw-quality.json). They are local measurements, not Railway cgroup memory or admission proof.
- Even a favorable metric-only result cannot qualify this source for production: the raw file lacks required color and SAR metadata. No relaxed gate, runtime change, global AV1 assumption or preset change.

## Variance Boost follow-up (same Q38.25, same source)

The [SVT-AV1 Variance Boost documentation](https://github.com/AOMediaCodec/SVT-AV1/blob/main/Docs/Appendix-Variance-Boost.md) describes a low-contrast adaptive quantization mechanism. We tested enabling it at strength 2, octile 5, curve 0, with the Q38.25 scale-only recipe otherwise unchanged. The exact original x265 reference and VMAF file are reused by hash.

| Candidate | File bytes | Video-packet bytes | Δ VMAF v0 / v1 | FR CAMBI mean / worst second | Decision |
|---|---:|---:|---:|---:|---|
| Q38.25 scale only, no VB | 364,485 | 362,700 | +2.882 / +2.514 | +0.277 / +0.285 | rejected |
| Q38.25 scale only, VB strength 2 | 451,909 | 450,124 | +3.484 / +3.218 | +0.252 / +0.262 | rejected |

The four exact FR CAMBI mean deltas with VB were +0.234211, +0.252660, +0.259966 and +0.262465. While the banding penalty was slightly lower than the original AV1 candidate, it still worsened every one-second block versus x265. File size grew 23.986% versus the no-VB candidate and 11.792% versus x265, so the candidate fails both the size and full-reference banding gates. All other paired metric windows remained nonnegative with zero weak frames. It is not a useful size-preserving improvement on this source. The local AV1 encode took 120.081 s, child RSS 295,448 KiB. See [exact supplemental frame data and command](av1-fourpeople-varboost2.json). Do not activate it or infer general low-contrast behavior from this raw holdout.
