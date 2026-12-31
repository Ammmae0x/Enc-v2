# Choose the actual measured x265 reference in adaptive AV1 preview

![Explicit reference selection and actual reference parity checks](av1-adaptive-explicit-reference.svg)

The bot has observed both x265 CRF26 fast/lookahead14/filter_threads2 and CRF28 fast/lookahead12/filter_threads1. Comparing only with CRF26 can mislead a user whose effective encoding reference is CRF28. This is an **explicit report-only** alternative, not automatic detection or activation, and not a live configuration change.

- `/crftest adaptive` and `/crftest adaptive --full` retain CRF26 and all existing routes.
- `/crftest adaptive --full --reference 28` (or omit `--full` for quick) selects the actual measured alternate x265 CRF28/LA12/FT1 reference; the candidate remains unchanged. Only native HEVC8 progressive square-pixel 854×480 at exact integer24 or 1280×720 at exact integer30, one non-attached selected stream, matching raw/top clock, tv/left, absent unmeasured color tags and zero origin qualify. Unsupported 28 requests are declined, not silently compared to 26.
- CRF28 retains verified-frame FFV1 extraction; no newly broadened direct-source path. The command retains the existing single-reference preview deadline, memory admission and strict quality/size/speed gates. Invalid/repeated options are rejected before media acquisition.

## Measured reference checks

Two neutral generated 12-second native HEVC8 sources; four-second seek at 4s. The actual extracted preview command builder and established FFV1 stage match the independently constructed direct effective reference argv, verified with pinned FFmpeg8.1.3. Both references retain exact encoded packet signatures, output byte sizes, normalized decoded timestamps and stream metadata within each stage/direct pair.

| Scope | Reference | Stage bytes | Direct bytes | Exact PTS | Metadata |
|---|---|---:|---:|---:|---|
| 854x480p24 | CRF26 / LA14 / FT2 | 431,175 | 431,175 | 96/96 | exact |
| 854x480p24 | CRF28 / LA12 / FT1 | 334,123 | 334,123 | 96/96 | exact |
| 1280x720p30 | CRF26 / LA14 / FT2 | 1,082,012 | 1,082,012 | 120/120 | exact |
| 1280x720p30 | CRF28 / LA12 / FT1 | 837,868 | 837,868 | 120/120 | exact |

The reference file size difference between CRFs is expected; neither output is evidence of equal quality between CRFs. Actual extracted preview entrypoint controlled tests exercised all eight native clock/full/reference combinations and five invalid/unmeasured requests that stopped before launching media processes. New repository tests exercise the command handler, invalid options without source acquisition, exact runtime reference argv, unchanged candidate, and no Apply or persistence.

Compare the independent full-source [720p30 motion](av1-native720p30-hevc8-motion-dual-frontier.md) and [480p24 distinct](av1-native480p24-hevc8-distinct-dual-frontier.md) reports; both recorded zero strict passes in their eight candidate/reference comparisons. No codec gate change or deployment.

[Raw generated-media and controlled checks](av1-adaptive-explicit-reference.jsonl).
