# Exact 29.97fps portrait verified preview stage

![Measured actual preview timings](av1-portrait2997-verified-preview.svg)

## Qualification boundary

This extends the report-only, independently verified H.264 lossless intermediate from integer-30 portrait to **exact 30,000/1,001** portraits only. Source is 1080×1920 H.264 8-bit 4:2:0, single progressive non-attached video stream, square pixels, limited range, left chroma, no declared color primaries/transfer/matrix, no rotation or HDR, matching primary raw and normalized nominal and average rates. The source must have a validated zero-origin seek window. Other portrait geometries, unmeasured clocks, VFR, missing source metadata, and ambiguous samples do not activate this path.

The intermediate must encode 406×720 with SAR 405:406 (exact 9:16), preserve all 120 decoded normalized timestamps at 30,000/1,001, and independently match all raw SHA-256 frame hashes (876,960 bytes per 10-bit 4:2:0 frame). Stage and output metadata are verified before any comparison. Encoder parameters, source filtering, size/speed gate and quality decision are unchanged; no production preset or deployment change.

## Actual adaptive entrypoint results

FFmpeg 8.1.3, SVT-AV1 4.3.0, two-CPU affinity, actual low-memory governor with modeled 1 GiB headroom. Three neutral 32s sources generated with `testsrc2` or `testsrc`, source `r=30000/1001`, `s=1080x1920`, H.264 ultrafast CRF20, `setsar=1`, GOP120 and 2 threads. The third includes mixed contrast/noise. The original and new routes were separately invoked through the adaptive preview entrypoint with the same Q38/CRF26 candidate/reference and same four-second sample window. All decisions remained size rejection.

| Source | FFV1 elapsed | Verified elapsed | Saved | x265 bytes (both) | AV1 bytes (both) |
|---|---:|---:|---:|---:|---:|
| Motion | 8.183 s | 5.692 s | 30.4% | 171,397 | 174,602 |
| Distinct pattern | 4.482 s | 4.056 s | 9.5% | 29,117 | 30,704 |
| Mixed contrast/noise | 8.306 s | 6.093 s | 26.6% | 174,120 | 178,777 |

Two additional 8-second neutral sources, extracted at 4 seconds, separately forced the full fidelity metrics beyond the normal size rejection gate. The first motion fixture went 18.105→10.694s (40.94% saved); distinct pattern 10.010→8.691s (13.18% saved). On both fixtures, every one of the 120 frame witnesses matched after normalization; the two codecs' output packet signatures, output sizes, paired PSNR logs and independent frame VMAF/SSIM/PSNR JSON hashes were **exactly identical** between the two staging routes. This forced metric test is diagnostic, not an assertion of AV1 fidelity superiority or a changed acceptance decision.

## Regression protection

Tests cover exact fractional source metadata, wrong raw and normalized rates, expected 120-row frame count, incorrect timestamps, missing or altered frame hash, incorrect SAR/output metadata, fail-closed no evidence, and cancellation cleanup. Local isolated actual-entrypoint fault injection passed all six cases; GitHub CI validates the repository suite.
