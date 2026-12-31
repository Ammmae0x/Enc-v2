# Full-reference CAMBI evidence consistency

![Actual controls and reproduced false pass](av1-full-reference-cambi-consistency.svg)

The full-fidelity quality-first preview already rejected non-finite CAMBI and mismatched source banding, but accepted a mathematically inconsistent full-reference value. In a direct local reproduction, reference distortion 2/source 1/FR 1, candidate distortion 5/source 1/FR 0, with all five other metrics identical, incorrectly produced `full_sample_passed`. [Netflix's implementation](https://github.com/Netflix/vmaf/blob/master/libvmaf/src/feature/cambi.c) computes added banding as the positive difference of distorted and source scores and can cap reported values independently. The fixed standalone CAMBI graph uses the default cap of 1000 (not the VMAF v1 model-specific cap). The parser now rejects values below the positive difference or above distorted banding, and rejects values above that difference below the cap. A 2×10⁻⁶ allowance covers the six-decimal JSON precision only; no existing banding or quality acceptance threshold is changed.

Six actual full-VMAF + CAMBI comparisons on neutral 480p24 motion, flat colour and dark-gradient source controls (identity and altered): 576 frame rows, exact unchanged parsed rows and complete decisions; maximum residual 0.00000100. No production sample used. Ten malformed-side direct controls and five valid/rounding/clipping cases pass. Hosted full CI validates the updated realistic mocked integration fixtures; no production setting or activation.

[Measured raw evidence](av1-full-reference-cambi-consistency.json).
