# Verified H.264 stage for the measured 1080p AV1 preview

![Measured preview entrypoint comparison](./av1-hd-verified-preview.svg)

**Report-only comparison.** This does not admit an AV1 production preset, change quality thresholds, replace the active codec, or deploy anything.

## Scope and correctness

The existing adaptive preview prefilters 1080p H.264 sources to 720p lossless FFV1, then decodes the intermediate repeatedly during x265/AV1 comparison. [UHD research](./av1-uhd-verified-lossless-stage.md) identified a faster lossless H.264 intermediate. The new route is deliberately restricted to the independently measured landscape `1920×1080` H.264 input with yuv420p, exact matching 25/1, 30/1 or 30000/1001 nominal and average frame rates (25 fps and exact 30000/1001 separately validated below), progressive field order, SAR 1:1, TV range, left chroma location, no explicit color primaries/transfer/matrix, one non-attached video stream and a zero-origin video/container. Other prefiltered sources retain FFV1; native direct-source routes are unchanged.

1. Decode and apply the **existing** scale/denoise filter once. Split the exact filtered yuv420p10le pixels into libx264 ultrafast QP0 and an independent SHA-256 framehash output.
2. Decode the compressed stage separately and verify all 120 ordered pixel hashes at 30 fps or 30000/1001, or 100 at 25 fps, frame geometry/SAR, raw frame size and normalized rational PTS. Independently probe the stage's actual metadata and timestamps. Reject missing, oversized or mismatched evidence before launching encoders.
3. The unnormalized H.264 stage set a left chroma location where FFV1 supplied unspecified. An output option alone did not restore packet and container size equivalence. For **this verified stage only**, both x265 and AV1 comparisons use `setparams=chroma_location=unspecified` plus `-chroma_sample_location unspecified`. Require expected output metadata before any size/speed/quality report. This restores exactly the measured FFV1 outputs, without changing the real production encoder.
4. Keep the same 512 MiB encoder admission floor, 320 MiB witness/scout floor, process timeouts, local-file protocol, source identity checks and temporary-directory cleanup. Stage copy capped at 384 MiB; framehash files capped and read with a 32 KiB limit. Cancellation and verification failure never switch to an unverified direct sample.

## Measured real preview entrypoint

Local FFmpeg 8.1 / SVT-AV1 4.3, taskset two CPUs, serial invocations, current preview code and probe memory admission under a **simulated 1 GiB cgroup budget**, actual FFmpeg/ffprobe processes. Generated 32 seconds of `testsrc2` and `testsrc` H.264 ultrafast CRF20, 1920×1080 progressive yuv420p SAR 1:1, 30 fps, GOP120. Ran `run_av1_adaptive_preview(..., full=True)` on each same input, with established FFV1 then verified H.264. Same measured reference x265 CRF26 / fast / LA14 and candidate SVT P9 Q38 tune4 / LP1 and unchanged quality gates. Values exclude source generation.

| Generated source | FFV1 wall | Verified stage wall | Reduction | x265 / AV1 bytes (identical both routes) | Result (identical) |
|---|---:|---:|---:|---:|---|
| Motion | 20.771 s | 14.330 s | 31.01% | 713,193 / 499,836 | `local_psnr` |
| Distinct pattern | 23.242 s | 19.960 s | 14.12% | 43,374 / 41,527 | `local_full_quality` |

Both produce byte-identical reported metrics, including full sampled fidelity on the distinct pattern (worst VMAF −0.0196456, SSIM −0.0000021333, all PSNR planes positive but still **rejected**). Motion's worst Y/U/V PSNR deltas are exactly −0.5026667/−0.0500000/−1.9270000 dB on both routes. A separate early-size-reject synthetic comparison measured 10.125 → 9.163 s, and a quick PSNR path 21.051 → 14.334 s; exact encoded packet signatures, output sizes and paired PSNR logs where executed. Intermediate sizes decreased from 26,477,764 to 16,135,344 bytes and from 4,359,238 to 2,457,505 bytes in two separately measured 8-second fixtures. Quick-path subprocess x265/AV1 peaks increased slightly (A: 353,500→361,144 KiB and 233,256→240,404 KiB), so this is a **preview wall-time/disk** improvement, not a production RSS reduction or Railway performance claim.

Local isolated fault checks covered a changed hash, missing frame, wrong stage chroma, wrong output chroma, and cancellation. The first three exit without launching either encoder; wrong output metadata exits before reporting evidence; cancellation cleans the workspace. Hosted tests additionally cover strict source eligibility and bounded hashing. The user's active encode and production preset remain untouched.


## Independently measured integer 25 fps extension

![Measured 25 fps coverage](./av1-hd25-verified-preview.svg)

The same source metadata restrictions and zero-origin requirement apply. Both nominal and average raw stream clocks must equal 25/1; a rounded fps alone is insufficient. A four-second witness is exactly **100** raw pixel hashes at 25 fps (40 ms rational cadence), versus 120 at 30 fps. All bounds, SHA-256 geometry checks, metadata normalization, memory admission and quality gates remain unchanged. At this stage fractional clocks stayed off the route; the exact 30000/1001 extension below independently qualifies only that clock.

Actual preview entrypoint (`full=True`), same pinned local FFmpeg/SVT and modeled cgroup headroom as above; two new 32-second fixtures at integer 25 fps, x265 reference CRF26/LA14/GOP100 and same SVT P9 Q38 tune4/LP1/GOP100:

| Generated source | FFV1 wall | Verified stage wall | Reduction | x265 / AV1 bytes (identical both routes) | Result (identical) |
|---|---:|---:|---:|---:|---|
| Motion | 17.969 s | 13.493 s | 24.91% | 684,290 / 445,680 | `local_psnr` |
| Distinct pattern | 8.637 s | 7.621 s | 11.76% | 39,995 / 40,735 | `sample_size` |

The motion paired PSNR deltas remain −1.1020 / −0.7748 / −2.3100 dB (Y/U/V); it is rejected in both runs. The distinct candidate is larger and is rejected before metrics in both. A separate 8-second fixture experiment verified the same 100-packet signatures and exact output sizes (motion 684,290 / 445,680; distinct 44,213 / 48,615 bytes), exact paired PSNR statistics on motion, and unchanged early size reject: 17.677 → 12.735 s (27.96%) and 9.119 → 8.178 s (10.32%). All 100 SHA-256 filtered-source and decoded raw-frame witnesses matched. No production codec admission, no change to x265 or AV1 settings, and no Railway performance claim. The 25 fps fail-closed witness was repeated for mismatched/missing hashes, wrong stage/output metadata, and cancellation.


## Independently measured 30000/1001 fps fractional extension

![Measured exact fractional HD coverage](./av1-hd2997-verified-preview.svg)

The same source geometry and raw metadata restrictions apply. Only **exact 30000/1001** nominal-and-average raw and normalized metadata, with a consistent floating fps, is added. The source/decoded-stage hashes cover all 120 frames at rational timestamp cadence `i × 1001/30000` seconds (1 ms rounding tolerance, exact equality between witnesses). The nominal GOP remains 120. Existing `-fps_mode passthrough -enc_time_base demux` fractional encoding remains intact. Rounded integer inference, mismatched clock metadata, other fractional ratios, portrait/UHD sources, partial or cadence-shifted witnesses remain unqualified.

Actual preview entrypoint (`full=True`), same pinned local FFmpeg/SVT and modeled cgroup budget with 32-second generated inputs, x265 CRF26/LA14 and SVT P9 Q38 tune4/LP1:

| Generated source | FFV1 wall | Verified stage wall | Reduction | x265 / AV1 bytes (identical both routes) | Result (identical) |
|---|---:|---:|---:|---:|---|
| Motion | 23.412 s | 16.009 s | 31.62% | 704,666 / 495,976 | `local_psnr` |
| Distinct pattern | 24.330 s | 20.930 s | 13.98% | 43,468 / 42,565 | `local_full_quality` |

Motion paired PSNR deltas are exactly −0.5530 / +0.0036667 / −1.8760 dB (Y/U/V) on both. The distinct sample passes the quick scout but fails strict full metrics with worst VMAF −0.1062733, SSIM −0.0000005667, weak frames zero, identical all five metric values and rejection. Independently, the 8-second fixture quick-path experiment measured 21.489→15.444 s (−28.13%) and 10.684→9.495 s (−11.13%), with all 120 source/decoded hashes and normalized PTS equal, exact x265/AV1 packet signatures, output byte counts (704,666/495,976 and 46,613/49,053), paired PSNR logs where run, and unchanged size rejection on the second fixture. This is faster report-only evidence gathering, not an AV1 production admission or proof of full-video quality.
