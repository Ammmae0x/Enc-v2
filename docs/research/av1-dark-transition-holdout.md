# AV1 dark scene transition: four rejected retention trials

The [previous low-light frontier](av1-retention-dark-frontier.md) passed two separate four-second dark-gradient fixtures using 900p SVT-AV1 P4 Q40 versus 720p x265 Q28. This follow-up tests a more demanding two-scene clip: two independently generated six-second dark gradients with different textures and noise, joined at source time 6s. The measured window is 4–8s, so the cut is inside the window, at 2s. Evaluation uses actual FFmpeg/ffprobe and the existing 120-frame original-display report-only runner.

![Per-second scene-transition quality regression map](av1-dark-transition-holdout.svg)

## Measured within-run decisions

All four candidates are smaller than their own paired reference (25,355 bytes in both runs). Mean VMAF improved, but all failed full-reference CAMBI and local quality checks after the scene transition.

| Candidate | AV1 bytes | Saved vs x265 | Mean VMAF Δ v0 / v1 | Weak v0 + v1 | Regressing seconds v0 / v1 | Worst FR CAMBI Δ | Decision |
|:--|--:|--:|--:|--:|:--|--:|:--|
| P4 Q40 · standard | 20,425 | 19.44% | +11.015 / +11.137 | 0 + 0 | [2, 3] / [2, 3] | +0.7225 | REJECT |
| P4 Q38.5 · standard | 22,683 | 10.54% | +11.204 / +11.150 | 0 + 0 | [3] / [2, 3] | +0.6600 | REJECT |
| P4 Q39 · Tune 0 | 22,482 | 11.33% | +11.752 / +11.723 | 0 + 3 | [] / [2, 3] | +0.9949 | REJECT |
| P4 Q37.5 · Luma bias 20 | 24,811 | 2.15% | +11.120 / +11.279 | 0 + 2 | [2, 3] / [2, 3] | +0.7814 | REJECT |

Zero-based seconds 2 and 3 are after the cut. The standard Q40 case has zero weak frames but fails both VMAF models' local windows and FR CAMBI. Q38.5 reduces worst banding slightly but does not pass. Tune 0 lifts old-model mean VMAF and removes its negative windows, yet introduces three weak newer-model frames, two negative SSIM windows and worse banding. Luma bias 20 at Q37.5 saves only 2.15%, and still fails after the cut. A separate Q39 grain4 attempt timed out in the bounded encode loop; the codec in progress was not logged, so it is inconclusive, not a proven quality failure.

## Provenance and limitations

Each candidate/reference comparison is within one generation of the fixture and independently witnessed original pixels, PTS and color. Two runs regenerated the same recipe, but the source container SHA-256 differed. A shared x265 byte count is **not** proof of bit-identical source across runs, so the comparison is not claimed as a controlled cross-run parameter factorial. Exact source hashes, generator expression, metrics, banding and tool timings are in [raw JSON](av1-dark-transition-holdout.json).

Tested local FFmpeg 8.1.3/SVT 4.3, two cores, existing bounded command builder, simulated local admission; this is not actual Railway memory validation. Results are four-second synthetic windows, not whole-video natural footage.

## Decision

Do not globally promote Q40, lower CRF blindly, tune 0, or luma bias 20 for dark content. Reject the candidate when any post-cut window regresses even if average VMAF and size look excellent. Further work should isolate transition/keyframe or prefilter effects with longer contiguous footage, independently witness identical decoded source pixels across runs, and retain the paired quality, banding, memory and size gates.
