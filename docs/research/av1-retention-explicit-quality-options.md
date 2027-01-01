# Explicit report-only retention alternatives

The existing authorized `/crftest retention` command remains report-only. Its default candidate Q43.75 and two VMAF workers are unchanged. An explicit, allowlisted candidate and worker count can now be selected:

```text
/crftest retention --offset 16 --candidate q40 --metric-workers 1
```

Reply to authorized supported media, or supply an authorized local path. Only `q43.75` and `q40` are accepted; worker count is exactly 1 or 2. This does not change the active encode or preset, add work to the queue, or relax source eligibility, exact frame/cadence/color proofs, size/quality gates, 768 MiB conservative optional-tool admission, or the existing 35s metric/80s candidate/210s overall deadlines. A missing or mismatched reported selection fails closed. Slow/incomplete runs remain inconclusive.

![Actual measured report values (illustrative rendering, not a Telegram screenshot)](av1-retention-explicit-quality-options.svg)

## Direct local end-to-end replay of the new options

The actual updated preview runner was invoked on the verified synthetic B center 4–8s source with `candidate_profile="q40", metric_workers=1`, without overriding the candidate command or VMAF graph. The local lab executes real FFmpeg 8.1.3/SVT 4.3 tools sequentially with simulated admission; all production per-command and overall timeouts in the runner were left unchanged. The underlying gate and report formatter were the actual new code.

- 77,151 → 64,308 bytes (16.65% less); dual mean VMAF +6.551/+7.567.
- Exact source witness `8a45cbcffbee6e9890f1ef54af6f73787d524a80ed25cf5493d8b1017fedca09`; both models zero weak frames, all local metric windows nonnegative, full-reference CAMBI passed, cleanup verified.
- Peak local per-tool metric RSS 376,748 KiB; candidate encode 397,252 KiB. This is not aggregate container memory or permission to lower the admission floor.
- Actual formatted report explicitly identifies Q40 and one worker, passes the sample gate and says the active encoder/preset remains unchanged.

[Raw actual replay JSON](av1-retention-explicit-quality-options.json). See the [measured independent worker-count comparisons and continuous clips](https://github.com/Ammmae0x/Enc-v2/blob/d8f2c976bd7c8c958b7b5f2a2d343ad5043fcee1/docs/research/av1-flat-art-retention-holdout.md): across eight exact metric replays, one worker reduced peak local metric-process RSS by 27.26–33.49%, with identical frame arrays. Results are source-scoped synthetic evidence. No global preset or Railway-runtime quality/size/RAM claim.
