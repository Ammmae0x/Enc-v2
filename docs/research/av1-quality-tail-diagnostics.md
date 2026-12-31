# Quality-first weak-frame diagnostics

![Actual controlled full-fidelity decision](av1-quality-tail-diagnostics.svg)

The independent original-detail holdout in #1075 had two SVT settings with improved mean VMAF, smaller files and all nonnegative local blocks, but five weak VMAF frames each. Both were correctly rejected. A governed AOM trial also had local chroma losses. A rejection count alone does not identify which aligned decoded frames or blocks to examine.

The full paired scout now retains the **three worst weak frames** (zero-based decoded-frame indices within the four-second sample, delta ascending then frame index), plus exact zero-based negative one-second block indices for all five metrics. The total weak-frame count and strict gate remain unchanged. Exact -2.0 is not a weak-frame failure; less than -2.0 is. The report displays filtered and original-scale diagnostics separately, and only in explicit Quality-first mode. No extra subprocess, source inspection, settings, activation, or unbounded output is added.

**Controlled actual decision:** 96 paired metric rows, 24fps, mean VMAF delta +3.630208, worst one-second VMAF delta +3.333333; 4 weak frames, ranked examples #24, #26, #49; negative Cr blocks 1 and 3; REJECT. The example is controlled input to actual parser, not real video telemetry. Existing source/metadata, alignment, local fidelity, deadline and memory gates remain strict.

[Actual controlled parser result](av1-quality-tail-diagnostics-controlled-result.json) · [11 controlled source-function regression checks](av1-quality-tail-diagnostics-controlled-tests.jsonl).
