# AV1 comparison evidence map

![Measured preview pipeline and source-family results](av1-evidence-map.svg)

Snapshot: 2026-12-31 (UTC).

This index separates three different achievements: faster **comparison/staging**, strict **full-file results on specific neutral fixtures**, and **report-only sampled evidence**. None is an authorization to replace the active encoder or a universal promise of better quality. All comparisons use the effective x265 CRF26 reference described by the individual reports, not the nominal web CRF28. Local process RSS is not Railway container RAM.

## Navigation: what was measured and what it proves

| Area | Exact measured scope | Result and limit | Detailed evidence |
|---|---|---|---|
| Faster shared lossless stage | 1920×1080 H.2648 25/30/exact 30000/1001 → 1280×720 | Actual preview elapsed reductions ~11.8–31.6%; matching bytes, decoded PTS, raw SHA and equivalent reject verdicts | [Verified HD preview](av1-hd-verified-preview.md) |
| Faster portrait stage | 1080×1920 H.2648 25/30/exact 30000/1001 → 406×720 SAR405:406 | Exact sample geometry/hash and unchanged metric gates; 25/29.97 actual fixture elapsed reductions 9.5–34.1%; not an AV1 quality claim | [25fps](av1-portrait25-verified-preview.md), [29.97fps](av1-portrait2997-verified-preview.md), [HD overview](av1-hd-verified-preview.md) |
| Native HEVC10 480p24 | 854×480 integer24, P7/Q32.5/T1/QPC2 | Two full fixtures pass (18.61–22.97% faster, 8.50–13.16% smaller); third fails quality/size. Actual 60s preview rejects net overhead. | [P7 candidate and counterexample](av1-native480p24-p7-governed.md) |
| Long verified portrait proposal | 1080×1920 H.2648 integer30, P8/Q38.25/T4/QPC0, full span ≥600s | Two 600s cases pass three full sample windows in earlier measurements; later rerun correctly rejects overhead. A different full fixture rejects size. | [Long preview](av1-long-portrait-p8-preview.md), [CRF tradeoffs](av1-portrait-alternate-crf.md) |
| One first-window size retry | Same exact verified portrait family, P8/Q41 only after initial faster-but-larger result | Real 600s distinct input: 3/3 final sample windows, 30.29–39.34% faster and 2.27–12.49% smaller; +40.247s conservative net projection including discarded candidate, no full-video guarantee | [Integrated size retry](av1-portrait-size-retry.md) |
| UHD lossless staging research | 3840×2160 H.2648 → 720p | Faster stage/comparison, but measured candidate cases fail strict chroma or size/SSIM; no broader production qualification | [UHD stage](av1-uhd-verified-lossless-stage.md) |
| Distinct 720×1280 higher-CRF follow-up | 720×1280 H.2648 integer30, P8/Q42–44 | Three strict full-file passes on one distinct 60s fixture. Q42 23.58% faster, 1.13% smaller; motion screens reject. No generalized source admission. | [Higher-CRF convergence](av1-portrait720-distinct-crf.md) |
| Small portrait strict frontier | Native 406×720 SAR1:1; separate 540×960 H.2648 integer30 → 406×720 | 1/17 candidates passed strict full-file criteria: 540×960 distinct P8/Q44 was 25.74% faster, 2.21% smaller, no weak frames; all native and motion cases rejected. Report-only research. | [Small portrait measurements and visual](av1-small-portrait-frontier.md) |
| Native 854×480 H.2648 integer24 frontier | 60s motion and distinct neutral fixtures, LP1/H4/LA8 | 1/8 passes: distinct P7/Q32.5/T1/QPC2 29.65% faster, 8.47% smaller, 19.26% lower local peak RSS; motion and seven candidates reject. Long verification pending. | [Measured table and visual](av1-native480p24-h2648-frontier.md) |
| Exact long 540×960 verified portrait preview | Native H2648 integer30 zero-origin full only ≥600s → witnessed 406×720 | 3/3 full samples 26.48–37.74% faster, 5.06–6.97% smaller, zero weak; motion same candidate rejects Y/Cr PSNR. No default change. | [Actual preview evidence](av1-portrait540-long-preview.md) |
| Exact long native 854×480 H2648 integer24 | Progressive SAR1:1, zero-origin full ≥600s; FFV1 stage | 3/3 full samples 25.36–37.15% faster,16.21–19.86% smaller, zero weak; motion same candidate +20.29% bytes rejected at first sample. Existing fallback otherwise. | [Actual full preview evidence](av1-native480p24-h2648-long-preview.md) |
| AV1 optional probe watcher snapshot | Media sampling, CRF test, target-size sample | Controlled explicit 1GiB admission + general 2GiB observation, subsequent 127 MiB pressure: 3/3 old completed; 3/3 corrected stop/reap. No thresholds changed. | [Controlled watcher proof](av1-admission-snapshot-watcher.md) |
| AV1 explicit raw cgroup polling | Six bounded AV1 tool paths, generic watcher unchanged | Four controlled scenarios: raw 84MiB vs adjusted 284MiB, missing limit, incomplete stat, read error; 4/4 old completed, 4/4 corrected stop/reap. No threshold change. | [Raw polling proof](av1-raw-memory-watcher.md) |
| AV1 trial raw selected stream rate validation | Opt-in ordinary/low-worker and exact integer30 cadence trial | Controlled flat30 vs raw60/30.001/avg60 reject; raw29.97 retains ordinary but rejects exact cadence; consistent and absent raw fields unchanged. | [Policy comparison](av1-raw-rate-trial-admission.md) |
| AV1 trial raw selected source corroboration | Exact opt-in H2648 SDR trial; no new floor | Controlled flat1080 H2648 vs explicit raw UHD/HEVC/10bit/HDR/rotation/attached-picture: 8/8 reject; exact and absent controls retained. | [Controlled policy proof](av1-raw-primary-trial-scope.md) |
| Output MediaProfile failed ffprobe integrity | Known nonzero exit and partial JSON | Controlled AV1 exit1/−9 and H264 exit1 previously accepted, now strict rejects/nonstrict empty; exit-zero unchanged; do not retain partial cache. | [Controlled output probe proof](av1-probe-exit-integrity.md) |
| Other negative evidence | 1080p30 landscape, native720p60 and initial 720×1280 portrait candidates | Faster encode alone insufficient: local metric losses, weak frames and/or larger outputs in measured cases. All 10 initial 720×1280 candidates/screens rejected; no generalization from 1080×1920. | [Landscape frontier](av1-native1080p30-quality-frontier.md), [720p60 QPC](av1-native720p60-qpc-followup.md), [720×1280 frontier](av1-portrait720x1280-frontier.md) |

## Actual 30-minute mixed-content duration probe

A separate **repeated synthetic montage**, not a full-length independent corpus: 25s motion `testsrc2`, 40s mixed contrast/noise `testsrc2`, 35s distinct `testsrc`, each 1080×1920 H.2648 integer30, ultrafast CRF20, GOP120, 2 threads; concat stream copy, repeat cycle 18 times, exact duration 1,800.0s, input 2,740,541,011 bytes. The actual merged #1017 preview (same recipe and gates, modeled headroom, not Railway) processed only the first ordered offset 270s. Initial Q38.25 output 32,543 B vs x265 29,931 B (+8.73%), then the single Q41 retry produced 29,948 B (+0.057%, 17 bytes larger). Both candidates were faster than the reference (1.529s → 1.082/1.070s), but the retry correctly rejected `sample_size` before quality, after 6.139s actual elapsed. Exactly two AV1 encodes and one reference, stage witnesses and scratch cleanup verified; no further windows, no evidence of full-video fidelity, no production setting change.

This long-duration stress check demonstrates that even a tiny size miss cannot turn into a positive report just because the video is long.

## Operational rule

The preview is intentionally report-only. Require known source profile/cadence, exact source identity and decoded sample alignment, fresh resource admission, no size increase, a positive sample encode-speed gain after charging all preview overhead, and strict full-fidelity evidence (all five worst local metric deltas nonnegative; no paired VMAF loss >2). A full-file pass on one synthetic input cannot generalize to another source. A failed gate remains a rejection. Actual Railway deployment and active user presets are separately controlled.

Use the individual reports for commands, recipe parameters, fixture provenance, sample/whole-file scope, measured bytes/time, process RSS and failed candidates. Treat this index as a dated research map, not a support matrix or live rollout state.
