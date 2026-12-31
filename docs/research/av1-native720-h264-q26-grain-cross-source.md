# Q26 AV1 grain candidate: cross-source controls and actual bounded pilot

**Scope:** local neutral synthetic fixtures only; no automatic codec/preset selection, no production settings changes. Companion to the [Q26 grain refinement](av1-native720-h264-q26-grain-refinement.md).

![Cross-source decoded crops](av1-q26-grain-cross-source-crops.png)

![Cross-source control outcomes](av1-q26-grain-cross-source.svg)

## Same candidate, two further independent sources

P4/Q39/T0/QPC3/H2/TF0, film-grain=4 and denoise=0; x265 fast/Q26/LA14/FT2/pools2 exact comparison with native 720p60, four second window at 7s.

| Source | x265 bytes | AV1 bytes | Δ size | Original VMAF V0 / V1 Δ | Worst FR CAMBI Δ | Weak / negative local observations | Encode s | Local peak KiB | Outcome |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| motion60 | 1,636,517 | 1,635,690 | -0.051% | +2.280 / +2.269 | +0.000000 | 0 / 0 | 58.726 | 225,172 | Strict sampled pass |
| texture60 | 6,108,832 | 6,468,501 | +5.888% | +10.263 / +9.249 | +0.000000 | 0 / 0 | 92.180 | 244,148 | Reject size |

The moving-grid source passed fidelity and size, but the size margin is just 827 bytes (0.051%). The texture source had substantial fidelity gains but was 5.888% larger, so it remains rejected. These outcomes and the earlier low-contrast gradient failure disprove using one candidate indiscriminately. Even a high packet rate alone is not a reliable quality/size selection criterion.

## Actual bounded preview pilot (fixed candidate in lab only)

The adapter selected the measured P4 variant only in the local harness and appended its grain parameters; exact base preview/shared/full-scout modules, real FFmpeg/ffprobe, strict original and filtered gates, existing small-container thread policy, source/output timing and identity checks, and actual deadline were used. Local admission/semaphore/watchdog were simulated. The reference may use one filter thread in the small-container preview even though the observed production Q26 settings used two. The actual native720p60 Q26 per-candidate limit is 120s and total deadline 540s; Q28 uses 90s. The 90s in the previous research is a conservative target, not the Q26 encoder timeout.

- Outcome: quality_size_sample_evidence / quality_size_sample_only.
- Actual wall: 394.972 seconds; overall configured budget 540 seconds.

| Offset | Reference bytes | Candidate bytes | Δ size | Original VMAF V0 / V1 Δ | Original weak frames V0 / V1 | Worst FR CAMBI Δ |
|---:|---:|---:|---:|---:|---:|---:|
| 7 | 1,249,431 | 1,148,141 | -8.107% | 3.2866146583333338 / 2.3229673666666666 | 0 / 0 | 0.0 |
| 40 | 1,616,282 | 1,500,433 | -7.168% | 2.6024795083333334 / 1.6476667125000002 | 0 / 0 | 0.0 |
| 24 | 1,472,654 | 1,391,975 | -5.478% | 2.6207396416666664 / 2.275876733333333 | 0 / 0 | 0.0 |

No sample result establishes complete video quality or a live Railway memory guarantee. The actual pilot is not admission to production, and rejected or unverified cases remain on the existing path.

[Exact machine-readable results and sanitized commands](av1-q26-grain-cross-source-evidence.json).

## Explicit report-only entry point

For the bounded experimental candidate, reply to an eligible video with:

    /crftest adaptive --quality-first --reference 26 --grain-trial

This does not alter the active encoder or persisted preset. The extra flag requires exact native progressive H.264 8-bit limited BT.709 1280×720 at integer 60 fps, known origin and at least three distinct samples, CRF26 reference and quality-first mode. The ordinary adaptive command still uses its previous proposal. Every existing size, local fidelity, banding, cadence, memory and total deadline check applies, with no automatic trial fallback or activation. The native Q26 trial uses the existing 120s per-candidate and 540s overall limit.

## Exact proposed entry point validation

The proposed explicit command path (not the earlier lab monkeypatch) completed all three samples with the exact same reference and candidate byte counts (4,338,367 → 4,040,549 B), all filtered and original quality metrics, zero weak frames and no banding increase, in 396.028s out of the unchanged 540s overall deadline. Both local paths used the same real encoder/scout code and simulated only resource admission; this is still sample evidence, never activation.

Focused offline regression harness: 38 exact H.264 source scope cases, four explicit/default full gate paths, invalid mode/reference/source cases, 10 actual command parser/handler cases and 12 invalid options with no acquisition, plus the previous Q28 retry and quality-first cases. Code compiled; full hosted CI remains required.
