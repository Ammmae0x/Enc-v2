# AV1 preview candidate identity witness

![Measured controlled fault-injection outcomes](av1-preview-candidate-identity.svg)

**Correctness, not production codec admission or a throughput measurement.** The preview already checks the original source and temporary x265 reference identity. The temporary AV1 candidate could be replaced with another file of identical size between encode completion, cadence verification, PSNR and full quality evaluation. That would mix inconsistent evidence. A controlled entrypoint reproduction injected eight replacement/deletion cases; seven retained an affected evidence row before this fix and five returned a definite quality rejection for the replaced/removed candidate.

The fix captures candidate identity (device, inode, size, nanosecond mtime and ctime) immediately after encoding. Use that captured size. Check both the candidate and reference in one filesystem worker after the candidate witness, paired scout and full-quality operation, including their error exits, and before starting full fidelity after the status callback. If a file no longer matches, mark the preview inconclusive and discard only the affected row. On verified long-portrait size retry, each fresh candidate gets its own identity. Stable comparisons and the source-change behavior are unchanged.

| Controlled case | Before | Retained rows | After | Retained rows | Scratch clean (both) |
|---|---|---:|---|---:|---|
| Replace during PTS witness | local_full_quality | 1 | candidate_changed | 0 | yes |
| Replace + witness error | preview_unavailable | 0 | candidate_changed | 0 | yes |
| Replace during PSNR | local_full_quality | 1 | candidate_changed | 0 | yes |
| Replace + PSNR error | preview_unavailable | 1 | candidate_changed | 0 | yes |
| Replace before full fidelity | local_full_quality | 1 | candidate_changed | 0 | yes |
| Replace during full fidelity | local_full_quality | 1 | candidate_changed | 0 | yes |
| Replace + full fidelity error | full_quality_unavailable | 1 | candidate_changed | 0 | yes |
| Delete during full fidelity | local_full_quality | 1 | candidate_changed | 0 | yes |
| Unchanged control | local_full_quality | 1 | local_full_quality | 1 | yes |

Nine scenarios were run against both actual extracted entrypoints (18 runs), using controlled media subprocess/witness/metric callbacks and real temporary files. Mutation was a same-size atomic replacement or deletion, not a fake size change. Earlier source and reference checks remain; no extra media processes, changed quality thresholds or live configuration. The new pytest suite exercises the same fault paths, including error returns and an unchanged control. No current production incident is claimed.

[Raw controlled-test outcomes](av1-preview-candidate-identity.jsonl).
