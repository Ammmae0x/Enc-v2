# Explicit 25fps original-display retention report

![Actual patched 25fps report and decoded source evidence](assets/av1-retention-25fps-reference-report.svg)

This is an **opt-in report-only** extension of the existing original-display retention command. Nothing changes normal encoding, automatic codec selection, active presets, queue order, or deployment. The original `/crftest retention --offset 16` behavior remains 30fps, x265 Q28/LA12, SVT-AV1 P4 Q43.75 and two metric workers.

For an explicitly authorized 25fps source, the owner can request:

```text
/crftest retention --offset 4 --fps 25 --reference q26-la14 --metric-workers 1
```

Reply to the authorized source video or add the existing accepted local path. Exactly these fixed options are supported:
- `--fps 25` or `30`; no implicit cadence conversion, auto-select, rational or variable-rate relaxation.
- `--reference q28-la12` (existing fixed reference) or `q26-la14` (fixed reference observed on Railway at 2027-01-01 07:16:40 UTC: x265 fast Q26, LA14, pools2, frame-threads1, two filter threads). This is not automatic discovery of the active profile. The selected reference has a four-second GOP at the requested cadence.
- `--candidate q43.75` or `q40` and `--metric-workers 1` or `2` remain unchanged.
- Report identity includes both selected profiles, exact frame rate and frame count, and fixed reference parameters. Mismatched evidence is not reported as a pass.

The 25fps direct offset proof is admitted only by the special retention source stage, not generic AV1 direct-source eligibility. Exact original/stage pixel hashes, normalized decoded PTS, strict display color and profile, dual VMAF, local chroma/SSIM/PSNR, FR CAMBI and size gates are unchanged. The fresh 768 MiB optional admission floor, 210s total stage ownership and individual tool deadlines (40s reference, 80s candidate, 35s metrics) remain unchanged. A failed, timed-out, incomplete or wrong-cadence sample never activates a codec.

## Actual patched runner proof (local synthetic source)

An independent 1080p25 flat-color moving-card fixture has 300 decoded frames and the exact witness `99b9d7ea6c1a196c79e6b226738be58a35b0f2ea8a5600a62fc455d828035f94`. The actual patched runner (not monkey-patched cadence or decision functions) executed the 4–8s sample with an isolated local FFmpeg subprocess harness, fixed Q26/LA14 reference and Q43.75 AV1 candidate, one VMAF worker. The real report formatter labeled 25fps/100 frames, Q26/LA14, Q43.75 and one worker and rendered a pass.

| Measured evidence | Result |
|---|---:|
| x265 / AV1 video-only bytes | 94,989 / 42,142 |
| Size savings | 55.63% |
| Mean VMAF v0 / v1 delta | +5.083 / +5.532 |
| Weak frames, both models | 0 / 0 |
| Negative local metric-window cells | 0 |
| Full-reference CAMBI | pass |
| Reference / candidate encode seconds | 7.181 / 15.774 |
| Peak metric-child RSS, prior two-worker lab / patched one-worker | 511,848 / 360,440 KiB |

The one-worker run retained exact measured aggregate quality deltas and file sizes compared with the prior two-worker lab. This does not claim identical raw per-frame metric arrays in this experiment. The one-worker metric invocations finished in 21.736, 10.308, 23.266 and 11.205 seconds, each within the unchanged 35-second bound.

A separate continuous 12-second lab on the same independent source (300 frames) yielded 273,986 → 123,347 B (−54.98%), all three adjacent strict windows passed, both models had zero weak frames and no local metric or banding regression. The earlier [fine-line continuous independent source](av1-fine-line-scroll-continuous-current-reference.md) also passed at 25fps (−29.61%) and stage-only nonzero offset witnesses. Those are distinct synthetic source-family evidence; not Railway service memory, not private media, and not a guarantee for other sources or full user videos. No automatic AV1 activation follows these results.

[Raw measured data](av1-retention-25fps-reference-report-proof.json).
