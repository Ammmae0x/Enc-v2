# Bounded first-window portrait AV1 size retry

![Actual integrated first-window retry, final sample measurements](av1-portrait-size-retry.svg)

## Scope and fail-closed behavior

The report-only full preview may retry **once**, only when the first verified 1080×1920 H.2648 integer-30, zero-origin stage is 406×720 with the existing exact SAR/PTS/raw SHA witnesses, actual visual span ≥600 seconds, candidate P8/CRF38.25/Tune4/QPC0 is larger than the reference **and** faster. It discards the first candidate, keeps the already measured x265 reference and lossless stage, checks source identity and memory admission again, and tries the independently measured P8/CRF41 candidate. All subsequent windows use the same final CRF41 recipe; no row or quality metric from the discarded candidate counts toward admission. Full size, encoder speed, shared PSNR, five-metric and weak-frame checks, elapsed-budget and source checks remain authoritative. A failed later window, failed retry or nonpositive projected net still rejects. Short/quick and all other source paths are unchanged. No production settings, codec activation, or deployment change.

## Actual integrated entrypoint (600-second neutral input)

FFmpeg 8.1.3 / SVT-AV1 4.3.0, two-CPU affinity, local modeled 1 GiB headroom, `testsrc=s=1080x1920:r=30:d=600` with `eq=contrast=0.81:brightness=-0.03:enable='between(t,150,450)',noise=alls=5:allf=t+u:all_seed=45271,setsar=1`, H.264 ultrafast CRF20 GOP120 2 threads. Actual full preview selector with no recipe override; no private media. At offset 300s initial P8/CRF38.25 candidate was 30,701 B vs 28,696 B (+6.99%), encode 1.031s vs 1.643s. It failed size, so one retry reused the stage and reference.

| Offset | x265 B | Q41 B | x265 s | Q41 s | Full fidelity |
|---:|---:|---:|---:|---:|---|
| 300 | 28,696 | 28,044 | 1.643 | 0.997 | PASS, 0 weak |
| 90 | 29,010 | 25,386 | 1.595 | 1.062 | PASS, 0 weak |
| 510 | 29,142 | 26,317 | 1.539 | 1.073 | PASS, 0 weak |

Worst 1-second candidate-minus-reference metric mean (all nonnegative):

| Offset | VMAF | SSIM | PSNR Y | PSNR Cb | PSNR Cr |
|---:|---:|---:|---:|---:|---:|
| 300 | +0.815910 | +0.000406 | +4.719698 | +5.072262 | +4.700649 |
| 90 | +0.520843 | +0.000281 | +4.895798 | +5.289254 | +5.158180 |
| 510 | +0.708071 | +0.000339 | +5.339731 | +5.242449 | +5.477852 |

Probe elapsed **29.664s**, conservative projected net **+40.247s**, `full_sample_evidence` / `sample_only`. Four AV1 and three reference encoder invocations; the discarded encode and its witnesses are fully charged to elapsed preview overhead. All 3 final sample windows completed the existing exact source/reference/candidate PTS, SAR and stage SHA gates; scratch was empty after completion. This is not a full-video speed or fidelity guarantee and not a Railway memory benchmark. Q41 is a measured fallback proposal only.

## Regression coverage

Ten isolated controlled cases: first size-only retry (fixed CRF41 for all final windows), later-size rejection, first candidate too slow, retry size rejection, retry quality rejection, cancellation cleanup, source mutation, discarded cost causes overhead rejection, quick and short no retry. Syntax checked and actual integrated entrypoint verified. Full repository CI required.
