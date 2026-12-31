# AV1 VMAF trial — square-pixel source scope

![Controlled admission comparison](av1-trial-square-pixel-scope.svg)

The measured exact trial was scoped to 1920×1080 square-pixel progressive material. Coded width and height do not establish display geometry: e.g. an explicit 4:3 sample aspect ratio on 1920×1080 represents 64:27 rather than 16:9. The AV1 recipe is not validated for this source shape. The adaptive-preview recognizer already treats explicit non-square primary SAR as outside its native shape scope.

The prior trial recognizer admitted explicit 4:3 and 2:1 raw stream SAR and conflicting flattened 3:4 SAR, even under the cadence-specific template. It now refuses known non-square / unsupported SAR for these measured templates; the existing fallback/reference path stays available. Missing or unknown SAR (including 0:1) and square pixels remain compatible.

Reproduction: run `tests/test_av1_vmaf_trial_policy.py::TestTrialPolicy::test_known_anamorphic_pixels_do_not_admit_square_pixel_trial` (eight controlled cases, three templates each). Before/after isolated exact recognizer fixture confirms three explicit contradictions accepted before and rejected after, with three compatible controls unchanged. This is a policy regression test; not a visual-quality benchmark or a new performance claim.
