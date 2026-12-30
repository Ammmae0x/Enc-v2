# Reject ambiguous AV1 preview quality evidence

![Measured fault-injection outcomes](av1-unique-scout-stats.svg)

## Problem and change

The report-only shared PSNR scout previously searched for the first syntactically valid frame number and collected only syntactically valid required metric tokens. A contradictory second frame number or malformed duplicate metric could be ignored. The full fidelity scout used ordinary `json.loads`, which gives the last value to duplicate object keys. A duplicate lower VMAF value could therefore be silently overwritten by a later value. These are controlled malformed-stats fault injections, **not** an observed production incident or a claim that a remote source can write trusted stats files.

The full parser now rejects duplicate JSON object keys instead of interpreting ambiguous evidence. The shared parser counts all required frame-number and PSNR tokens including malformed/empty duplicates, requires exactly one bounded decimal frame index and exactly one valid token per required plane, and retains the existing finite/zero-MSE infinity rules. The input byte/frame limits, chronological alignment, local quality gate and weak-frame threshold are unchanged; valid metrics remain identical. Existing entrypoint behavior treats invalid evidence as inconclusive/rejected, with no positive sample claim or automatic admission.

## Actual local fault-injection results

| Injected contradiction | Before | After |
|---|---|---|
| Full JSON earlier VMAF 80 then duplicate 95 | `full_sample_passed` | Reject ambiguous object |
| Full JSON frame number 999 then duplicate expected 0 | `full_sample_passed` | Reject ambiguous object |
| Full JSON duplicate metrics object | `full_sample_passed` | Reject ambiguous object |
| Shared PSNR expected `n:1` plus conflicting `n:999` | `full_evidence_required` | Reject invalid frame |
| Shared PSNR malformed duplicate `n:bad` | `full_evidence_required` | Reject invalid frame |
| Shared PSNR empty duplicate `n:` | `full_evidence_required` | Reject invalid frame |
| Shared PSNR malformed duplicate `psnr_y:bad` | `full_evidence_required` | Reject invalid frame |
| Shared PSNR empty duplicate `psnr_y:` | `full_evidence_required` | Reject invalid frame |

Control: valid synthetic five-metric/PSNR evidence gave exactly equal decision objects before and after. Strict JSON parsing yielded exactly equal parsed objects on five actual locally generated VMAF JSON files (1,500 rows; not all five features in these older artifacts). The isolated actual shared scout entrypoint rejected a conflicting frame and cleaned its scratch directory; the actual full-quality reader/decision rejected a duplicate VMAF value. These tests measure evidence integrity, not encode throughput or production memory. Full CI covers valid and malformed cases, existing perfect-plane infinity handling, and current preview behavior. No production codec, settings, queue, admission or deployment change.
