# HD scale-only stage: verified original and filtered quality domains

![Measured dual-domain quality](av1-hd-single-stage-original-and-filtered-quality.svg)

![Actual decoded crops](av1-hd-single-stage-original-and-filtered-quality-actual-crops.svg)

Repeat the prior combined scale-only stage on both exact controlled 1080p H.264 pan and text/grid sources. Preserve known exact stage and encoder-input frame hashes, 120 matching timestamps, byte counts, packet signatures and prior original V0 metrics. Extend with both VMAF models, five local fidelity metrics against separate scale-only and common-filter targets, and full-reference CAMBI on original V0. The initial invalid filtered alias experiment is excluded; restored common filter and asserted it contains hqdn3d only in the common-filter target. Reference metric means and comparisons are demonstrably distinct. No runtime preset, deployment or production change.

| Source | Size Δ | Original VMAF Δ V0/V1 | Filtered VMAF Δ V0/V1 | Weak original + filtered | Negative windows original + filtered | FR CAMBI mean/worst Δ | Verdict |
|---|---:|---|---|---|---|---|---|
| pan offset 3s | -5.610% | +2.835/+2.621 | +2.815/+2.605 | 0/0 + 0/0 | 0/0 + 0/0 | +0.000000/+0.000000 | Sample pass |
| grid offset 3s | -6.525% | +2.458/+2.195 | +2.444/+2.172 | 0/0 + 0/0 | 0/0 + 0/0 | +0.000001/+0.000004 | Reject |

These are two separately controlled 4s windows, not a full preview. Further source scope, timing, reference color/metadata, staging and resource validation is required before any optional HD quality-first proposal. [Raw dual-model evidence](av1-hd-single-stage-original-and-filtered-quality.json).
