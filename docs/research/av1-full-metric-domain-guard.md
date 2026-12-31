# AV1 preview: validate full-fidelity metric domains

![Guard regression and real controls](av1-full-metric-domain-guard.svg)

![Actual decoded neutral control crops](av1-full-metric-domain-guard-controls.svg)

The full-fidelity parser previously bounded VMAF to 0–100 and PSNR to nonnegative finite values but accepted dimensionless `float_ssim=500` or `psnr_y=500`. A constructed otherwise identical 96-frame candidate containing these values passed the sample gate; so did PSNR 73 or 72.001. Such corrupted evidence cannot be a gain. The repository graph explicitly converts both streams to 10-bit YUV and requests dimensionless SSIM (not dB). Netflix documents its [10-bit PSNR cap of 72 dB](https://github.com/Netflix/vmaf/blob/master/resource/doc/faq.md#q-why-are-the-psnr-values-capped-at-60-db-for-8-bit-inputs-and-72-db-for-10-bit-inputs-in-the-packages-implementation); dimensionless SSIM has mathematical range −1 to 1. Reject larger values rather than clip or interpret them as improvements. All gates and report thresholds on valid data remain unchanged.

## Actual controls and regression

The pinned local FFmpeg 8.1.3/libvmaf graph from `full_vmaf_argv` produced exactly the same command before and after the parser change. For three 4-second neutral 854×480p24 lossless 10-bit fixtures (motion, flat, gradient), compare each to itself and to an intentional changed copy. All 576 metric rows and full decisions are exact old/new matches. In every identity case all three PSNR planes are exactly 72 and SSIM exactly 1. Altered controls remain rejected. In particular, the white-to-black flat control has unchanged VMAF 97.428043 but SSIM 0.175326 and Y PSNR 1.537896 dB, evidence that the other metrics matter. Source, original-detail and banding checks were unchanged.

Fifteen direct isolated malformed/endpoint checks pass (six invalid values tested on both reference and candidate, three valid SSIM/PSNR endpoint reports); new hosted pytest cases cover the same fail-closed behavior. No additional runtime decode or metric work; no production preset or deployment change. [Exact control results](av1-full-metric-domain-guard.json).
