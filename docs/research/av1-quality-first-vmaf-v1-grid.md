# AV1 quality-first: VMAF v1 cross-check (grid)

![Measured model-specific deltas](av1-quality-first-vmaf-v1-grid.svg)

![Actual matched crops](av1-quality-first-vmaf-v1-grid-actual-crops.svg)

The newer [Netflix VMAF v1 models](https://github.com/Netflix/vmaf/blob/master/resource/doc/models_v1.md) include chroma and banding features. Compare actual x265 Q26 versus bounded AV1 on a neutral independent 8-second fixture, retaining the original five-metric and size gates. V0 scores are measured on the native 720p target; V1 3H and 5H are measured with both the scale-only reference and encode upscaled identically to the 1080p display target and explicit CAMBI encode geometry 1280×720, 10-bit. This is supplemental perceptual evidence, not a drop-in score comparison across models or resolutions.

Exact normalized PTS for all 240 frames. Size change **-13.202%**.

| Model | x265 VMAF | AV1 VMAF | Mean Δ | Weak frames | Negative five-metric 1s blocks | Worst VMAF 1s Δ |
|---|---:|---:|---:|---:|---:|---:|
| vmaf_v0.6.1 | 93.879509 | 96.255806 | +2.376297 | 0 | 0 | +2.191817 |
| vmaf_v1.0.16_3d0h | 91.812428 | 95.034249 | +3.221821 | 0 | 0 | +2.941819 |
| vmaf_v1.0.16_5d0h | 93.732611 | 96.356101 | +2.623490 | 0 | 0 | +2.282200 |

## V1 diagnostic features

Mean feature values measured with the verified encode geometry. Chroma indicators are model features, not standalone admission gates.

| Model | Feature | x265 | AV1 | Delta |
|---|---|---:|---:|---:|
| vmaf_v1.0.16_3d0h | cambi_hrs_1080_cmxv_17_vlt_0.06_encbd_10_ench_720_encw_1280 | 0.003712 | 0.022062 | +0.018350 |
| vmaf_v1.0.16_3d0h | speed_chroma_u_mxv_45_nnf_0.1_snn_0.19_wvm_5 | 1.894468 | 1.487611 | -0.406857 |
| vmaf_v1.0.16_3d0h | speed_chroma_v_mxv_45_nnf_0.1_snn_0.19_wvm_5 | 1.724117 | 1.396095 | -0.328022 |
| vmaf_v1.0.16_3d0h | speed_chroma_uv_mxv_45_nnf_0.1_snn_0.19_wvm_5 | 1.809292 | 1.441853 | -0.367439 |
| vmaf_v1.0.16_5d0h | cambi_hrs_1080_cmxv_17_vlt_0.06_encbd_10_ench_720_encw_1280 | 0.003712 | 0.022062 | +0.018350 |
| vmaf_v1.0.16_5d0h | speed_chroma_u_mxv_45_nnf_0.1_ps_0.6_psm_bilinear_snn_0.19_wvm_5 | 1.502164 | 1.081967 | -0.420197 |
| vmaf_v1.0.16_5d0h | speed_chroma_v_mxv_45_nnf_0.1_ps_0.6_psm_bilinear_snn_0.19_wvm_5 | 1.351015 | 1.074076 | -0.276939 |
| vmaf_v1.0.16_5d0h | speed_chroma_uv_mxv_45_nnf_0.1_ps_0.6_psm_bilinear_snn_0.19_wvm_5 | 1.426589 | 1.078022 | -0.348567 |

[Exact evidence](av1-quality-first-vmaf-v1-grid.json). The V1 phone model crashed on a too-small 320×180 capability fixture; correct 1080p local geometry passed a separate 5-frame witness. Never enable small-input or runtime V1 evaluation from this offline research. Local FFmpeg process metrics are not Railway total memory, and sampled evidence is not whole-video proof. Preserve the established quality, size and memory gates. Speed is a reported secondary tradeoff; no production time gate changes.

## Decision and reproduction

The P4/Q34/Tune1/QPC3/H4 scale-only AV1 candidate is **13.20% smaller** (1,041,276 vs 1,199,661 bytes), with no weak frames or negative one-second blocks under any of the three measured perceptual comparisons. Mean VMAF improves +2.376297 on v0, +3.221821 on the standard v1 model and +2.623490 on the phone v1 model. These are **3/3 quality-size comparisons on one 8-second neutral clip**, not three independent sources. The supplemental CAMBI diagnostic increased from 0.003712 to 0.022062 (lower is better); this is a no-reference feature, not the separate full-reference banding gate. Do not claim that every artifact has improved. The encode took 37.438s versus 29.052s and peaked at 344,896 versus 383,692 KiB of local FFmpeg RSS. Quality and compression take priority here; no runtime admission.

Synthetic source: 1920×1080 30fps testsrc2 for 8s, drawgrid 23×29, white@0.10, temporal/uniform noise amount3 seed85192, square pixels, H.264 veryfast CRF18, 8-bit, 2 threads, GOP120. Reference x265 fast CRF26, pools2, frame-threads1, lookahead14, AQ2, no-SAO, deblock −1:−1, strong-intra-smoothing0; standard Lanczos 720p/hqdn3d 1.2:1.2:4:4. Candidate scale-only, SVT P4/Q34/LP1/lookahead8/H4/Tune1/QPC3 through the pinned low-memory governor. Both video-only outputs are 10-bit, 1280×720 and GOP120. Pinned FFmpeg 8.1.3/SVT 4.3, 2 lab CPUs; metric processes run serially. The actual 1080p metric peaks reached 493,784 KiB, substantially more than native v0 (264,616 KiB on the reference), so these experiments do not establish a safe live VMAF v1 probe budget.
