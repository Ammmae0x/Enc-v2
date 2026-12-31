# Reject finite but impossible AV1 full-scout metrics

![Measured before and after decisions for twelve invalid score cases](av1-full-scout-metric-domain.svg)

The full-fidelity parser already rejects incomplete, duplicate, non-finite and unbounded stats. However, a finite impossible value could still enter the five-metric comparison. Fault injection through the exact original public method showed that 12/12 invalid inputs were parsed, including **6/12 false sample passes**. Examples include a candidate VMAF of 500 and a negative PSNR value in the reference, making the candidate appear better. This is a defensive validation issue, not evidence that the deployed bot has actually emitted these values.

The graph compares bounded 10-bit samples and uses libvmaf's default model. Netflix documents the [default v0.6.1 model](https://github.com/Netflix/vmaf/blob/master/libvmaf/tools/README.md) and its [clipping range](https://github.com/Netflix/vmaf/blob/master/model/vmaf_v0.6.1.json) of 0–100. PSNR for bounded 10-bit samples cannot be negative. Reject those impossible values on both sides; retain all existing exact cadence, size, weak-frame, local metric and memory gates. Avoid changing the SSIM domain or applying new quality thresholds.

## Measured evidence

- 12 finite impossible injected rows: original parsed all; 6 incorrectly passed the sample gate. Patched parser rejects all 12 as invalid evidence.
- Valid controls (VMAF 0 and 100, zero PSNR boundaries; and ordinary 95/40) remain accepted.
- Actual pinned FFmpeg 8.1.3/libvmaf neutral 128×96 testsrc2, 24 fps, 4 s: both 96-frame identity and inverted-image metric streams parsed successfully. Identity VMAF 97.428607–100, PSNR 72 on all planes, SSIM 1. Inverted input VMAF 1.804338–3.694997, PSNR Y 6.005063–6.644487, Cb 5.621904–6.761087, Cr 4.839101–6.484955, SSIM −0.172365 to −0.035302. The inverted-image metrics are valid evidence, not an encoder quality pass.
- [Exact injected cases and valid controls](av1-full-scout-metric-domain.json). Local direct harness used exact source before/after with the exact cadence helper isolated. Pytest was unavailable locally; the added 14 parameterized cases are subject to full hosted CI.

No preset, encoder selection, or production deployment is changed. Inconclusive evidence is never treated as quality success.
