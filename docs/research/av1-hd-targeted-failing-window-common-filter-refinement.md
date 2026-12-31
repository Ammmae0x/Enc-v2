# HD targeted failed-window refinement: common-filter pixel parity

![Measured targeted decisions](av1-hd-targeted-failing-window-common-filter-refinement.svg)

![Actual decoded crops](av1-hd-targeted-failing-window-common-filter-refinement-actual-crops.svg)

Test only the failed windows of the prior actual HD preview (pan 20s and grid 12s). Preserve exact source/stage/input/reference bytes, packet signatures and original/filtered pixel hashes. Compare original-scale encoding changes to a new common-filter candidate with independently exact raw candidate input hashes matching the x265 expected filter domain. Both full original and filtered metric domains remain separate, with both VMAF models, local five-metric gates and original FR CAMBI. No threshold relaxation.

| Source/offset | Candidate | Size Δ | Original VMAF Δ V0/V1 | FR CAMBI mean/worst Δ | Local weak/negative | Verdict |
|---|---|---:|---|---|---:|---|
| pan 20s | Original scale-only P4Q34 TF0 | +0.206% | +2.918/+2.945 | +0.00040434/+0.00161737 | 0 | SIZE |
| pan 20s | Common filter P4Q35.5 | -20.916% | +2.317/+2.332 | +0.00140056/+0.00314523 | 0 | BANDING |
| pan 20s | Common filter P4Q34 | -6.448% | +2.811/+2.800 | +0.00021145/+0.00046650 | 0 | BANDING |
| grid 12s | Original scale-only P3Q33.5 | -0.245% | +2.435/+2.529 | +0.00000000/+0.00000000 | 0 | PASS |
| grid 12s | Common filter P4Q35.5 | -20.506% | +1.792/+1.869 | +0.00000327/+0.00001307 | 0 | BANDING |
| grid 12s | Common filter P4Q34 | -3.639% | +2.077/+2.217 | +0.00000623/+0.00002493 | 0 | BANDING |

No targeted pass establishes full preview or production qualification. The tentative HD code remains unmerged until a measured complete trial succeeds. [Raw measurements](av1-hd-targeted-failing-window-common-filter-refinement.json).
