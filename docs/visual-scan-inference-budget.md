# Reserve real inference time in bounded thorough visual scans

![Observed production outcome and deterministic budget replay](assets/visual-scan-inference-budget.svg)

## Evidence, without media content

The deployed bot's aggregate Railway log on 2027-01-01 07:52:03 UTC reported:

```text
Visual NSFW thorough worker completed: scored=0/16 decoded=13 inference_errors=0 worker_peak_mib=145.5 decoder_peak_mib=56.4
Visual NSFW scan had no usable frames; using metadata
```

Thirteen valid frames had decoded; none reached a scored result. A deadline-exhausted inference is not a decode failure, and must never be interpreted as a confirmed safe/negative scan. No user media, filename or frame is included here.

The worker gives decoding and optional duplicate-replacement seeks a shared 15s process budget; previously it reserved only 2s nominally for cold ONNX runtime construction and inference, regardless of mode. If decoding was slow, the session could finish construction after the scoring deadline and return an empty list without an inference exception.

## Change

- Preserve the same 15s worker deadline, 17s parent watchdog, memory caps, cgroup admission, sequential decode/model execution, 16/8 sample maximum, thresholds and source policy.
- The thorough mode reserves 5s rather than 2s for model setup and scoring. Fast full scans retain all planned frames; slow scans still decode coverage-first, then use the existing model. Balanced remains unchanged.
- Report bounded aggregate extraction/runtime-inference duration and an explicit deadline-exhausted marker. Decoded-but-unscored results remain source-specific and are reported as `unavailable/incomplete`, with zero scores and the intended coverage, instead of `no_frames`; they do not impose a global retry cooldown. A true zero-decoded result is still `no_frames`. Partial negative results remain unavailable; affirmative evidence follows the existing policy.

## Deterministic timing regression

Mocked neutral RGB frames, a fake monotonic clock and deterministic stand-in inference latency isolate the scheduling behavior; **these are not ONNX accuracy or Railway speed measurements**.

| Case | Decoded | Scored | Outcome |
|---|---:|---:|---|
| Former nominal 2s reserve, 0.85s seek and 4.2s setup | 13 | 0 | unavailable |
| Proposed thorough 5s reserve, same synthetic delays | 10 | 10 | unavailable (incomplete negative out of 16) |
| Fast thorough (0.05s seek, 1s setup) | 16 | 16 | full coverage |

Five targeted regressions include a real local subprocess with synthetic aggregate output (not actual inference) to verify decoded/no-score versus zero-decodes and subsequent-job eligibility. No model download or private media needed. Real Railway stage times must be observed after a safe deployment before claiming operational improvement.