# AV1 preview — selected stream metadata integrity

![Controlled before/after policy evidence](av1-preview-stream-integrity.svg)

The report-only adaptive preview and paired PSNR scout previously accepted explicit contradictions between the flattened MediaProfile and selected raw FFprobe stream. A wrongly described stream could launch a disposable AV1 job or supply quality comparison evidence outside its measured geometry or precision. The raw stream may be absent for older metadata-only callers; that remains compatible.

On actual input/sample profiles, the new consistency check rejects explicit mismatches in width, height, codec, pixel format, reported bit depth, HDR, field/rotation, attached-picture layout and unsupported SAR. It is deliberately **not** called on the temporary projected downscale shape: an actual 1920×1080 source must not be mistaken for a contradictory 1280×720 output projection. Exact portrait-stage SAR 405:406 remains supported, and all previous cadence, headroom and full-quality checks remain.

## Evidence

Eight controlled raw contradictions were accepted before and rejected after by the real extracted functions: preview recipe, shared source witness and shared candidate witness (24/24 decisions). Matching and legacy missing metadata controls remained accepted. New test cases also cover reference witness and direct-source eligibility, and assert HD source projection still works. 37 isolated exact-function regression cases passed locally (parametrized fixture functions executed in a minimal standard-library harness); hosted pytest runs the actual tests. This is controlled policy evidence, **not an observed production failure or new speed/quality benchmark**.

No codec, preset, settings, threshold or deployment change. A non-rejecting PSNR scout still cannot admit a codec.
