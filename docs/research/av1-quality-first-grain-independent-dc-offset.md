# AV1 grain-independent controls: the DC-offset brightness trap

![Measured scores and actual decoded crops](av1-quality-first-grain-independent-dc-offset.svg)

Follow-up to [keyframe and decoder checks](av1-quality-first-grain-keyframe-qindex.md). Use the exact same 8-second native 854×480p24 synthetic gradient and x265 Q26 reference. All six source/reference packet signatures and metric means match. The first two candidates test grain denoise off and grain-free variance boost; the next three are controlled common-filter comparisons at P5 Q30 Tune1, QPC3, TF0, fixed-Q-index mode2 keyframe offset −36. The only encoder option difference between DC default and DC−16 is `luma-y-dc-qindex-offset=-16`. The second decoder rerun uses the same signed offset and the AV1 packet signature, byte count, decoded SHA-256, both model means, and complete quality comparison match exactly. See the [official SVT parameter guide](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.3.0/Docs/Parameters.md). These are measured negative controls, not recommended settings.

| Recipe | Size Δ | VMAF Δ V0/V1 | Y PSNR Δ | Weak V0/V1 | FR CAMBI Δ mean / worst |
|---|---:|---|---:|---|---|
| Grain4 denoise0 | -27.627% | +1.672/+3.559 | +0.838 | 0/0 | -0.131743/-0.001340 |
| No grain · Q28 variance boost3 | +154.818% | +3.723/+5.001 | +1.585 | 0/0 | +0.808147/+1.129165 |
| No grain · Q30 common filter, DC default | -30.925% | +3.037/+2.756 | +0.606 | 0/0 | +0.801859/+1.083379 |
| No grain · Q30 common filter, DC −16 | -30.785% | -0.400/-6.677 | -24.691 | 65/163 | +0.509416/+0.861316 |
| DC −16 · second decoder (libaom) | -30.785% | -0.400/-6.677 | -24.691 | 65/163 | +0.509416/+0.861316 |
| No grain · lower Q26, DC default | -2.180% | +3.472/+3.278 | +0.691 | 0/0 | +0.827158/+1.173856 |

The grain-denoise0 candidate improves size with grain synthesis on but retains the grain-disabled banding failure (FR CAMBI mean +0.726956 and worst second +1.188817). Grain-free variance boost is much larger and still introduces banding. The DC offset test produces a visible luma shift and large loss on the exact paired original target, even with otherwise similar bytes. Returning to DC default fixes the shift but does not pass the original-reference banding gate. Lowering CRF from 30 to 26 nearly consumes all compression budget without resolving banding. Actual crops are the exact same frame/region and their RGB means are measured directly. No deploy, no preset changes.

[Raw evidence](av1-quality-first-grain-independent-dc-offset.json).
