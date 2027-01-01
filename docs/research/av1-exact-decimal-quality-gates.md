# Exact decimal quality gates

![Controlled boundary regression evidence](av1-exact-decimal-quality-gates.svg)

This fixes the existing sampled fidelity decision, not the encoder or recipe. libvmaf emits decimal metrics; subtracting binary floats can turn an exact permitted boundary into a failure: 62.4 − 64.4 becomes −2.000000000000007, and compensated local SSIM/CAMBI differences become tiny negative/positive numbers. The tests use explicit synthetic JSON metrics, not assertions about real-video quality. Use decimal differences and exact window sums for decisions, converting only the report to its existing JSON-compatible floats.

| Boundary | Previous | Corrected |
|---|---|---|
| VMAF V0 and V1 exactly −2.0 with a positive second | 2 false weak-frame rejections | Both pass |
| SSIM local sum exactly 0 | False negative window | Pass |
| Full-reference CAMBI local sum exactly 0 | False increased banding | Pass |
| Four controls: genuine losses exceeding −2 or nonzero local regression | Reject | Reject |

Before: targeted tests **4 failed, 4 passed**. After: **109 passed** in the full focused file, strict resource/thread warnings, changed-file CI Ruff selections passed. No nonzero regression is tolerated. No model, resolution, memory floor, preset, or production selection changed.

A local synthetic 240-frame/60fps dual-model banding decision (25 alternating repetitions, including JSON parsing) measured median 3.026224 → 5.620616 ms; max 5.766476 → 7.187189 ms. This is isolated scoring CPU time, not end-to-end preview or production latency. The strict numeric decision is worth the small local cost.
