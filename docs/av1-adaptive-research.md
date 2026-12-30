# Offline source-adaptive AV1 evidence

This is a **research evaluator, not a production codec selector**. The current measured trial remains source-scoped; do not enable AV1 for an unqualified file based on an optimistic sample. `scripts/av1_adaptive_evidence.py` evaluates independently qualified paired four-second samples. It requires exact decoded timestamp witnesses, 3–5 nonoverlapping windows covering all timeline thirds, finite VMAF, SSIM and all three PSNR channels, no local mean regression, no frame losing more than 2 VMAF, no local size/speed regression, and measured end-to-end probe cost. Even a positive result is `holdout_required_not_admitted`. It is not a statistical guarantee about unseen video.

A rejected sample also incurs wall time, so the evaluator charges the **entire spent probe time** on rejects. The estimated savings on acceptance use the smallest observed per-second encode-time advantage from the samples and subtract planning, probe and metric wall time; this remains a projection, not a bound on unsampled scenes. Short jobs may be cheaper to encode directly.

## Continuous validation versus the small-sample prediction

Pinned FFmpeg n8.1.3 / SVT-AV1 4.3.0-152, two lab CPU cores, bounded allocator settings as in [effective CRF26 comparisons](av1-effective-crf26-research.md). These are neutral synthetic files, not production media.

### 45 seconds: native 720p24 HEVC10

Source SHA-256 `07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c`. Previous continuous 45-second tests found a promising mean fidelity/size result, but sampled evidence exposes additional limits. Both recipes retain the same 720p Lanczos + hqdn3d filter, x265 CRF26 fast versus AV1 P9 Q36 tune4 LP1 LA8 H4, explicit GOP96. Three independently decoded 4-second windows at offsets 4, 20 and 37; all 96 normalized frame timestamps match in each pair.

| Window | x265 bytes | AV1 bytes | x265 encode s | AV1 encode s | Weak VMAF frames | Worst 1s Cr PSNR delta | Paired probe wall s |
|---|---:|---:|---:|---:|---:|---:|---:|
| 4 | 895828 | 815817 | 6.939 | 3.957 | 0 | +0.082851 | 27.029 |
| 20 | 677161 | 691191 | 6.521 | 3.605 | 0 | +0.241040 | 25.849 |
| 37 | 886061 | 809397 | 6.631 | 3.806 | 0 | -0.141003 | 26.065 |

Complete wall time including source witness: 82.245s. Even if every sample had passed fidelity and size, the conservative observed encode-saving projection for 45 seconds is roughly 31.8s, smaller than measured probe cost. The local size increase at offset 20 and Cr loss at offset 37 also block admission.

### Independent 120-second HEVC10 holdout

Different source cadence/texture: `testsrc2=s=1280x720:r=8:d=120`, converted to 24fps with graded sinusoidal contrast and brightness, noise seed 39022; HEVC10 source ultrafast CRF19. Source SHA-256 `280d81ec524a16fa894244e7361cbcf66cf83d433e3c03bb8a06e670768dc9e2`. Same effective reference, filter and GOP96. Three samples at offsets 12, 56 and 101.

| Window | x265 bytes | AV1 bytes | x265 encode s | AV1 encode s | Weak VMAF frames | Worst 1s Cr PSNR delta | Paired probe wall s |
|---|---:|---:|---:|---:|---:|---:|---:|
| 12 | 618197 | 605737 | 5.905 | 3.623 | 1 | -0.194333 | 25.306 |
| 56 | 603351 | 594156 | 5.935 | 3.475 | 0 | +0.086888 | 25.023 |
| 101 | 623258 | 599597 | 5.969 | 3.488 | 0 | +0.226155 | 24.647 |

All three sample byte ratios favor AV1; first sample fails quality, so the gate rejects rather than claiming admission. Total measured probe time for research was 82.604s. This run deliberately continued every sample and the full encodes to falsify the prediction, rather than early stopping.

| Continuous encoding | Wall s | CPU s | Peak RSS KiB | Bytes | Mean VMAF | Mean SSIM | Mean Y/Cb/Cr PSNR |
|---|---:|---:|---:|---:|---:|---:|---|
| x265 | 132.574 | 258.839 | 386168 | 17172591 | 93.272292 | .998926936 | 45.371 / 44.101 / 44.022 |
| AV1 | 65.572 | 81.134 | 274688 | 17380257 | 94.992028 | .999298140 | 46.784 / 44.948 / 44.817 |

All 2880 full-source decoded timestamps matched. AV1 was 50.5% faster and child RSS 28.9% lower, but 1.2% larger. Three frames lost >2 VMAF and worst one-second Cb/Cr PSNR deltas were -0.13105/-0.21657 dB. The sample gate rejected correctly; if the candidate were accepted anyway, the measured probe overhead would make total time **15.602 seconds slower** than direct x265. A rejection also costs the time already spent on probes; in a real implementation stop on the first definite rejection.

## Faster early rejection

A cheap, full-frame FFmpeg PSNR scout (Y/U/V; first compare only, then VMAF/SSIM/all PSNR if not rejected) caught the same Cr regressions in two independent synthetic source families. The rounded FFmpeg PSNR statistics use a 0.05 dB rejection margin. `scout_psnr_reject` never qualifies a candidate. The non-rejected case still must pay the full metric cost.

| Source + window | Cheap paired metric seconds | Full paired metric seconds | Cheap worst Cr | Full worst Cr | Full gate |
|---|---:|---:|---:|---:|---|
| HEVC10 720p24 at 4s | 4.248 | 12.293 | +.082500 | +.082851 | pass local metrics |
| HEVC10 720p24 at 37s | 4.289 | 12.277 | -.140000 | -.141003 | reject |
| H.2648 854×480p30 at 3s | 1.749 | 7.411 | -1.532667 | -1.532812 | reject |
| H.2648 854×480p30 at 18s | 1.737 | 7.428 | -1.373333 | -1.373185 | reject |

The native 480p source uses seed 19697, 24 seconds, SHA-256 `69c360d5e123a54f463fb516865e8bfdceb8ab82f21da8aa496297210255ada3`; AV1 P9 Q41 tune4 against effective CRF26 GOP120. Three rejected windows match the full evidence, with 65–77% less metric time per rejected pair. Across these four observations, the two-stage metric path would take 24.316s versus 39.409s, approximately 38% less **metric time only**, not total encoding time. The pass case adds the scout cost; the benefit depends on the rejection rate. This small sample is exploratory and is not a basis for blanket codec enablement.

Next: validate stratified short samples versus unrelated continuous several-GOP holdouts; estimate a conservative preflight budget before launching expensive quality probes. Keep Railway's raw memory guards and never interpret positive sampled evidence as a full-source fidelity guarantee.

## Shared reference decode for the early scout

A second experiment uses one FFmpeg PSNR graph with three local inputs (one source sample, one x265 output and one AV1 output). The source decoding, scaling and denoising are shared with `split=2`; separate PSNR stats stay byte-equivalent to sequential comparisons. Pre-rendering a lossless FFV1 reference was separately tested on the 720p/24 sample: all metric values matched but preparation plus both evaluations took 15.123s instead of 12.104s, so that approach was rejected.

| Neutral sample | Sequential 1-thread pair s | Shared 1-thread s | Sequential peak KiB (max) | Shared peak KiB | Exact PSNR frames |
|---|---:|---:|---:|---:|---:|
| HEVC10 720p24, 96 frames | 5.064 | 2.679 | 88352 | 118100 | 96 |
| H.2648 854×480p30, 120 frames | 1.839 | 1.087 | 57832 | 73904 | 120 |
| H.2648 720p60, 240 frames | 6.045 | 3.771 | 86720 | 118620 | 240 |

Source SHA identifiers: HEVC10 `07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c` offset 37; H.2648 480p `0dd49c784e3c60d3e93f10e8e3e81745d923f99459fc68880d525f98cef2c9d1` offset 18; H.2648 720p60 `11e02b2d11abd9ae3dee10c241f0d0e3561bbe5c3db4a5b811b35e1eb8fd3973` offset 6. All samples 4 seconds; 720p60 uses GOP240. Two decoder workers per input also yielded exact metrics, but shared-process peaks were 147572/87428/145428 KiB, so the reusable experimental helper uses one worker per input and two filter workers.

`bot/utils/av1_shared_scout.py` exposes this measured **rejection-only** operation for future adaptive preview integration. It accepts independently verified aligned four-second local sample profiles and exact normalized PTS, bounded landscape geometry up to 720p, known 8/10-bit progressive SDR codecs, and a fresh verified 320 MiB headroom floor on a small explicit cgroup. It has a 20-second timeout, process memory watcher, temporary bounded stats and no raw paths in raised errors. The same 720p sample reproduced the exact worst Cr delta -0.140 dB using the helper. It is not called by the main encode or existing preset selection, and must not be treated as AV1 admission. A non-rejection still requires independent full fidelity evidence.
