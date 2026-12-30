# AV1 against the effective CRF26 runtime reference

**Offline research; not a production preset or memory-admission decision.** On December 29, 2026, after restoring V2, six successive observed encoder commands used x265 CRF26 despite the dashboard's nominal CRF28. Five used lookahead 14, one used 12. The 14-lookahead recipe had two encoder pools, one frame thread, 720p Lanczos plus hqdn3d and a 96- or 100-frame GOP. This changes the comparison from [the CRF28 Lanczos-only study](av1-current-reference-fidelity.md). Results from those two conditions must not be interchanged.

## Method

- Pinned FFmpeg n8.1.3 build, SVT-AV1 4.3 encoder, two lab CPU cores via taskset. No production jobs, user media, network downloads or deployment changes were involved.
- Generated neutral 24-second H.264 1080p30 canary, source container SHA-256 `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`. All comparisons preserve all 720 normalized decoded presentation timestamps. Both codecs use the identical filter, threads and explicit GOP=96. Video only: no audio or subtitle bytes.
- Measured encoder subprocess wall time, user+system CPU time, maximum RSS and final MKV bytes. All frames were evaluated against the same filtered source using libvmaf VMAF, float SSIM and PSNR. Count each paired frame with VMAF delta < -2, then count one-second windows whose mean VMAF decreased. A single run per recipe is exploratory, with possible host contention.
- Peak RSS is the encoder process measurement, **not** total container RAM or a safe Railway cgroup floor.

| Recipe | Encode s | CPU s | Peak KiB | Bytes | Mean VMAF | Mean SSIM | Loss >2 frames | Negative VMAF 1s windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265-live-crf26 | 63.358 | 121.164 | 393,600 | 3,459,493 | 94.496984 | 0.998629 | — | — |
| AV1-P8-Q38-T4 | 79.941 | 97.807 | 298,972 | 3,353,946 | 95.265348 | 0.998825 | 30 | 3 |
| AV1-P9-Q39-T4 | 60.021 | 75.779 | 282,952 | 2,662,336 | 94.631280 | 0.998571 | 73 | 12 |
| AV1-P8-Q39-T4-H3 | 95.171 | 115.437 | 295,448 | 2,390,543 | 94.667135 | 0.998688 | 55 | 12 |
| AV1-P9-Q37-T4 | 55.641 | 72.953 | 283,076 | 3,126,442 | 94.917828 | 0.998683 | 53 | 8 |
| AV1-P9-Q38-T4 | 48.623 | 63.498 | 282,224 | 2,873,663 | 94.758692 | 0.998618 | 71 | 12 |
| AV1-P9-Q36-T4 | 44.511 | 59.060 | 283,072 | 3,434,733 | 95.087990 | 0.998739 | 41 | 7 |
| AV1-P9-Q35-T4 | 52.838 | 70.234 | 285,220 | 3,800,566 | 95.250611 | 0.998794 | 32 | 3 |

The most promising matched-size candidate was P9 CRF36 tune4: 29.7% less elapsed time, 51.3% less aggregate CPU, 28.1% less process peak RSS and 0.7% fewer bytes on this single input. Mean VMAF increased by 0.591 and SSIM by 0.000110, but 41/720 frames fell more than two VMAF points (minimum delta -7.067), and seven one-second VMAF windows were worse. It therefore does not yet meet strict pointwise quality equivalence. P9 CRF35 improved quality tails further but exceeded the reference size by 9.9%. P9 CRF38 was smaller and faster, but had 71 weak frames; the losses were concentrated outside the lower-contrast middle eight seconds, not at regular GOP boundaries. Repeated tests on unrelated synthetic content and longer durations must confirm any speed or fidelity improvement before adoption.

## Reproduction

Use an independently generated neutral H.264 source at 1920x1080 and 30fps, for example a fixed seed testsrc2 fixture with contrast variation as in the existing CRF28 study. The source hash above identifies the exact local fixture used for the table; a newly generated fixture may not be byte-identical. Use the pinned encoder and bounded thread settings:

```sh
FF=ffmpeg
VF="scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"
/usr/bin/time -v taskset -c 0-1 "$FF" -hide_banner -nostdin -y \
  -threads:v 2 -thread_queue_size 256 -i source.mkv -an \
  -vf "$VF" -filter_threads 2 -pix_fmt yuv420p10le -g 96 -threads 2 \
  -c:v libx265 -preset fast -crf 26 \
  -x265-params 'pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0' ref.mkv

/usr/bin/time -v taskset -c 0-1 "$FF" -hide_banner -nostdin -y \
  -threads:v 2 -thread_queue_size 256 -i source.mkv -an \
  -vf "$VF" -filter_threads 2 -pix_fmt yuv420p10le -g 96 -threads 2 \
  -c:v libsvtav1 -preset 9 -crf 36 \
  -svtav1-params 'lp=1:lookahead=8:hierarchical-levels=4:tune=4' candidate.mkv

for name in ref candidate; do
  taskset -c 0-1 "$FF" -hide_banner -nostdin -y -threads 2 -i "$name.mkv" \
    -threads 2 -i source.mkv -filter_complex_threads 2 \
    -filter_complex "[0:v]setpts=PTS-STARTPTS,format=yuv420p10le[d];[1:v]${VF},setpts=PTS-STARTPTS,format=yuv420p10le[r];[d][r]libvmaf=log_fmt=json:log_path=${name}.json:n_threads=2:n_subsample=1:feature='name=psnr|name=float_ssim'" \
    -an -f null -
done
```

Compare every normalized presentation timestamp from ffprobe, then pair identical frame numbers in the quality JSON. The table excludes audio; container size including audio and subtitles may differ. See [SVT-AV1 v4.3.0 parameters](https://gitlab.com/AOMediaCodec/SVT-AV1/-/blob/v4.3.0/Docs/Parameters.md) for tune definitions.

## Safety

No production settings, codec selection, admission thresholds, Docker dependencies, queue behavior or fallback policy are changed by these results. The current measured recognizer does not admit these custom tune4 variants merely because their peak RSS is lower. Retain the existing effective x265 configuration until a candidate passes wider quality, throughput, and memory qualification. An independent 90-second comparison replicated a useful average-quality and throughput advantage, but still fails the strict tail-quality gate (below).

## Independent 90-second validation (2,700 frames)

The independent mixed-contrast H.264 source was generated with the alternate seed and two contrast windows described in the CRF28 study. Source SHA-256 `abb8175ca9d161d79caf9e054f316051bb8b6acd33c29e851d5b0054351243a1`; pinned FFmpeg executable SHA-256 `080f4ec79a5f2a28e59cbacb4be1319dbefb7cf31fd5656418a9429c1b553e51`. Exact same effective CRF26 filter, decoder and output bounds as the 24-second experiment. Both outputs preserved all 2,700 normalized presentation timestamps.

| Recipe | Encode s | CPU s | Peak KiB | Bytes | Mean VMAF | Mean SSIM | Loss >2 frames | Negative VMAF 1s windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 effective CRF26 | 78.615 | 153.139 | 401,408 | 12,650,725 | 94.310110 | .998621 | — | — |
| P9 CRF36 tune4, LP1 H4 LA8 | 67.809 | 87.973 | 286,048 | 12,732,072 | 95.025466 | .998762 | 136/2700 | 14/90 |

The AV1 candidate was 13.7% faster in wall time, consumed 42.6% less CPU and 28.7% less peak process RSS, with 0.64% more bytes. Mean VMAF/SSIM increased, but the minimum VMAF delta was -9.035, p05 -2.003, worst 1-second mean delta -0.647, and 136 corresponding frames lost >2 VMAF. AV1's steady-state RSS was around 262,296 KiB after warm-up, with brief observed excursions around 286,000 KiB (sampled max 286,296 KiB). These were local measurements only; they do not guarantee safety with concurrent Railway workloads.

This independently confirms the throughput/average quality/size tradeoff, **not** strict framewise quality equivalence. Do not promote Q36 globally or lower its admission headroom. Investigate alternative non-sharpening tune modes and repeat both timing and quality before a production recommendation.

## Repeated short control and alternative tuning modes

A subsequent local host was substantially faster, so elapsed time must be compared only within that repeated control run rather than to the initial short timings. Repeated x265 CRF26 produced byte-count and all-frame quality identical to its previous result: 22.732 s, 44.159 CPU s, 397,280 KiB and 3,459,493 bytes. Repeated P9 Q36 tune4 likewise reproduced identical bytes and pooled/per-frame quality: 18.729 s, 24.191 CPU s, 286,864 KiB and 3,434,733 bytes. The repeated wall-time gain is 17.6%, CPU saving 45.2%, peak RSS saving 27.8%; strict framewise quality still fails.

| Recipe | Encode s | CPU s | Peak KiB | Bytes | Mean VMAF | Mean SSIM | Loss >2 frames | Negative VMAF 1s windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| P9 Q37 tune2 | 14.516 | 19.846 | 285,652 | 2,614,011 | 93.055627 | .997798 | 282 | 24 |
| P9 Q36 tune2 | 14.792 | 20.341 | 284,760 | 2,947,874 | 93.347323 | .997904 | 212 | 24 |
| P9 Q35 tune2 | 14.777 | 20.410 | 285,344 | 3,351,562 | 93.671330 | .997996 | 163 | 23 |
| P9 Q34 tune2 | 14.988 | 20.366 | 284,968 | 3,746,513 | 94.005455 | .998105 | 111 | 22 |
| P9 Q36 tune4 QP compression strength 1 | 18.377 | 23.904 | 288,248 | 3,117,834 | 94.921965 | .998697 | 49 | 8 |
| P9 Q36 tune4 QP compression strength 2 | 18.536 | 24.497 | 286,072 | 2,832,529 | 94.777146 | .998652 | 56 | 11 |
| P9 Q36 tune4 QP compression strength 3 | 17.916 | 23.788 | 286,220 | 2,643,393 | 94.673389 | .998622 | 67 | 12 |

Tune2 (SSIM) with Q34–37 was rejected for lower mean VMAF and SSIM, even when Q34 generated a larger output. Holding CRF at 36 while compressing the temporal-layer QP scale made the files much smaller but increased the number of weak frames (49, 56 and 67 vs 41). A matched-size experiment can reinvest those byte savings at lower CRF rather than mistaking reduced bitrate for a fidelity gain. No admission/preset changes are justified by these data.

## Matched-size temporal-layer experiments

Lowering CRF while compressing the temporal-layer QP scale reinvests the initial byte savings. The same 720-frame test source, filtered reference and decoded timestamps were used. Fractional CRF was set via the private SVT parameter string and verified in the encoder configuration log. These are not admitted runtime recipes.

| Recipe (P9 tune4) | Encode s | CPU s | Peak KiB | Bytes | Mean VMAF | Mean SSIM | Loss >2 frames | Negative VMAF 1s windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Q35 QPC1 | 18.423 | 23.823 | 283,116 | 3,430,290 | 95.112217 | .998752 | 37 | 6 |
| Q34 QPC2 | 18.528 | 23.835 | 283,136 | 3,550,162 | 95.180115 | .998781 | 32 | 2 |
| Q33 QPC3 | 19.029 | 24.541 | 282,396 | 3,680,221 | 95.253029 | .998812 | 28 | 1 |
| Q34.25 QPC2 | 19.388 | 25.188 | 284,784 | 3,454,639 | 95.104685 | .998765 | 36 | 6 |
| Q33.75 QPC3 | 17.474 | 22.866 | 283,280 | 3,386,771 | 95.070392 | .998758 | 34 | 7 |
| Q33.5 QPC3 | 18.320 | 24.019 | 285,064 | 3,482,139 | 95.150897 | .998780 | 30 | 5 |

Q33.5/QPC3 is a useful near-size-match candidate (0.65% larger, 30 vs 41 weak frames versus the earlier plain Q36 trial; minimum VMAF delta -4.351 instead of -7.067). Q33/QPC3 has stronger quality tails but is 6.4% larger than the x265 reference, outside the matched-size target. P9 Q36 tune4 requests with explicit sharpness 0 and 3 were **ignored** by the pinned encoder, whose actual logged sharpness stayed 7; both reproduced the baseline P9 Q36 bytes and full-frame metrics. A claimed setting change without checking the effective encoder log is not evidence. The 90s independent Q33.5 candidate must still be validated. None of these short variants yet passes strict framewise fidelity.

Independent 90-second follow-up for the Q33.5/QPC3 candidate (same verified source and pinned executable):
- 70.326 s elapsed, 91.943 CPU s, 282,528 KiB peak RSS, 13,038,961 bytes (+3.07% versus x265).
- Mean VMAF 95.065193, mean SSIM .998808; all 2,700 frame PTS matched. Compared to P9 Q36 tune4, loss >2 improved from 136 to 110 frames and the worst individual VMAF delta from -9.035 to -6.443. Negative one-second VMAF windows narrowed from 14 to 13; negative SSIM windows 22 to 12. The worst one-second VMAF delta improved from -0.647 to -0.473.
- The candidate was run in a later lab session, so measured elapsed time should not be presented as a fresh paired-host comparison against the earlier x265 timing. A matched-size Q33.75/QPC3 follow-up is in progress. Q33.5 has not passed the byte or strict quality-tail gates.

Independent 90-second matched-size Q33.75/QPC3 result:
- 69.567 s elapsed, 91.276 CPU s, 282,956 KiB peak RSS, 12,672,374 bytes (+0.17% versus the 12,650,725-byte x265 reference).
- Mean VMAF 95.009580, mean SSIM .998790; all 2,700 normalized frame PTS matched. 126 frames lose more than 2 VMAF points, versus 136 for plain Q36 and 110 for Q33.5/QPC3. Minimum per-frame delta -7.583, 16/90 negative VMAF windows, 16/90 negative SSIM windows. Worst VMAF window -0.534.
- Near-identical size is encouraging, but the strict per-frame and byte targets remain unmet. This is a later lab run, not a fresh same-host timing pair. Q34.25/QPC2 is the remaining matched-size follow-up, after which a distinct native 720p24 HEVC10 source is needed to avoid overfitting this H.264 fixture.

Independent 90-second Q34.25/QPC2 result: 72.582 s elapsed, 94.662 CPU s, 287,420 KiB peak RSS, 12,918,936 bytes (+2.12% vs x265), VMAF 95.062455 and SSIM .998794. All 2,700 timestamps matched. 123 weak frames, minimum VMAF delta -7.604, 11 negative VMAF windows (worst -0.455), 15 negative SSIM windows. This is a distinct later run, not a fresh paired elapsed-time result. Neither QPC2 nor QPC3 provides strict universal equivalence; Q33.75 offers the closest size but more negative windows than Q34.25. No runtime change follows from these experiments.

## Different source family: native 720p24 HEVC10

45 seconds of independently generated neutral slow-motion/mixed contrast content, deterministic grain, 10-bit HEVC input; SHA256 `07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c`. Same pinned FFmpeg and two-core lab, x265 effective CRF26 fast LA14 denoise, GOP96, all 1,080 decoded normalized PTS verified. Sequential measurements in the same lab session, video-only container bytes. This source family is not covered by the existing source-scoped trial admission.

| Recipe | Encode s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Frames VMAF loss >2 | Negative VMAF/PSNR/SSIM 1s windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 reference | 32.035 | 61.595 | 391,832 | 9,115,998 | 93.338964 | .998858 | 0 | 0/0/0 |
| P9 Q36 tune4 | 26.530 | 31.299 | 275,172 | 8,805,577 | 94.795113 | .999251 | 0 | 0/0/0 |
| P9 Q34.25 tune4 QPC2 | 26.542 | 31.120 | 278,516 | 8,719,590 | 94.823573 | .999283 | 0 | 0/0/0 |
| P9 Q33.75 tune4 QPC3 | 26.846 | 31.744 | 275,380 | 8,590,535 | 94.785899 | .999270 | 1 | 0/0/0 |

Both Q36 and Q34.25/QPC2 pass the tested material's byte, wall time, memory, mean-quality, no >2 VMAF-loss frames, and all 45 one-second quality-window criteria. QPC2 is 17.1% faster, 4.35% smaller, 28.9% lower peak RSS and 49.5% lower CPU time than the x265 reference. Minimum frame VMAF delta -1.784; worst window +0.882. These are perceptual thresholds, not claims of identical frames or universal equivalence. QPC3 is 5.76% smaller but one frame dips -2.183, failing the chosen frame-tail criterion. The two promising candidates must be replicated on a second independent full-cadence source and subsequently validated under Railway memory constraints, with no production admission change solely from this one fixture.

Independent 60-second native 720p24 HEVC10 low-complexity, full-cadence gradient/color-grid fixture (1,426,700-byte input; SHA256 `f6654a7bf4fd69597f86bd53c6af554bad58bb5b368d6b605642a0d5a51244d8`), same host/session and reference recipe, all 1,440 PTS verified:

| Recipe | Encode s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Negative VMAF/PSNR/SSIM windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 | 31.528 | 60.817 | 384,228 | 730,545 | 97.674339 | .999697 | 0/0/0 |
| P9 Q36 tune4 | 19.279 | 24.160 | 270,716 | 1,013,442 | 97.613678 | .999391 | 38/24/52 |
| P9 Q34.25 tune4 QPC2 | 19.275 | 24.191 | 270,072 | 956,293 | 97.599202 | .999431 | 38/30/54 |

Despite about 39% faster encodes, both fail size (+38.7% and +30.9%) and mean/window fidelity. The earlier 45-second result clearly does **not** generalize to all native HEVC10 720p24 sources. A third distinct full-cadence moving-object control will test the higher-complexity source family, not establish a bitrate admission threshold from two clips. Keep x265 fallback; no broad preset admission change.

Third 36-second native 720p24 HEVC10 full-cadence moving-object/contrast/grain fixture (21,728,211 bytes input, SHA256 `815ce20ab7745e103dc8e135173b94fbc4a89d3d9caf6cf6d8259160a1a93d77`), all 864 PTS matched:

| Recipe | Encode s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Loss >2 frames | Negative VMAF/PSNR/SSIM windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 | 29.275 | 56.000 | 391,076 | 9,093,047 | 96.141496 | .998558 | 0 | 0/0/0 |
| P9 Q36 tune4 | 24.528 | 28.538 | 278,856 | 9,382,420 | 96.723407 | .998626 | 43 | 1/27/11 |
| P9 Q34.25 tune4 QPC2 | 26.287 | 30.505 | 278,096 | 10,000,903 | 97.103371 | .998824 | 15 | 0/6/0 |

Q36 is 16.2% faster, 28.7% lower RSS, but 3.18% larger; QPC2 is 10.2% faster, 28.9% lower RSS, 9.98% larger. Both fail the byte/frame-tail criteria. In particular higher input bitrate alone does not establish eligibility: the three distinct sources have materially different rate/distortion behavior. Next evaluate whether small representative sample probes predict full-encode outcomes reliably and account for their total overhead on long videos; do not extrapolate a new production rule solely from these synthetic examples.

## Bounded sample prediction experiment (not runtime code)

Three four-second clips (~10%, middle, ~90%; exact offsets 4/20/37, 6/28/51, 3/16/29) extracted separately from the three synthetic native HEVC10 sources. Local lossless FFV1 extraction, sequential x265 CRF26 and plain AV1 P9 Q36 tune4 encodes with identical production-like scale/denoise, and full VMAF/SSIM/PSNR evaluation; 96 frames/PTS matched per clip. Sum container bytes rather than averaging percentage ratios. All encoding, extraction and quality measurements count as overhead; no concurrent processes or actual Railway jobs used.

| Source | Sample byte delta | Full byte delta | Sample vs full weak frames | Sample mean VMAF delta | Sample mean SSIM delta | Worst sample VMAF 1s delta | Probe measured overhead s | Optimistic duration break-even s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| slow45 | -5.80% | -3.41% | 0 / 0 | +1.5084 | +.0003723 | +1.0400 | 54.55 | 445.93 |
| grid60 | +29.26% | +38.72% | 0 / 0 | +.1158 | -.0005490 | -.1520 | 46.63 | 228.41 |
| motion36 | +4.52% | +3.18% | 18 / 43 | +.5086 | +.0001117 | -.1022 | 57.07 | 432.82 |

For all three known controls, the sampled byte direction agrees with the full encode and rejects the two failed candidates when requiring smaller bytes, positive sampled quality, and no >2 VMAF weak frames. The grid's sampled mean VMAF alone was misleading (full mean declined); SSIM correctly rejected it. No guarantee of behavior in unsampled portions, and these three controls are not a validation corpus or an admission threshold. Optimistic duration break-even assumes measured full-encode time savings scale linearly with duration and all other overhead is unchanged; it applies only to accepted candidates. The positive case implies roughly 7.4 minutes simply to recoup 54.55 seconds of probe overhead, before production safety margins, and rejected cases have pure overhead. Sample peak encoder RSS reached 378,660 KiB, excluding bot/cgroup overhead; any production design would need existing headroom guards and serialized admission. Next falsify the predictor using deliberately heterogeneous longer synthetic input with a scene-change region not represented by the uniform samples, and evaluate a cheap conservative complexity/scene-change prefilter to reject uncertain sources. No production modification or merge.

## Heterogeneous source falsification

60-second neutral HEVC10 720p24 source, SHA256 `5c2244b54e2c4c4b529f38dd7aea213d595d352f76b316bb67fa58dd538e72fa`, generated by combining verified sources: slow motion 0–12s, full-cadence higher-motion 12–28s, slow motion 28–60s. Same pinned binary/reference; 1,440 PTS matched. Full x265 46.043s CPU88.330s peak394,100KiB bytes12,396,681 VMAF94.071756 SSIM.998794 vs AV1 P9 Q36 tune4 34.777s CPU40.858s peak280,444KiB bytes12,039,175 (-2.88%), VMAF95.139047 SSIM.999058. Despite faster/smaller and higher means, **25 weak frames**, 2/60 negative VMAF windows, 15 negative PSNR windows and 7 negative SSIM windows fail the strict gate.

Uniform 4s samples at 6,28,51s missed the high-motion region: aggregate bytes -5.65%, VMAF +1.336, SSIM +.0003303, zero weak frames, worst one-second VMAF +.915, 46.544s overhead. This is a measured **false acceptance** for uniform samples. A cheap ffprobe packet-byte scan (duration-aligned one-second video packet bins, four-second sliding sums) located the largest source byte window at 15s: 2,684,043 bytes vs largest uniform sampled window 1,792,812 bytes (1.497×). The other controls' maximum/sample-max ratios were only 1.006, 1.008, 1.000. These four short controls do not establish a general threshold; packet bytes are a complexity proxy, not quality. The additional 15s probe caught 3 weak frames and a negative VMAF window (-.082) despite reduced total bytes and slightly higher mean VMAF. Four samples now correctly reject this counterexample; overhead 63.518s total. Future work must test conservative sampling including high-complexity regions, with bounded streaming packet scan and runtime overhead/memory measurements on longer neutral sources, and diverse held-out scene patterns. Do not deploy or interpret the result as guaranteeing unseen quality.

Bounded local streaming selector prototype reads ffprobe compact packet rows (not an in-memory full JSON document), groups source video bytes in fixed one-second unsigned 64-bit bins, and finds the maximum four-second sum. Rejects missing/invalid timestamps, empty or out-of-range samples and caps wall time/packet count/duration. Nine offline parser/qualification checks passed (including reordered timestamps). All four short controls reproduced the exact maximum location and byte count from the independent JSON scan in 17.8–38.7 ms; numeric bins only 288–480 bytes. A 2-hour neutral container made by stream-copy repeating the verified 60s grid fixture (170,849,342 bytes, 172,800 video packets) scanned in 645.547 ms, with 57,600 bytes of numeric bins, Python process peak 12,032 KiB and child peak 31,060 KiB. These are local process measurements, not total cgroup memory or real two-hour encode validation; the repeated easy fixture deliberately measures scanning scalability only. For actual runtime admission, held-out source diversity, timestamp/container validation (including VFR/nonzero/negative start), conservative deadline fallback, and file-cache/disk pressure must be tested. Keep current live preset unchanged.

### Bounded scanner robustness follow-up

A second local research prototype uses fixed-width unsigned numeric bins, incremental bounded ASCII packet rows, deadline-aware stdout/stderr multiplexing, process-group termination on error/timeout, and fail-closed handling of zero-packet coverage gaps, ambiguous keys, invalid/oversized packet rows, out-of-range timestamps and demuxer errors. Twelve offline unittest cases passed; the four neutral controls reproduced identical peak locations and bytes. An actually generated H.264 VFR/B-frame fixture with 128 packets and +5.000s start offset (reordered PTS observed) scanned correctly with explicit origin; incorrect zero origin was rejected. Negative origin was validated on synthetic packet rows only, not asserted for all containers. Fractional-duration handling deliberately considers only complete windows; an eventual sample planner must cover the partial tail separately. Sparse legitimate VFR gaps intentionally fall back, not get classified as easy video.

Scalability counterexample: constructed a 3-hour synthetic container by stream-copy concatenating 179 copies of the easy 60s grid and one heterogeneous 60s clip at minute 37 (282,290,398 bytes, 259,200 video packets). The full bounded scan took **990.953 ms** on the lab host, selected 2235s exactly (37:15, the known hidden peak), and measured 2,684,043 bytes in that four-second window. Uniform samples measured 105,132 / 100,407 / 94,905 bytes; peak was 25.53× their maximum. Numeric bins occupied 86,400 bytes, Python peak 13,440 KiB, child peak 30,760 KiB. All generated temporary media was removed after the test. This is a scan/selection validation, not a three-hour encode nor evidence that packet-byte peaks universally capture all quality failures. Keep existing production x265/AV1 admission unchanged; next investigate perceptual counterexamples where static or low-byte content is difficult despite not having a high packet-byte peak.

### Hidden low-byte counterexample: extrema and per-window gates

60s synthetic HEVC10 720p24, 0–12s slow, 12–28s easy gradient/grid, 28–60s slow, SHA256 `d6940b67e4578a867b5cbb6b69e4b9edd40d4227bcfd3e6373ac2e70335c2049` (source generated in tmpfs; retained measurement/recipe, not user media). x265 37.539s, CPU72.321s, peak389,368KiB, 8,721,416B, VMAF94.438120, SSIM.999088. P9 Q36 T4 30.047s, CPU35.626s, peak275,152KiB, 8,417,815B (-3.48%), VMAF95.428711, SSIM.999251, 1,440 matched timestamps. Despite speed/size/mean gains, **2 weak frames, 7 negative VMAF/8 PSNR/13 SSIM windows**: fail strict gate.

Uniform samples at 6/28/51s falsely pass (-5.653% aggregate bytes, +1.3360 VMAF, +.00033033 SSIM, zero weak frames, 47.208s overhead). Adding the highest-byte window at 4s (1,822,210 input bytes, vs 1,792,812 maximum uniform) still falsely passes (-6.817% aggregate bytes, +1.3606 VMAF, +.00032775 SSIM, zero weak, 62.941s overhead). The **minimum-byte** window at 16s (84,175 input bytes) catches a different failure: sample AV1 62,890B vs x265 49,704B (+26.53%), mean SSIM .999622 vs .999712 (-.000090), despite VMAF +.202 and no >2 VMAF weak frames. Across all five samples, average SSIM still increases +.0002442 and aggregate bytes fall 6.325%; averaging hides this failure. A conservative per-sample SSIM gate rejects it. Total measured overhead 76.188s. On the other hand, a small individual sample size increase need not imply full encode bloat (the slow45 control had one +2.1% sample but smaller full output). No universal bitrate cutoff established. Sample diverse high and low regions and evaluate every local quality metric, not averages alone; still cannot guarantee unseen frames, and reject uncertain cases. No runtime change.

### Reproducible offline planner and positive control

The draft now includes a research-only scanner/offset planner and tests in `docs/research/research_av1_packet_windows.py` and `docs/research/test_research_av1_packet_windows.py`. Run from repository root:

```sh
python3 -m unittest discover -s docs/research -p 'test_research_av1_packet_windows.py' -v
python3 docs/research/research_av1_packet_windows.py /path/to/neutral-fixture.mkv --duration 60 --origin 0 --ffprobe /path/to/ffprobe
```

14 local unit tests passed, both files read back byte-identical from draft branch. The tool accepts qualified local duration/origin explicitly, refuses incomplete/invalid coverage, and proposes at most five unique four-second research offsets (3 uniform anchors, highest and lowest packet-byte windows). It does not encode, select a codec, alter any bot/runtime setting or admit a source. Fractional duration planning explicitly rejects rather than omit the partial tail. Platform CI is separate from these local tests.

The previously positive slow45 neutral control was re-probed with all five offsets (4/20/37/40/22s), all 480 matched sample frames. Aggregate AV1 bytes -4.961%, 0 weak frames; worst one-second VMAF +.911618, SSIM +.000271667, PSNR-Y +.650319. Total serial extraction/encode/quality overhead 76.145s, optimistic break-even 622.44s (~10.4 minutes) using the paired full-source time saving. The conservative per-window checks **did not destroy the positive control**, despite two individual sample sizes slightly larger. This is a repeated synthetic control, not independent evidence of general production admission. Explore early rejection (evaluate high/low extrema first and stop at first genuine sample failure) to avoid spending all 76 seconds on candidates that must fall back to x265.

### Early-rejection timing

Negative controls were re-probed with extrema first, choosing the extreme with larger observed deviation from the source's median packet-byte window (research heuristic, not an eligibility threshold). Stop when any sample loses >2 VMAF on a frame or has a negative one-second VMAF/SSIM/PSNR-Y mean. The first sample rejected **all four previously known negative controls**; no remaining sample encodes were run. Each had 96 verified sample PTS and all three window metrics, and all reported times are summed extraction + two serial encodes + both full-quality measurements:

| Source | First extreme offset | Time (s) | Weak frames | Worst VMAF | Worst SSIM | Worst PSNR-Y |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| grid60 | low 17s | 13.239 | 0 | -.192885 | -.000000833 | +.507167 |
| motion36 | low 12s | 16.205 | 11 | -.439862 | +.000092167 | -.611168 |
| mixed60 | high 15s | 16.974 | 3 | -.081814 | -.000121667 | -.757965 |
| hiddenlow60 | low 16s | 13.666 | 0 | +.143637 | -.000198375 | -.010525 |

The positive slow45 control still evaluated all five samples (76.145s). Early rejection therefore avoids the rest of the research cost on these controls but does not accelerate a rejected x265 job versus no probe, and future held-out failures may require more samples or evade selection. Do not advertise four out of four known controls as independent predictive accuracy. The planner remains an offline research artifact and does not make production decisions. 

### Independent fine-texture holdout

A distinct procedural 36s fractal zoom/morph source, generated at 512x288 then Lanczos-scaled to native HEVC10 720p24, SHA256 `1e74916b8b6fe31e0b3f54c31f85c552d8a6ad03aa24befb6e9ec00191efbef7`, 34,003,177 bytes. No source footage or audio from users. All 864 PTS matched.

| Recipe | Encode s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Weak frames | Negative VMAF/PSNR/SSIM windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 CRF26 | 41.045 | 78.429 | 383,648 | 16,704,509 | 85.283444 | .996772 | 0 | 0/0/0 |
| P9 Q36 T4 | 29.291 | 34.220 | 278,616 | 20,632,492 | 92.023286 | .998091 | 0 | 0/0/0 |
| P9 Q39 T4 | 30.034 | 34.909 | 277,820 | 17,399,362 | 89.281485 | .997302 | 76 | 0/0/0 |
| P9 Q40 T4 | 30.277 | 35.332 | 277,524 | 16,119,206 | 88.035996 | .996963 | 123 | 0/3/10 |

Q36 is 28.6% faster and improves mean VMAF by 6.74 with zero weak frames, but output is 23.5% larger. Higher CRF recovers size; Q40 is 3.5% smaller, but 123 weak frames and negative SSIM/PSNR windows fail the strict quality gate. Q39 also fails bytes and tails. The holdout therefore does not qualify under any tested recipe. Mean quality and peak memory gains are not sufficient. Next evaluate the previously defined high/low + uniform sample plan on this unseen source (extrema 0s low, 9s high; anchors 3/16/29), with all per-window quality metrics and aggregate bytes. The encompassing full-source outcomes are already known; this is retrospective holdout evaluation, not a blinded field trial. Draft CI on prior head `45b0729253b6af7bf101a538ba3a887032e5b3fc` completed SUCCESS (run 52627315280); no merge/deploy.

Five pre-defined research windows (0,9,3,16,29s) were evaluated on the fractal holdout at P9 Q36/Q39/Q40, all 480 paired sample PTS per recipe:

| Recipe | Sample bytes vs x265 | Full bytes vs x265 | Sample weak frames | Full weak frames | Worst sample VMAF/SSIM/PSNR-Y 1s delta |
| --- | ---: | ---: | ---: | ---: | --- |
| Q36 | +24.279% | +23.514% | 0 | 0 | +4.982984 / +.0007517 / +2.213053 |
| Q39 | +4.552% | +4.159% | 48 | 76 | +2.145181 / +.0000650 / +.414077 |
| Q40 | -3.217% | -3.504% | 63 | 123 | +.991284 / -.0002198 / -.077945 |

The five-window plan reproduces the rejection reasons on this holdout: Q36 output overhead, Q39 bytes and frame tails, Q40 frame tails and negative SSIM/PSNR windows. On the first pre-defined low-byte sample alone (0s), Q36 was +21.73% bytes and passed local quality; Q39 and Q40 already had 11 and 17 weak frames. Do not discard all quality-positive sources on one isolated size ratio; aggregate samples are required for size estimation, and the five correlated short clips remain imperfect approximations. Testing P8 Q38/Q39 offline next to determine whether slower search can recover a matched-size quality tail without losing speed; no admission change.

The slower P8 follow-up on the exact fractal holdout also fails strict equivalence: Q38 35.532s CPU40.549s peak293,128KiB 19,190,977B (+14.88%) VMAF91.222412 SSIM.997951 33 weak frames; Q39 35.784s CPU40.737s peak293,348KiB 18,134,649B (+8.56%) VMAF90.318873 SSIM.997691 64 weak frames; both all 864 PTS matched and all 36 per-second mean quality windows positive, but neither meets byte/frame-tail constraints. Slower preset alone does not recover an acceptable tradeoff. Do not generalize the single positive slow-motion source to fine-texture content. Consider more structurally diverse held-out content and direct compressed-source sample extraction overhead before proposing any tested opt-in runtime experiment; preserve existing live HEVC path.

### Direct compressed-source probes (remove intermediate extraction)

On the positive slow45 control, re-encoded the same five four-second samples directly from the qualified compressed HEVC source using input seek and exact output duration, with no lossless FFV1 sample extraction. The quality reference also seeks directly into that source. All 480 normalized sample PTS verified, both codecs' container bytes for all five windows **exactly match** the original FFV1 extraction path, all pooled VMAF/SSIM/PSNR-Y values and weak-frame counts/per-second worst deltas match exactly. A subsequent same-lab repeat of the original method again reproduced those bytes and metrics. This validates this exact CFR source/seek path, not arbitrary VFR/offset/truncated inputs.

| Probe method | Total wall s | Total CPU s |
| --- | ---: | ---: |
| Original staged FFV1 study | 76.145 | 135.207 |
| Direct compressed-source | 59.456 | 103.368 |
| Subsequent staged FFV1 repeat | 78.963 | 140.696 |

Direct path was 21.9–24.7% lower measured wall overhead and 23.5–26.5% lower CPU time across these adjacent local runs, with no observed numerical quality/size change; host timing can vary, and separate run order is not a randomized benchmark. No intermediate file creation or FFV1 encoder required. Optimistic accepted-source break-even becomes 486.0s (~8.1 minutes), versus 622.4s for original staged study. Direct reference quality process peak on this control reached ~285,924 KiB, so retain foreground memory gating and validate exact PTS/quality equivalence on VFR, non-zero origin, non-keyframe seeks and distinct content before contemplating an opt-in integration. Local research only; draft not deployed.

Additional direct-vs-FFV1 control at two frame-aligned non-keyframe fractional offsets (13.375s and 26.5s) on the same 24fps neutral fixture: both codecs' 96 normalized frame PTS per offset, container bytes, all recorded quality means, weak-frame count and worst per-second metric deltas matched exactly. This extends seek coverage on the qualified CFR source, not VFR or nonzero-origin encoding qualification. Unknown cadence and incorrect reference alignment must still fall back.

### Independent seek/cadence qualification: a dropped-frame counterexample

Three generated 12s neutral H.264 fixtures: CFR30 MP4 with +5s stream start (time base 1/15360), VFR24 MKV with +5s start, and VFR24 MKV with zero start (both have nominal/average 24fps metadata despite actual frame deletion). At each of two seeks 2s and 3.375s, established ground truth by full decoded frame selection via source-normalized trim [seek,seek+4), then compared ordered decoded frame hashes and millisecond normalized PTS, not just count. Direct input-time-limited and output-time-limited raw decode matched ground truth on **all six cases** (120 CFR or 64 VFR frames). The staged FFV1 MKV path lost one frame at +5s CFR30 MP4 seek 3.375 (119 vs 120). It was exact in the other five. This is an actual neutral generated reproduction, not a production failure.

Then encoded the CFR30+5 and VFR24+5 fixtures at both offsets with both x265 and AV1, comparing decoded normalized PTS to independent ground truth. Eight default/ eight explicit passthrough cases: all 8 explicit `-fps_mode passthrough -enc_time_base 1:1000` cases matched; default matched 6/8. At CFR30 seek 3.375, **both** default encoders independently emitted 119 frames rather than the 120 ground-truth frames. Comparing the two encoded outputs' counts or timestamps with each other could therefore falsely pass. No blanket cadence flag change is justified by this one experiment; explicit flags differ from current runtime encoding and can change results elsewhere. For any future sample gate, compare each output to the exact intended decoded source range and reject mismatched cadence or unqualified timestamp semantics; nominal/average FPS metadata alone is insufficient for VFR qualification. No quality claim for an incorrectly aligned sample. No production changes.

### Shared decoded reference experiment: rejected for Railway

Tested simultaneous dual-libvmaf graphs sharing one decoded/filtered reference, vs sequential separate reference analysis with the same exact two encoded outputs and 96 verified PTS in each of three neutral HEVC10 sample cases. Combined uses one VMAF thread per metric, separate uses two. Every per-frame metric and mean is exactly equal across both methods. Measured local quality-analysis time (not total encode):

| Sample | Sequential wall s | Shared wall s | Sequential max peak KiB | Shared peak KiB |
| --- | ---: | ---: | ---: | ---: |
| slow45 4s | 5.560 | 5.493 | 280,928 | 321,184 |
| motion36 12s | 6.035 | 6.119 | 279,940 | 319,940 |
| mixed60 15s | 5.717 | 6.464 | 277,316 | 323,512 |

Shared reference consumes less aggregate CPU in these observations (31.040 vs 33.277s) but is slower overall (18.076 vs 17.312s) and increases peak process RSS by 40,000–46,196 KiB. Reject for the 1 GiB Railway context. Keep quality analyses sequential rather than trading RAM for negligible/negative wall benefit. Next evaluate whether bounding only the decoder/filter threads preserves exact metrics and yields lower memory without appreciable time penalty.

A separate sequential-metric experiment held both encoded outputs and all libvmaf settings fixed, and changed only input decoder threads 2→1 and filter-complex threads 2→1. All six evaluations across three samples reproduced every recorded frame metric/mean exactly. Max process peak across each sample's pair fell from 275,460→251,296 KiB (slow45), 279,724→256,844 KiB (motion36), 278,412→255,336 KiB (mixed60). Aggregate quality-analysis wall time 17.435→17.814s (+2.17%), with worst observed pair peak reduced 22,880 KiB (~22.3 MiB, 8.18%). This is a useful memory-versus-latency tradeoff *within the research verifier*, not a changed encoding recipe or proof of container headroom. Keep n_subsample=1 and sequential evaluations; do not reduce quality coverage or introduce parallel metrics to chase speed. More independent repeats and source/decoder variants would be needed before a production memory policy.

### Independent PTS witness without decoding the full long source

The draft now includes `docs/research/research_av1_pts_witness.py` and its standalone tests. It seeks with ffprobe to a bounded interval around the intended source range, independently collects decoded best-effort timestamps, requires coverage before and after the half-open sample interval, and rejects missing/reordered/ambiguous timestamps, incomplete coverage, excessive decoded span/frame count, errors or deadlines. The witness uses explicitly qualified source origin; it does not infer arbitrary container edits. Output comparison separately quantizes normalized expected timestamps to the independently determined output stream tick, rejects quantization collisions, and requires exact count/ordered cadence. It does not establish visual equivalence by itself. A legitimate unusual cadence can conservatively fail qualification. Tail samples without a later decoded coverage bracket are intentionally unqualified.

- Nine bounded-vs-full-decoding timestamp comparisons on neutral CFR30 offset MP4 and VFR offset/zero MKV (three seeks per fixture) matched exactly; partial ffprobe interval elapsed 94–192ms for these 640x360 controls.
- The 16 encoded-cadence cases were repeated with the bounded witness, actual output stream timebase, and independent full-decoded ground truth. The witness agreed on **all 16 outcomes**, including rejection of both same-119-frame default-encode failures and acceptance of 14 exact cadence cases. No flags changed in production.
- The bounded witness on the 3-hour synthetic hidden-motion concat selected 96 timestamps at 2235s, matching the original 60s clip witness at 15s exactly; 957.383ms elapsed (Python peak 14,080KiB, child peak 53,384KiB). A sample 10s before the end also returned 96 timestamps in 314.625ms. Temporary long container removed. This is an independent timestamp scan, not a full long encode.
- A generated 36s single-long-GOP source requesting a late sample was rejected because decoded pre-roll exceeded the 30s span cap. Missing/invalid coverage is a fallback, not a score.
- Twelve new offline unit cases passed; combined planner+witness suite **26/26** local tests, exact file readback from draft. Run `python3 -m unittest discover -s docs/research -p 'test_research_av1_*.py' -v`. Both are research tools, not imported into the bot. Hosted CI is separately measured. Need further independent quality comparison with tightly qualified direct-seek references and conservative pipeline memory admission before any suggested runtime integration.

### Integrated neutral probe study: planner → witness → direct encode → strict evidence

The research-only `docs/research/research_av1_sample_gate.py` now checks independently qualified source/output timestamps, exact complete 4s integer-CFR 24/30fps sample cadence, finite metrics, no >2 VMAF-loss frames, nonnegative worst one-second VMAF/SSIM/PSNR-Y deltas, complete unique bounded sample coverage, aggregate output bytes no larger, and measured aggregate sample encode time lower. Missing/incomplete evidence is inconclusive, a genuine local failure rejects immediately, and even complete success is labelled `sampled_thresholds_passed_not_admitted`. VFR/unknown FPS remains unqualified here despite the witness's demonstrated timestamp support. No production memory admission or codec selection is implemented. Eleven new unit cases passed; 37 combined planner/witness/gate tests passed locally, and both new files read back exactly in the draft.

An end-to-end local lab harness then used the research modules together: high/low extrema first according to deviation from median packet window, direct seek instead of FFV1, independent bounded decoded PTS witness, separate filtered reference cadence check, strict output PTS verification with actual mux timebase, sequential single-thread-decode quality evaluation (n_subsample=1), and early rejection. Wall time includes all scanner/witness/reference/encode/metric work and Python overhead. Known full-source outcomes were already measured; no claim of blinded or universal predictive accuracy.

| Neutral control | Samples tested / planned | Total local probe wall s | Result |
| --- | ---: | ---: | --- |
| slow45 HEVC10 | 5/5 | 70.338 | sampled thresholds passed, not admitted; 3,820,835 vs 4,020,265 bytes, 12.730 vs 17.023 s sampled encode time, zero weak frames |
| grid60 HEVC10 | 1/5 | 10.376 | rejected by local quality |
| motion36 HEVC10 | 1/4 | 15.530 | rejected by local quality |
| mixed60 HEVC10 | 1/5 | 16.284 | rejected by local quality |
| hiddenlow60 HEVC10 | 1/5 | 11.192 | rejected by local quality |
| fractal36 HEVC10 holdout | 5/5 | 90.076 | rejected by aggregate bytes (11,044,923 vs 8,887,177), despite quality thresholds passing |
| H2648 1080p30 90s mixed contrast | 1/5 | 19.578 | rejected by 2 weak frames; locally improved mean/window scores alone would hide the loss |

All tested independent reference and encoded PTS checks passed prior to metric computation. For H2648, low extreme 35s selection revealed weak frames at the first test; the full baseline comparison was already known to exhibit 136 weak frames. Peak individual process RSS across the harness ranged roughly 361–372 MiB (369–381 thousand KiB); this excludes bot state, page cache and other processes and is not Railway headroom. The positive control's total measured overhead implies an optimistic break-even about 575s (~9.6 minutes), not a promise of amortization in production. A research result must not auto-enable AV1; no deployment or merge.

### Probe cost and throughput: falsifying optimistic extrapolation

Sequential same-host paired encodes at 4/8/12s from one fixed anchor on each of two neutral controls, followed by a full-source repeat with exact full-output byte sizes matching prior results and paired normalized PTS. No concurrent lab processes. Compare measured wall seconds saved per media second and the simple 4→12s differential slope (attempts to remove fixed startup overhead) to actual repeated full-encode savings.

| Source | 4s saving/media s | 8s | 12s | 4→12s slope | Full observed saving/media s |
| --- | ---: | ---: | ---: | ---: | ---: |
| slow45 | .3875 | .1129 | .2894 | .2404 | .1756 (33.268→25.367s) |
| fractal36 | .3145 | .3262 | .3375 | .3490 | .2586 (39.140→29.830s) |

Both slopes overestimate full throughput savings by ~35–37%; the raw four-second slow45 estimate overstates by 121%. Even measuring several lengths does not provide a validated lower bound. Different local scene complexity and startup/scheduling variance remain confounded. The repeated slow45 result preserves exact 9,115,998/8,805,577-byte outputs and gives 23.7% faster encode, while fractal36 still fails the size gate regardless of its 23.8% speed. Probe overhead estimates and break-even durations must remain explicitly optimistic, not activation criteria; do not use a one-sample speed estimate to promise whole-video performance. New experiments should use structurally diverse held-out sources and conservative duration/overhead accounting without claiming general guarantees. No production changes.

### Future integration constraints from current code (not implemented)

Reviewed current main `bot/utils/av1_probe_admission.py` (blob 8393ce5f5c45467032491644c68625b30fa5649c), `bot/utils/av1_admission.py` (204b41028ccc314a41451bbde4283229d6a67a0a), `bot/utils/av1_trial.py` (9313e2939dfb596a68c3585d8fcbfc76925e0874) and `bot/workers/auto/transcode_encode_exec.py` (fc3d4c06323c690f752b84e2159c865c5fd2bc55). Existing disposable AV1 probe geometry guards use 512/640/768 MiB floors depending on verified geometry, reject high/native UHD, and recheck fresh memory before launch. Existing measured AV1 foreground admission uses the actual final recipe/profile and a prefetch hold with durable defer; #931 only adds observed launch-time diagnostics. Do not replace or bypass these mechanisms with a sampled quality result.

A future opt-in gate would require a strictly qualified local source and exact effective reference/candidate argv (including filters, bit depth, cadence, trim, output mapping, governor and pinned executable). The new evidence harness is *not* the existing P8 Q43 tune5 trial; its P9 Q36 tune4 settings carry different evidence. Hold optional prefetch before probing, preserve any inseparable foreground transfer, serialize all disposable decode/encode/quality phases, and independently verify fresh **raw cgroup** headroom and cancellation for each phase; the existing AV1-only geometry floor cannot by itself qualify the x265 reference or two-input metric process. Unknown memory/geometry/cadence or pressure must skip the optional study and keep the original reference job, not defer or cancel an otherwise safe x265 job. A sampled pass must undergo the existing final-command and foreground-memory qualification again; source/argv changes invalidate earlier results. No full-length retry, no unbounded queues/cache, no additional daemon, no new delivery semantics. Any reusable cache should be bounded/TTL and keyed to exact source identity, final effective recipe, encoder build, sample plan and validation version, with negative/incomplete provenance distinct from success. This is a design boundary only: no new floor is proposed on the basis of process RSS alone. Whole-container memory/overlap validation on representative authorized neutral workloads and explicit rollout approval remain required.

Additional large-container scalability check: 2-hour neutral HEVC10 container generated by repeating verified slow45 with stream copy (3,114,052,427 bytes, 172,800 packets) in local tmpfs after checking available capacity. Bounded packet scan 1,090.411ms, 57,600 bytes fixed numeric bins, Python peak14,208KiB, child peak31,164KiB. Independent decoded witness at 7,190s returned 96 timestamps in 699.541ms (child max53,352KiB). Temporary 3.1GB fixture removed on completion. This specifically tests large-container/late-seek algorithm behavior in a memory-backed filesystem, **not real disk I/O** or Railway cgroup memory: tmpfs file storage itself occupies RAM and would be unsuitable for a 1GiB production container. Production must use existing on-disk source and deadline/fallback, and account for page cache, disk pressure and headroom; no actual long encode was performed.

### Another low-motion holdout: gradient + moving overlay

Generated independent 36s HEVC10 720p24 neutral synthetic rotating gradient with slowly moving procedural overlay and light seeded noise (5,158,556 byte source, SHA256 `4dda1fe49bd6146dc3b25ba4d5ac7e2fbb2ef2e7fbbd66ade27636c587afdf62`). 864 PTS per encode matched. The output is a synthetic 10-bit container, not evidence of native camera bit-depth fidelity. The earlier positive slow45 result does not generalize to this additional low-motion source:

| Recipe | Encode s | CPU s | Peak KiB | Bytes | VMAF | SSIM | Weak | Negative VMAF/PSNR/SSIM windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| x265 CRF26 | 23.028 | 44.246 | 384,628 | 2,212,710 | 95.728291 | .999426 | 0 | 0/0/0 |
| P9 Q36 T4 | 16.297 | 19.371 | 270,284 | 2,596,999 | 96.213731 | .999464 | 0 | 0/2/4 |
| P9 Q36 T4 QPC2 | 16.017 | 19.211 | 270,452 | 2,255,871 | 95.910692 | .999396 | 2 | 6/28/27 |
| P9 Q35 T4 QPC2 | 15.514 | 18.582 | 269,816 | 2,440,079 | 96.110948 | .999445 | 0 | 1/7/11 |

Baseline Q36 increases output size 17.37% and has negative local metrics. Temporal-layer QP compression Q36 QPC2 nearly matches size (+1.95%) but degrades mean SSIM, weak frames, and many local windows. Q35 QPC2 improves the tails relative to Q36 QPC2 but still exceeds size +10.28% and local quality fails. All fail strict admission. Motion label alone cannot qualify a source, and a candidate with acceptable overall size/mean quality may still lose local fidelity. No preset change.

The end-to-end neutral research gate was repeated on this holdout using the same existing P9 Q36 recipe. Packet plan 3/16/29/15/25s; largest-deviation extreme 15s first. Independent witness + reference/output PTS checks passed, but the first sample rejected on local quality (worst one-second VMAF -.046752, PSNR-Y -.308188; no >2 weak frames). Full qualification stopped after 13.138s wall including scanner and witness. This extends the known retrospective controls to eight sources (one sampled pass, seven rejections); it does not constitute field accuracy or approval to activate AV1.

### Spend additional RAM only when justified: LP1 → LP2 on positive control

Same-host paired repeat on the exact 45s slow-motion neutral HEVC10 720p24 source, P9 Q36 tune4 H4 LA8, two lab CPUs; change only SVT LP. LP1 repeat 25.772s, CPU30.539s, peak272,436KiB; LP2 21.528s, CPU35.092s, peak428,932KiB. Wall time **16.47% lower**, CPU time 14.91% higher and individual process peak +156,496KiB (~152.8MiB). Both outputs have exactly 8,805,577 bytes, all 1,080 decoded PTS match, every video packet's SHA-256 data hash, size, flags, PTS/DTS/duration fingerprint is identical (`c104aa1ef130844f11db6400806f728beede10f19000c9f90560d3179fe3f426`), and all recorded quality metrics/weak-frame and worst-window results match. Container file hashes differ (not claimed byte-identical containers). This is a genuine speed-memory exchange without changed video packets on this fixture, but the LP2 peak is higher than the x265 reference and not total container usage. Railway's 1GiB ceiling makes the extra ~153MiB consequential; no LP2 activation, new headroom floor, or extension to unsupported source families. Repeat on independent qualified neutral sources before proposing a source-scoped memory tier; if headroom is insufficient, retain LP1/reference. No deployment.

Independent 90s H2648 1080p30 mixed-contrast source (SHA `abb8175ca9d161d79caf9e054f316051bb8b6acd33c29e851d5b0054351243a1`) same-host LP1/LP2 repeat, same P9 Q36 T4 H4 LA8, decoder/filter/encoder2. LP1 73.323s CPU96.437s peak283,036KiB; LP2 58.607s CPU102.197s peak395,884KiB. Wall time 20.07% lower, CPU 5.97% higher, peak +110.2MiB. Both have identical 12,732,072 bytes, video packet SHA-256/timestamp fingerprint `e80650f0c8af41fcfcc1cec1703519d59dc66e51407423e9e3e97215729f2335`, all 2,700 PTS, mean metrics and per-frame/tail comparisons. The earlier H264 quality failure (136 weak frames and negative windows, +0.64% bytes against x265) remains unchanged; LP2 cannot make an unqualified recipe eligible. This replicates the speed-memory exchange but demonstrates different peak increments by source family. Current `measured_scaled_av1_floor` has distinct exact-argv P9 LP2/profile guards, and does not recognize this tune4/H4 P9 recipe simply from same codec/dimensions; avoid extrapolating or bypassing them. Next test reducing decoder threads only on this LP2 recipe and a native HEVC control, comparing exact packets and measured speed/peak; retain source-scoped evidence. No merge/deploy.

### LP2 decoder thread reduction: no reliable peak-memory saving

Adjacent same-host pairs with only input decoder threads 2→1 (output/filter threads remain2), full-frame metrics and exact video packet fingerprint unchanged for both sources:

| Source | DEC2 wall s / peak KiB | DEC1 wall s / peak KiB |
| --- | ---: | ---: |
| slow45 native HEVC10 | 21.523 / 410,180 | 21.796 / 428,132 |
| 90s H2648 downscale | 58.062 / 439,124 | 56.058 / 449,508 |

DEC1 did not lower peak here: +17.95K KiB and +10.38K KiB vs paired DEC2, while wall time was 1.3% slower or 3.45% faster depending on source. Prior identical-recipe LP2 DEC2 repeat peaks were 428,932 and 395,884 KiB, respectively, so allocation peaks vary materially even when bitstream and timing are nearly unchanged (H264 DEC2 range ~42 MiB). Do not infer a reduced memory admission floor from a single low peak or assume decoder thread reduction always reduces RSS. Reject this as a general LP2 memory optimization. Retain existing measured production guards, no deploy.

On slow45, requesting LA4/H4 at LP2 (instead of LA8) gives 21.774s CPU35.420s peak431,844KiB and exactly the same 8,805,577-byte video packet fingerprint/quality. The effective lookahead is not explicitly printed by the pinned encoder, so do not infer a real reduction in internal allocation; measured peak/time do not improve. Changing H4→H3 with LA8 at LP2 gives 22.271s CPU35.191s peak452,732KiB, 8,676,472 bytes (1.47% smaller vs prior AV1 H4), VMAF94.817991 SSIM.999283, zero weak and all45 positive windows versus x265; PTS aligned. This is a different bitstream and slightly improved aggregate size/quality on one clip, but slower and even higher peak than LP2 H4, so not a low-RAM optimization. Evaluate H3 at LP1 separately before concluding about its rate-distortion tradeoff. No new runtime setting.

LP1 H3/LA8 on the positive slow45 control: 27.283s CPU32.390s peak267,432KiB; exactly the same 8,676,472-byte packet fingerprint `6cab2660b706020eaad1adf5c69703b8ced8722c30e4636d1ea991ffacb37598`, metrics and all1,080 PTS as LP2 H3. Compared to earlier LP1 H4 repeat, size 1.47% smaller, aggregate quality slightly improved, still positive per-second windows vs x265, but about 5.9% slower in separate runs. Peak modestly lower than H4 repeat, within run variation; LP1 still far lower peak than LP2 H3. Candidate remains source-scoped/neutral-only. Independent 36s motion and 90s H2648 H3 tests in progress; do not assume this positive control transfers to other content.

Independent H3 LP1 Q36 checks complete. Native HEVC10 motion36: 26.534s CPU31.197s peak267,668KiB, bytes9,238,816 (+1.60% vs x265), VMAF96.701475 SSIM.998649, 50 weak frames vs H4's 43, negative windows1/30/7; reject. H2648 1080p30 90s: 74.348s CPU99.001s peak279,600KiB, bytes12,237,756 (-3.26% vs x265), VMAF95.058219 SSIM.998796, 123 weak vs H4's136, minimum VMAF delta -7.422, negative windows13/25/13; improves size and some temporal tails but still fails strict fidelity. All PTS align. H3 is not a universal upgrade; the sole positive slow45 result cannot authorize a profile expansion. LA4/H3/DEC1 variants do not justify lowering existing LP2 headroom. No production change.

### Reproducible exact-equivalence benchmark

Added standalone `docs/research/research_av1_lp_matrix.py` plus five offline unit cases (42 total research tests pass locally; exact draft file readback). It requires verified source and FFmpeg/ffprobe hashes, known duration ≤120s and CFR24/30 checked by source decoded cadence, bounded scratch capacity/temporary output, serial LP1/LP2 encodes with process-group cleanup on timeout, then packet SHA fingerprints, selected stream metadata including codec extradata hash, and decoded frame MD5 records. It performs no quality extrapolation, network, bot setting or runtime admission. Source/bitstream equivalence is a local research property and does not authorize a preset or memory tier. Example on a generated/verified neutral fixture:

```sh
python3 docs/research/research_av1_lp_matrix.py neutral.mkv \\
  --source-sha256 <verified_source_sha> --ffmpeg /path/to/ffmpeg \\
  --ffmpeg-sha256 <verified_ffmpeg_sha> --ffprobe /path/to/ffprobe \\
  --ffprobe-sha256 <verified_ffprobe_sha> --duration 45 --fps 24 --temp-root /tmp
``

Actual CLI paired repeat on slow45 on two lab CPUs: LP1 26.073s CPU31.096s peak275,444KiB; LP2 21.015s CPU34.534s peak389,432KiB. Both video packet signatures match previous `c104aa1e...`, bytes8,805,577, complete selected stream metadata/extradata SHA-256 match, and all1,080 decoded frame timestamp/hash records match (fingerprint `b3c899f46a6c8f26aa94e1c92459080ef755926d7f7dc695f5ce16ec44906b22`). The tool reports exact video equivalence, not whole-container hash identity. Wall time −19.4%, peak +~111.3MiB. The varying peak across repeated LP2 runs further argues against selecting a floor from the lowest observation. All temporary outputs cleaned. Hosted CI separately checked; no merge or deployment.

The same standalone LP tool also completed on the verified 90s H2648 1080p30 neutral fixture: LP1 71.133s CPU94.286s peak282,764KiB, LP2 58.480s CPU102.279s peak438,052KiB; exact 12,732,072-byte output, packet fingerprint `e80650f0c8af41fcfcc1cec1703519d59dc66e51407423e9e3e97215729f2335`, identical selected stream metadata/extradata, and all 2,700 decoded frame timestamp/hash records match (`cddd6eee6e96cef010d00e7eed5bdc33939c6e3b13ac223302804b3640950dd1`). Wall −17.8%, peak +151.6MiB. This confirms equivalence between LP variants, not equivalence to x265 for this previously rejected control.

Subsequently tightened the research CLI to require each output's decoded frame-record cadence to independently match the qualified source timeline using output millisecond tick; it can no longer accept both outputs merely matching the same wrong timestamps. Added a regression for same-count incorrect cadence, missing frame, and proper rounding; 43 combined offline tests passed, exact updated file readback. Updated CLI was exercised on an independent generated 8s 640x360 CFR30 fixture with 240 matched source/output frame records and identical LP1/LP2 video packet/metadata/decoded frame fingerprints. This is a short low-resolution tool verification, not extrapolated performance evidence. The 45/90s runs above used the earlier CLI variant; source cadence and packet/frame counts were checked there, the newly tightened exact witness check was validated separately. No runtime integration or deployment.

Tightened exact source-cadence CLI also completed on the independent 36s HEVC10 full-cadence motion control: LP1 27.199s CPU32.114s peak275,324KiB, LP2 20.437s CPU34.085s peak401,832KiB (24.86% faster, +123.5MiB). Both output 9,382,420 bytes, exact packet fingerprint `4ea8f3e50c9a93b016edda118b5dbc3e79aa7c91cb4570ec648986694916e198`, selected stream metadata/extradata equality, all 864 decoded source/output PTS qualifying, and identical decoded frame fingerprint `ad3bf75912733f54c3f7fa0c030c95c38c8798eef181e406224701594b0f52d0`. This is the third full-length neutral LP comparison source; the negative x265-relative quality/size gate remains negative. LP2 appears a reproducible engineering speed tradeoff for this pinned recipe, but validated source eligibility and whole-container headroom remain unresolved; never infer production safety or quality from LP equivalence alone. No runtime change.

### FFmpeg queue/thread-only controls and actual RSS composition

Sequential LP2 paired controls on two existing neutral fixtures, decoder2 and exact same codec settings; change only input queue256→8, filter threads2→1, or output threads2→1, with identical baseline repeated at the end. All ten encodes match respective baseline video bytes, packet SHA-256 fingerprint, selected stream metadata/extradata and decoded frame digest/source cadence exactly. Linux own-child /proc/status sampled every .5s; per-process peak from wait4. Local glibc default allocator environment (no production MALLOC variables yet):

| Source / variant | Wall s | Peak KiB | Max sampled anonymous KiB | Threads |
| --- | ---: | ---: | ---: | ---: |
| slow45 baseline | 22.769 | 448,628 | 413,212 | 46 |
| queue8 | 21.972 | 431,612 | 394,480 | 46 |
| filter1 | 21.450 | 432,368 | 394,316 | 45 |
| output1 | 22.762 | 445,628 | 413,020 | 46 |
| baseline repeat | 23.172 | 389,048 | 356,360 | 46 |
| H26490 baseline | 61.775 | 417,352 | 381,224 | 47 |
| queue8 | 64.301 | 438,016 | 400,920 | 47 |
| filter1 | 65.295 | 437,912 | 400,256 | 45 |
| output1 | 67.212 | 417,168 | 379,888 | 47 |
| baseline repeat | 61.783 | 439,048 | 400,920 | 47 |

Every variation's memory peak sits inside or very near the identical-recipe baseline spread; none shows a consistent meaningful saving across both sources. On H264 all three variants were slower. File-backed sampled process RSS stayed near32–33 MiB; most observed RSS is anonymous allocations, not mapped file pages. This does not independently identify exact encoder allocation types or whole-cgroup page cache. Slow45 same-command peak spread 58.2MiB, H26421.2MiB, reinforcing that a single run is insufficient. Reject queue/filter/output-thread changes as a general LP2 optimization.

Current main Dockerfile already sets `MALLOC_ARENA_MAX=2`, `MALLOC_TRIM_THRESHOLD_=131072`, `MALLOC_MMAP_THRESHOLD_=131072`. The local pinned dynamic executable links glibc (lab Debian 2.41), and previous local traces lacked those environment settings, so the next paired neutral control deliberately replicates those exact allocator variables and compares arena1 vs arena2/no-override on the same lab host. This is not a Docker edit or Railway measurement. Do not infer production memory safety from local allocator results alone.

### Existing production allocator settings explain much of the local peak spread

The pinned FFmpeg is dynamically linked to local glibc 2.41 (Debian lab, not Railway/Fedora itself). Two paired neutral LP2 sequences now explicitly set the three allocator environment variables already in current main Dockerfile, with arena2/arena1 repeated and no-override control last. Every run retains identical compressed video packet fingerprints, selected stream metadata, decoded frame hashes/source PTS and output bytes. No Dockerfile or live environment was changed.

| Source / env | Wall s | Peak KiB | Max sampled anonymous KiB |
| --- | ---: | ---: | ---: |
| slow45 Docker arena2 | 23.668 | 315,324 | 272,216 |
| slow45 arena1 | 23.059 | 314,656 | 266,812 |
| slow45 Docker arena2 repeat | 23.968 | 314,868 | 264,860 |
| slow45 arena1 repeat | 21.855 | 315,740 | 260,384 |
| slow45 no override | 20.946 | 428,484 | 391,484 |
| H26490 Docker arena2 | 64.577 | 322,680 | 281,404 |
| H26490 arena1 | 58.930 | 322,680 | 279,836 |
| H26490 Docker arena2 repeat | 67.883 | 322,388 | 286,288 |
| H26490 arena1 repeat | 65.866 | 322,828 | 279,496 |
| H26490 no override | 59.244 | 438,720 | 400,776 |

The existing Docker environment reduced local LP2 process peak roughly 26.5% on both controls and dramatically tightened observed repeat spread (<0.5MiB for arena2). It also had a wall-time cost relative to the separate no-override runs; these are sequential non-randomized lab measurements, not production timing guarantees. Arena1 versus existing arena2 did not materially reduce peaks and timing varied; no reason to change Docker. Most reduction appears in anonymous RSS. This supports retaining the already-configured allocator variables and **matching them in subsequent local comparisons**. Earlier no-override LP2 tests remain legitimate local observations but should not be interpreted as actual deployed-process estimates. Whole-container headroom/page-cache/other workers and different deployment libc build remain unmeasured here. Next repeat LP1 and LP2 together under those exact existing environment variables; no new runtime floor or feature activation.

### Paired LP1/LP2 under the current Docker allocator environment

Re-ran the tightened exact-equivalence CLI under `MALLOC_ARENA_MAX=2 MALLOC_TRIM_THRESHOLD_=131072 MALLOC_MMAP_THRESHOLD_=131072` locally. Each source uses its known duration/origin and verifies every decoded output PTS against qualified source cadence, packet data hashes/PTS, stream metadata/extradata, and decoded frame fingerprints. All exact as before.

| Neutral control | LP1 wall s / CPU s / peak KiB | LP2 wall s / CPU s / peak KiB | Wall reduction | Peak increment |
| --- | --- | --- | ---: | ---: |
| slow45 HEVC10 720p24 | 25.785 / 30.627 / 275,088 | 21.901 / 36.193 / 314,780 | 15.06% | 38.76 MiB |
| H26490 1080p30 | 71.249 / 93.642 / 280,004 | 60.480 / 105.242 / 322,088 | 15.11% | 41.10 MiB |

Under the existing environment the observed LP2 incremental peak is far smaller than earlier no-override runs; useful local throughput improvement without re-encoding differently. The absolute process peaks are about 307/315 MiB, still not proof of safe 1GiB container operation (other tasks, cgroup working set/file cache, allocator/libc build and actual source variability remain). The slow45 reference passes its prior strict quality study; the H26490 remains rejected versus x265 despite exact LP equivalence. Do not reduce current admission floors or activate LP2 on these local data. Existing Docker variables are not a new optimization to ship; they are already present. Next evaluate alternate local-only mmap threshold values to determine whether the existing 128KiB allocation boundary has any measurable speed/peak tradeoff, without changing global Docker settings.

Local mmap threshold sweep on slow45 LP2 (arena2, trim131072 held fixed), 64/128/256KiB, with 128/256 repeated: all five video packet/selected metadata/decoded-frame fingerprints exactly identical. Existing 128KiB wall21.048/21.250s peak318,120/317,956KiB; 64KiB 20.744s315,072KiB; 256KiB 23.077/20.945s315,672/315,388KiB. The small peak differences (~2–3MiB) are not a meaningful engineering win and wall-time variation shows no robust improvement across repeats. Do not tune global allocator knobs or change existing Dockerfile from this data. The large difference was enabling the already-existing allocator environment versus unset; the paired LP1/LP2 environment-matched results are the appropriate local comparison. No runtime change.

Third same-environment pair on independent motion36 native HEVC10: LP1 27.693s CPU32.536s peak274,708KiB; LP2 21.198s CPU35.704s peak314,776KiB. 23.45% wall reduction, incremental peak39.13MiB, exact9,382,420 bytes and all864 source-qualified decoded frame/hash, video packet and stream/extradata fingerprints. This corroborates the ~39–41MiB incremental peak observed under existing Docker allocator values across the three neutral controls; the motion36 recipe still fails its strict x265-relative quality/size study. Do not transfer local headroom savings into a lowered production guard; exact source/argv, content quality and whole-container validation remain separate requirements.


### Absolute effective CRF26 x265 comparison with the existing allocator environment

All three neutral controls were re-encoded sequentially on the same local two-CPU-affinity host using the same verified pinned binary, same 720p10 filter, GOP96, decoder/filter/output threads2 and input queue256. Existing Docker's arena2/trim131072/mmap131072 apply equally to x265 and AV1. The exact previously measured effective x265 CRF26 reference recipe is unchanged. Each new x265 packet fingerprint and output size matches its prior full-frame quality reference; every AV1 output matches its prior video packet, stream/extradata, decoded frame digest and size; independent source cadence qualification passes for all nine encodes. Prior quality results can thus be associated with the same compressed video, but the quality metrics were not measured again in this timing pass.

| Source | x265 wall s / CPU s / peak KiB | AV1 LP1 wall s / CPU s / peak KiB | AV1 LP2 wall s / CPU s / peak KiB | LP2 vs x265 wall / peak / bytes | Prior quality gate |
| --- | --- | --- | --- | --- | --- |
| slow45 | 40.810 / 78.515 / 383,564 | 27.876 / 33.031 / 274,760 | 22.863 / 37.764 / 314,888 | -43.98% / -17.90% / -3.41% | positive control |
| motion36 | 30.370 / 58.257 / 384,280 | 24.655 / 28.903 / 274,200 | 20.852 / 34.797 / 313,840 | -31.34% / -18.33% / +3.18% | reject |
| H26490 | 90.920 / 176.642 / 389,808 | 72.969 / 97.852 / 279,856 | 62.162 / 110.035 / 322,256 | -31.63% / -17.33% / +0.64% | reject |

LP2 CPU time fell 51.90%, 40.27%, 37.71% respectively versus the same-session reference. The x265 timings were slower than some earlier runs (notably slow45 32.035s previously vs 40.810s now); these are individual sequential comparisons, not universal speed guarantees. LP2 absolute process RSS is lower than x265 even under identical allocator settings, with only the prior slow45 control satisfying strict output size and frame-window quality. The other two still fail the quality/size criteria. These tests establish neither an admissible production classifier nor a whole-container peak budget on Railway. No code/preset/production modification or deployment. Keep the current floor and default unchanged.


### Activated trial recipe: independent longer neutral process-memory control

This is a separate comparison of the actual selected guarded production recipe P8/CRF43/tune5/LP1/H4/LA8 (scale-only, implicit GOP, 720p10) against its **nominal** pre-activation web x265 CRF28 fast scale-only reference (same as the original trial study). It is not the P9/CRF36/tune4 effective CRF26 matrix above. The verified H26490 1080p30 synthetic input was repeated twice with a concat demuxer (no source copies), 180 seconds total; independently inspected concat source PTS and verified all 5,400 output-frame records for each codec. Same local pinned binary, two-CPU affinity, two decoder/filter/output threads, current Docker allocator variables, sequential runs. Own-child RSS sampled every two seconds; peak from wait4.

| Recipe | Wall s | CPU s | Peak KiB | Output bytes | Sampled anonymous RSS quarter peaks MiB |
| --- | ---: | ---: | ---: | ---: | --- |
| x265 nominal CRF28 | 142.179 | 273.824 | 396,900 | 16,445,819 | 349.66 / 350.26 / 350.43 / 350.29 |
| SVT trial P8 Q43 T5 LP1 | 112.756 | 151.092 | 296,564 | 15,312,795 | 240.29 / 236.90 / 238.18 / 231.12 |

Observed AV1 wall -20.69%, CPU -44.82%, peak -25.28%, output bytes -6.89%; no upward anonymous RSS trend on this repeated 180s control. Exact source SHA abb8175ca9d161d79caf9e054f316051bb8b6acd33c29e851d5b0054351243a1; pinned FFmpeg SHA 080f4ec79a5f2a28e59cbacb4be1319dbefb7cf31fd5656418a9429c1b553e51. Packet SHA fingerprints x265 365cbf18576fe73d4bffd31e88c0996e8bdcebab4b134cfff8c302bd45a27272, AV1 42d7d90358cae6a5214bac065821064fa7529bb4835244bafe1542372df958c5. This time only cadence, frame count and encoding speed/size/memory were evaluated, not full-frame quality; prior 90s trial had a VMAF improvement and slight SSIM reduction. Repeated content, local Debian allocator and single FFmpeg process do not establish 2–3 hour content-dependent quality, Railway cgroup headroom, or a lower admission floor. Actual codec usage remains dependent on the existing exact production guard and is monitored separately. No code or deployment modification from this experiment.


### Coverage holdouts outside the active 1080p30 H.264 trial

Two new 24s neutral H.264 8-bit controls were locally generated and independently decoded, native 720p30 moving pattern and 1080p24 repeated-cadence mixed contrast/noise. The same current Docker allocator environment, pinned binary, 2-CPU affinity, decoder/filter/output threads2; all output PTS individually source-qualified. Nominal pair = web x265 CRF28 fast scale-only vs active P8/Q43/T5 LP1 scale-only, implicit GOP. Effective pair = observed x265 CRF26 denoise GOP96 vs research P9/Q36/T4 LP1 same denoise/GOP96. Full aligned VMAF, SSIM and luma PSNR for every frame, with one-second windows. These comparisons are not production eligibility tests.

| Control / reference | AV1 wall / peak / bytes change | VMAF mean delta | SSIM mean delta | VMAF frames losing >2 | Negative 1s windows VMAF / SSIM / PSNR |
| --- | --- | ---: | ---: | ---: | --- |
| 720p30 nominal | -14.15% / -27.02% / -4.46% | +1.709 | -0.000641 | 18/720 | 0 / 24 / 7 |
| 720p30 effective | -17.21% / -29.71% / +20.82% | +1.300 | +0.000319 | 12/720 | 0 / 0 / 1 |
| 1080p24 nominal | -30.31% / -25.75% / -21.12% | +2.558 | -0.000563 | 2/576 | 0 / 24 / 13 |
| 1080p24 effective | -19.96% / -27.71% / -2.45% | +0.524 | +0.000180 | 81/576 | 4 / 4 / 5 |

720p30 source SHA 0afa76be2de0c69f30d5fe871ccc78e0123193cbc4386b20119f1a34e37bf516, 1080p24 source SHA e3c955ffc679d685d1d023dcfd71a53504c0f2c57734927f6b5a82659be6f6cb. All four candidates reject the strict size plus frame/window quality criterion. In particular, tune5 improves VMAF but lowers SSIM across every one-second window on both nominal holdouts; don't expand the production trial simply because mean VMAF is higher.

A paired tune4 refinement on regenerated 1080p24 recipe (file SHA f0fff1ac9c9fd9b3647e8ca2fe20a42146767d190ab115f20725342ebfd9b1e3; different container bytes, independently re-qualified source; exact x265 output packet fingerprint and identical quality metrics to initial nominal control) held P8/LP1/H4/LA8 and changed only tune/CRF. x265 nominal 17.877s, 395,688KiB, 2,082,894 bytes. Q40 17.144s/297,028KiB/+15.58% bytes, 25 weak VMAF frames; Q41 15.952s/295,464KiB/+5.06%, 34 weak frames; Q42 15.836s/295,748KiB/-3.80%, 38 weak frames. All three have positive VMAF, SSIM, PSNR mean and every one-second window; Q42 is 11.42% faster, 25.26% lower peak RSS, +1.631 VMAF and +0.000445 SSIM, but still 38/576 frame losses >2 VMAF (worst -4.98). Thus even the closest nominal candidate is not strictly qualified; no expansion, no lower floor, no production change.


Further bounded attempts on the same 1080p24 neutral generation, each with independently verified source PTS and an actual fresh nominal x265 reference whose output packets and metrics match the preceding control. Container file hashes differ between regenerations; comparisons are within run, not inferred from source file SHA equality.

| Candidate | Wall / peak / bytes vs run reference | Weak VMAF frames (>2) | Negative VMAF / SSIM / PSNR windows |
| --- | --- | ---: | --- |
| P8 Q42 T4 H4 QPC2 | -14.84% / -25.45% / -33.68% | 70/576 | 4 / 4 / 13 |
| P8 Q42 T4 H4 QPC3 | -13.77% / -25.33% / -42.72% | 86/576 | 9 / 13 / 16 |
| P8 Q43 T4 H4 QPC2 | -5.00% / -25.26% / -39.31% | 83/576 | 8 / 9 / 15 |
| P8 Q38 T4 H4 QPC2 (near bytes) | -11.88% / -25.51% / -3.76% | 45/576 | 0 / 0 / 0 |
| P8 Q36 T4 H4 QPC3 (near bytes) | -10.81% / -25.06% / +3.77% | 43/576 | 0 / 0 / 0 |
| P8 Q41 T4 H3 | -3.49% / -26.07% / +8.08% | 33/576 | 0 / 0 / 0 |
| P8 Q42 T4 H3 | +3.36% / -25.97% / -0.97% | 52/576 | 0 / 0 / 0 |

All preserve cadence. QPC produces distinct packet fingerprints and large byte reductions at unchanged CRF, but its near-matched-size refinements are not better than Q42/H4/no-QPC (38 weak frames). Hierarchy3 does not improve the joint speed/size/tail requirement either. Reject these extensions; no reason to continue tuning this single repeated-cadence fixture in isolation. Broader independent source controls and/or runtime-safe content qualification are needed before any policy expansion. No production changes.


### Independent portrait HD and native HEVC10 holdouts

Added neutral 24s portrait 720x1280 H.264 8-bit at 30fps (scaled to height720) and native 1280x720 HEVC 10-bit/30fps. Same independently qualified 720 source PTS, full-frame metrics, allocator environment and paired reference recipes as preceding coverage test.

| Source / pair | AV1 wall / peak / bytes change | VMAF mean delta | SSIM mean delta | VMAF frames losing >2 | Negative 1s windows VMAF / SSIM / PSNR |
| --- | --- | ---: | ---: | ---: | --- |
| portrait HD nominal P8Q43T5 | +26.17% / -30.38% / -15.09% | +3.952 | +0.000250 | 0/720 | 0 / 2 / 0 |
| portrait HD effective P9Q36T4 | +1.76% / -31.07% / +52.01% | +1.945 | +0.001276 | 25/720 | 0 / 0 / 0 |
| native HEVC10 nominal P8Q43T5 | -16.54% / -26.41% / -3.74% | +1.687 | -0.000552 | 16/720 | 0 / 24 / 7 |
| native HEVC10 effective P9Q36T4 | -27.23% / -28.16% / +18.56% | +1.098 | +0.000285 | 21/720 | 1 / 0 / 2 |

Portrait nominal provides an interesting quality/size control with no frame losing >2 VMAF, but is slower and two SSIM windows remain negative. Other three candidates reject size, speed or quality. No expanded source scope or change to runtime policy.


Portrait nominal speed-first refinement on a regenerated neutral 720x1280 H.264 30fps input with fresh x265 nominal reference (10.041s, 220,524KiB, 854,042 bytes), same explicit source qualification and full-frame metrics. P9 Q42 T5 -20.12% wall/-32.42% peak/+13.48% bytes, +3.468 VMAF, +0.000149 SSIM, 3 weak frames, 0/7/0 negative windows; P9 Q43 T5 -22.11% wall/-32.69% peak/+3.46% bytes, +3.166 VMAF, -0.000089 SSIM, 3 weak, 0/15/0 negative; P9 Q42 T4 +2.85% wall/-32.20% peak/+34.74% bytes, +2.316 VMAF, +0.001520 SSIM, 19 weak, 0/0/0 negative. Faster P9 tune5 variants still miss size/tails, and tune4 is larger and slower. Reject expanding the active trial from these measurements.


### Sample evidence diagnostics: overlapping windows and local growth

The offline four-second sample summary now exposes sampled seconds vs unique coverage, overlap, local byte-growth offsets and an explicitly optimistic encode-only break-even projection. It still cannot admit any production codec and retains the aggregate size/time and per-frame/per-window thresholds. Witness flags now require actual booleans, and malformed timing/PTS evidence is rejected. All 45 local research tests pass.

Retrospective analysis of the previously positive slow45 control: five four-second tests covered only 17 distinct seconds (20 sampled seconds, 3 seconds overlap); two local windows grew by 3.93% and 2.07% despite aggregate bytes decreasing. The sampled reference/candidate encode times were 17.023s/12.730s. Simple observed-sample throughput projection with encode-only cost gives 138.612s break-even; including the actual 70.338s sample workflow overhead raises that same optimistic projection to 327.687s. Both are assumptions, not runtime guarantees or calibrated full-file predictions; earlier independent full-file timing gave substantially longer break-even. This makes the sampling bias and costs visible rather than treating a positive aggregate as production evidence. No runtime admission change.


### Coverage-aware anchor experiment (offline, not an admission rule)

Keep both measured packet-byte extrema fixed and consider moving each of the 10/50/90% anchors by at most three seconds, bounded by valid full four-second windows. Enumerate at most 7³ anchor combinations, reject any whose distinct window count exceeds the original plan, maximize the union of sampled seconds, then minimize total anchor displacement (and prefer fewer distinct windows for ties). This does not replace the original selector or alter runtime behavior.

Five locally retained neutral fixtures, with each source hash checked against its checkpoint, were scanned by the existing bounded planner:

| Fixture | Original offsets | Alternative offsets | Unique seconds | Window budget |
| --- | --- | --- | ---: | ---: |
| slow45 | 4,20,37,40,22 | 4,18,36,40,22 | 17 → 20 | 5 |
| grid60 | 6,28,51,26,17 | 6,30,51,26,17 | 18 → 20 | 5 |
| motion36 | 3,16,29,12 | unchanged | 16 → 16 | 4 |
| mixed60 | 6,28,51,15,38 | unchanged | 20 → 20 | 5 |
| h26490 | 9,43,78,51,35 | unchanged | 20 → 20 | 5 |

Across these five fixtures, unique coverage improved from 91 to 96 seconds with the same 24 windows. The local enumerator took 0.176–0.614 ms per plan after the packet scan. Three other prior controls were no longer available locally and were not rerun.

For the previously positive slow45 source (SHA-256 07c65da2d635cb7c84dfd2e1b010363ea04b6a1cfb5705ae01175bc0aa5cc98c), independently retested the two replacement windows with the same x265 CRF26 / AV1 P9Q36T4 recipes and allocator settings, source/direct-reference/output timestamp witnesses, and all 96 frame metrics per window:

| Offset | x265 / AV1 encode s | Weak VMAF frames >2 | Worst 1s VMAF / SSIM / PSNR delta | Total study s |
| ---: | --- | ---: | --- | ---: |
| 18 | 3.453 / 2.641 | 0 | +0.737602 / +0.0004105 / +0.902962 | 15.421 |
| 36 | 3.790 / 2.731 | 0 | +1.352239 / +0.0003067 / +0.851902 | 16.250 |

Both replacement windows satisfy the local quality thresholds and show shorter candidate encode times. Exact byte counts for these two outputs were not saved, so this is **not** a new complete aggregate size/time gate result. The neutral grid60 replacement was not encoded, nor was another independent full-file holdout qualified. Increased distinct sample coverage does not establish representativeness or prove full-file quality, and sampling costs remain much larger than planner time. Do not expand the active AV1 preset or change the production gate based on this experiment.


### Independent neutral 1080p30 screen/text motion holdout

A new 24s, 1920×1080 H.264 8-bit/30fps neutral screen-like source with moving text and a static grid, generated locally using FFmpeg lavfi and DejaVu fonts. No production media or audio. Compared exactly the nominal web CRF28 scale-only reference and effective adaptive CRF26 denoise reference separately, using the pinned FFmpeg build, existing allocator environment, two CPU cores, and independently verified source/output PTS for all 720 frames; full-frame VMAF, SSIM and PSNR-Y. Each regenerated container has a distinct SHA-256, but the effective x265 reference packet fingerprint and all reference metrics are identical across the three paired studies.

| Candidate / appropriate x265 reference | Wall / CPU / peak / bytes | VMAF mean Δ | SSIM mean Δ | Weak VMAF >2 | Negative 1s windows VMAF / SSIM / PSNR |
| --- | --- | ---: | ---: | ---: | --- |
| P8 Q43 T5, nominal | +14.75% / -27.07% / -25.20% / -10.43% | +0.625 | +0.000415 | 0/720 | 0 / 0 / 1 |
| P9 Q36 T4, effective | -18.95% / -44.72% / -28.19% / +18.04% | +0.773 | +0.000769 | 0/720 | 0 / 0 / 0 |
| P9 Q37 T4, effective | -19.15% / -43.97% / -27.82% / +9.47% | +0.727 | +0.000748 | 0/720 | 0 / 0 / 0 |
| P9 Q38 T4, effective | -23.62% / -47.62% / -27.92% / +2.35% | +0.505 | +0.000713 | 0/720 | 0 / 0 / 0 |
| P9 Q38.5 T4, effective | -15.92% / -42.18% / -28.02% / +2.35% | +0.505 | +0.000713 | 0/720 | 0 / 0 / 0 |
| P9 Q39 T4, effective | -18.56% / -42.89% / -28.22% / -2.52% | +0.435 | +0.000681 | 0/720 | 0 / 0 / 2 |

P9 Q39 gives 12.735 vs 15.638s wall time, 280920 vs 391360 KiB peak Linux FFmpeg RSS, 599932 vs 615442 bytes, and all 720 PTS. Mean PSNR-Y improves by 0.377dB but two one-second windows are negative (worst -0.1733dB); strict gate still rejects. Q38 gives positive every metric window but misses the exact size floor by 2.345%. Q38.5 produced identical packets and quality to Q38 in this fixture; do not presume fractional CRF gives a distinct SVT rate point. Nominal P8 remains more compact but slower. These are neutral source-specific results, not Railway total RAM or a validated production policy; no admission expansion or runtime change.

Source SHA-256 for initial pair f9dddc9df42007f72a4853844f9f3ab8fac82b51e013b642da304da0124416d7; Q37/Q38 study a3bed1d4d4ff7e740ecbf42b19b416a00db654d0a5a0ecb59b5c14c34b6fe32f; Q38.5/Q39 study 4de6a4fb600ccc55ee9ea0d6539080dac6bf7d7ddc4501981d0d2b1f2ed8cee5. Exact effective reference packet fingerprint fa609f3d6a1a3722c3eaaaf5b9c9af0877887adfeb04a89643070d83528efe5f in all three.


### Independent slide/chart source and Q41 cross-source rejection

New 24s 1080p30 H.264 8-bit neutral generated slide/chart sequence, with background scene changes, four fixed chart bars, moving neutral text and low temporal noise in the final segment. Pinned binary, allocator, two CPUs, effective x265 CRF26 denoise/GOP96 reference, matched filters and all 720 output timestamps; same full-frame quality thresholds. A regenerated source for Q40/Q41 has a different container SHA, but reference packets and all reference metrics are identical.

| Effective candidate | Wall / CPU / peak / bytes vs x265 | Mean VMAF / SSIM / PSNR-Y delta | Weak VMAF >2 | Negative 1s windows VMAF / SSIM / PSNR |
| --- | --- | --- | ---: | --- |
| P9 Q36 T4 | -23.05% / -45.70% / -27.47% / +19.53% | +0.529 / +0.000640 / +5.007 | 0 | 0 / 0 / 0 |
| P9 Q39 T4 | -17.28% / -41.47% / -27.54% / +3.67% | +0.436 / +0.000592 / +3.722 | 0 | 0 / 0 / 0 |
| P9 Q40 T4 | -20.29% / -43.57% / -27.45% / -0.65% | +0.435 / +0.000573 / +3.569 | 0 | 0 / 0 / 0 |
| P9 Q41 T4 | -24.48% / -47.82% / -27.40% / -4.25% | +0.405 / +0.000558 / +3.067 | 0 | 0 / 0 / 0 |

Q41 matched the strict joint gate on this source: x265 14.329s / 387544KiB / 327071 bytes, AV1 10.822s / 281372KiB / 313175 bytes; no weak VMAF frames, all 24 one-second windows nonnegative on each metric. Worst window VMAF +0.05118, SSIM +0.000356, PSNR-Y +1.54381. Initial source SHA c21f337d025fa0fd57c7dcece5bb03e6d0139a06b90c40f82d5551602de9973c; Q40/Q41 source SHA 2e130856dbb47e2503422a7937b064af9ccac3c4821ce4bdcf3b9d27b45a72f5; reference packet fingerprint 397b77e5fd9b5b71eaf306d68e40b0511bcb7208b465ce8d4ed438d5eacfe1f2.

As a cross-source control, independently regenerated the earlier moving-text/grid screen fixture and tested Q41 at the same effective recipe. Source SHA 07b61ea84508e3806ef0aeb4bbb20c0dbcde7d7f3014dc568fa9c60e88e5331c, same effective reference packets/quality as earlier. Q41 is 18.93% faster, 45.39% less CPU, 27.92% lower peak FFmpeg RSS and 14.38% smaller, with mean VMAF +0.195, SSIM +0.000644, PSNR-Y -0.008. But seven VMAF and thirteen PSNR one-second windows are negative (worst -0.16574 and -0.55910 respectively). All 720 timestamps qualified, no frame lost >2 VMAF. This explicitly rejects generalizing Q41 even to other screen-like content. The positive slide fixture is not a production admission rule, and no runtime settings changed.


### 120-second repeated-slide Q41 memory/cadence soak

To inspect whether the short positive slide fixture's memory advantage survives longer encoding, locally regenerated the same neutral 24s slide pattern (source SHA c9f8ab75b97962d2d7aca5c17003610939b660ff473bc0d98b161e6c893ca74f), concatenated five repetitions with the independent source PTS check, and encoded the 120s stream with the actual effective x265 CRF26 / P9Q41T4 pair, identical filter/GOP and allocator settings. Both outputs passed all 3600 decoded source-aligned timestamp checks.

| Metric | x265 | AV1 | Change |
| --- | ---: | ---: | ---: |
| Wall seconds | 73.101 | 57.479 | −21.37% |
| CPU seconds | 140.596 | 77.426 | −44.93% |
| Peak FFmpeg RSS (KiB) | 392660 | 282376 | −28.09% |
| Output bytes | 1618114 | 1529878 | −5.45% |
| Sampled anonymous RSS max per elapsed quarter (KiB) | 358660,354024,354024,354116 | 229244,222136,229664,222352 | no upward trend in this run |

The memory time series does not show an accumulating anonymous RSS high-water trend over the four quarters for either codec. This is a two-minute **repeated neutral fixture**, not an independent quality holdout or proof of 2–3 hour memory stability. Full 120s per-frame quality was not remeasured here; the strict quality pass is the earlier 24s slide test only. FFmpeg child RSS excludes bot/other processes and is not total Railway cgroup RAM. A different 24s screen fixture already rejected Q41, so this does not expand production admission.


### Independent high-motion/texture holdout (effective CRF26)

A 24-second neutral testsrc2-derived H.264 8-bit 1920x1080 30 fps source was independently generated with a panning crop, continuous small-angle rotation, a bounded temporal-noise interval and fade-in/out. Unlike the slide/grid controls, it stresses motion and texture. Source SHA-256 `4998b23400f92242f33650c7680ac481ae185edfe4cab4f0e40b50f82842a8ab`, 26,205,582 bytes. Pinned FFmpeg, 2 CPU affinity, same allocator, effective denoise/scale and explicit GOP 96. All 720 source-aligned PTS checks passed for each output, all frames scored. Reference x265 CRF26: 28.778 s, CPU 55.163 s, 394800 KiB peak, 3882889 bytes, VMAF 93.714996, SSIM 0.99806908, PSNR-Y 43.350072. Reference packet fingerprint `b9f1f41c5a41db982cb689f6af770492e6a931777bd93ee9b1109ae3419dd466`.

| Candidate | Wall / CPU / peak RSS / bytes vs x265 | Mean VMAF / SSIM / PSNR-Y delta | Frames losing >2 VMAF | Negative 1s windows VMAF / SSIM / PSNR |
| --- | --- | --- | ---: | --- |
| P9 Q39 T4 (LP1, LA8, H4) | −10.425% / −41.392% / −27.822% / −12.390% | −0.88244 / −0.00021740 / −0.74042 | 269/720 | 22 / 23 / 24 |
| P9 Q41 T4 (LP1, LA8, H4) | −17.100% / −45.723% / −27.736% / −24.440% | −1.23524 / −0.00033195 / −0.94638 | 306/720 | 23 / 23 / 24 |

Q39: 25.778 s, 284960 KiB, 3401805 bytes, worst 1s VMAF −2.20841; Q41: 23.857 s, 285300 KiB, 2933919 bytes, worst 1s VMAF −2.59831. Both strictly **reject**; substantial efficiency is not a reason to sacrifice quality. The earlier slide Q41 success does not transfer to moving detailed texture. No runtime admission, preset or deployment change based on this result.


Size-matched refinement on the same regenerated panning-texture fixture (container SHA `efce12993b0b087ee5a68d658ec9a79e7da10d9a890e97836dff0dc9b5df2ac4`; reference packet fingerprint, output bytes and all three mean metrics reproduced exactly). Repeat reference 28.861 s, 55.217 CPU seconds, 395480 KiB. All 720 timestamps and per-frame scores qualified for both:

| Candidate | Wall / CPU / peak RSS / bytes vs x265 | Mean VMAF / SSIM / PSNR-Y delta | Frames losing >2 VMAF | Negative 1s windows VMAF / SSIM / PSNR |
| --- | --- | --- | ---: | --- |
| P9 Q37 T4 | −16.604% / −46.306% / −27.794% / +3.140% | −0.29257 / −0.00003574 / −0.37176 | 194/720 | 18 / 17 / 22 |
| P9 Q38 T4 | −17.317% / −46.904% / −27.712% / −5.428% | −0.62636 / −0.00013578 / −0.57069 | 222/720 | 20 / 21 / 24 |

Q37: 24.069 s, 285560 KiB, 4004823 bytes; Q38: 23.863 s, 285884 KiB, 3672116 bytes. At the measured matching-size boundary, Q37 already exceeds reference bytes and still loses quality; Q38 is smaller but fails all three metric-window gates. Do not promote either recipe or infer a universal CRF from the slides result. No production change.


### Temporal filtering as a separate allocation/quality lever

The [SVT-AV1 parameter documentation](https://github.com/AOMediaCodec/SVT-AV1/blob/main/Docs/Parameters.md#av1-specific-options) describes temporal-filter control, not a guarantee of quality or compression. Test weaker filtering and disabling it at the same CRF, preset, LP1/LA8/H4/T4 on our pinned FFmpeg/SVT build. All compared outputs had 720 verified source PTS and complete per-frame metrics. No production admission or memory floor changes.

**Moving texture:** independently regenerated the same pan/rotation/noise fixture, SHA `dcfc74c8fff00ef3197c259056cd8dfa33aa5b185a2966ca5c97854c1c28256e`. The x265 packet fingerprint, bytes and reference quality reproduced exactly; reference timing in this run 31.583 s / CPU 60.646 s / 395188 KiB / 3882889 bytes.

| P9 Q38 T4 candidate | Wall / CPU / peak / bytes vs x265 | Mean VMAF / SSIM / PSNR-Y delta | Weak frames >2 | Negative windows VMAF / SSIM / PSNR |
| --- | --- | --- | ---: | --- |
| tf-strength=1 | −19.045% / −46.051% / −27.772% / −3.738% | −0.60218 / −0.00013465 / −0.47787 | 227/720 | 21 / 22 / 22 |
| enable-tf=0 | −26.061% / −51.779% / −37.830% / −3.297% | −0.67266 / −0.00013131 / −0.42909 | 240/720 | 21 / 22 / 22 |

Weaker filtering: 25.568 s, 285436 KiB, 3737760 bytes. Off: 23.352 s, 245688 KiB, 3754879 bytes. Output packet fingerprints differ from default Q38; the measured child memory peak with filtering off was about 14.1% lower than the earlier default Q38 (285884 KiB), but both candidates fail the strict quality gate. This is not a universal shortcut.

**Slide positive control:** same previously successful neutral slide fixture, regenerated SHA `4c742b1ed7ae46ece29db7cec913a54acc6385b6bf2bf1efc1b68a6cc59b138c`; previous reference packet fingerprint and metrics reproduced exactly; new x265 run 20.910 s, CPU 40.036 s, peak 387688 KiB, 327071 bytes. The default AV1 packet/quality/bytes also reproduced exactly. Comparing both AV1 candidates with the *same run* reference:

| P9 Q41 T4 candidate | Wall / CPU / peak / bytes vs x265 | Mean VMAF / SSIM / PSNR-Y delta | Weak frames >2 | Negative windows |
| --- | --- | --- | ---: | --- |
| Default TF | −42.133% / −57.568% / −27.400% / −4.249% | +0.405315 / +0.00055789 / +3.067282 | 0 | 0 / 0 / 0 |
| enable-tf=0 | −41.224% / −56.627% / −37.628% / −4.121% | +0.395952 / +0.00055089 / +3.029957 | 0 | 0 / 0 / 0 |

TF off 12.290 s, CPU 17.365 s, peak **241808 KiB**, 313593 bytes vs default AV1 12.100 s, CPU 16.988 s, 281460 KiB, 313175 bytes. Off lowered peak child RSS by **14.09%** (~38.7 MiB) relative to default AV1 with +1.57% wall and +0.13% bytes; still faster and smaller than the effective x265 reference in this run, all 24 quality windows positive, no weak VMAF frames. Worst window deltas +0.066836 VMAF, +0.000353 SSIM, +1.334512 PSNR. The reference timing was slower than earlier repeats (e.g. 14.329 s earlier), so the 41% wall gain is run-specific; even against that earlier reference time the new wall result is faster, not a controlled cross-run claim. This establishes a plausible memory mechanism on two neutral fixtures, not production cgroup RAM or independent broad quality admission. Repeat and independent quality controls before considering a new narrowly qualified floor; motion control remains negative.

### Repeated 120-second full-quality and memory comparison (Dec 30, 2026)

The previous 120-second slideshow soak verified cadence and memory, but not full-duration quality. Repeat the exact neutral 24-second slides five times using the concat demuxer (120 seconds, source SHA `643af2cef2876174d7616b71258e91ed39d2687927ca067dc13a8e46dfea7fb6` for the regenerated 24-second container). Same pinned FFmpeg/SVT build, allocator settings, two CPUs, effective x265 CRF26/G96/denoise and P9Q41T4 LP1/H4/LA8 with or without temporal filtering. Independently decode and verify all 3600 source/output normalized frame timestamps (1 ms tolerance), then compare every frame to the identically filtered source with VMAF, float SSIM and PSNR-Y, including all 120 one-second windows. The x265/default AV1 video packet fingerprints and file sizes exactly reproduce the previous 120-second memory-only run despite regenerated container metadata.

| Candidate | Wall s | CPU s | Peak child KiB | Bytes | Mean VMAF / SSIM / PSNR-Y | Weak VMAF frames >2 | Negative 1s windows VMAF / SSIM / PSNR |
| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |
| Effective x265 CRF26 | 103.416 | 200.916 | 392880 | 1618114 | 96.617358 / 0.99911052 / 50.070179 | — | — |
| AV1 default TF | 71.767 | 95.452 | 283196 | 1529878 | 96.995754 / 0.99968679 / 53.032676 | 0 | 4 / 0 / 0 |
| AV1 TF off | 70.559 | 95.574 | 247308 | 1530285 | 96.986780 / 0.99967979 / 52.963425 | 0 | 7 / 0 / 0 |

Default TF: −30.60% wall, −52.49% CPU, −27.92% peak, −5.45% bytes versus same-run x265. TF off: −31.77% wall, −52.43% CPU, −37.05% peak, −5.43% bytes; versus default TF, −1.68% wall, +0.13% CPU, −12.67% peak (35.0 MiB), +0.027% bytes. Sampled anonymous RSS quarter maxima (KiB): x265 [353728,353996,354044,354068], default AV1 [227220,222180,222724,222564], TF off [206016,206412,206536,206564]. No meaningful increasing trend during this bounded run.

**Both fail the strict full-duration quality gate**, even though their 24-second controls passed, no frame lost more than two VMAF points, average quality improved, and SSIM/PSNR windows are all positive. Default's worst VMAF window −0.064055, TF off −0.056058, with four and seven negative windows respectively. Loop boundaries and encoder state can alter full-length quality; do not infer universal equivalence or relax the gate. These are small local negative windows on repetitive neutral content, not an hours-long guarantee, real Railway cgroup measurement, or authorization for a new production admission threshold. The off setting is a reproducible child-memory saving worth studying, not a safe default. 

**One matched-size refinement: Q40 with TF off (120 seconds).** Regenerated 24-second source container SHA `1b90cc3fd5bce08b5a52d721b6da7acfeb2db9936656902d482c5a07f3b55c5d`; exact prior x265 video packet fingerprint, bytes, and frame-quality means reproduced. Fresh x265 reference 105.062 s, CPU 203.457 s, peak 392480 KiB, 1618114 bytes. P9Q40T4 LP1/H4/LA8, TF off: 73.572 s, CPU 100.057 s, peak 246896 KiB, 1586613 bytes; −29.97% wall, −50.82% CPU, −37.09% peak, −1.95% bytes. Every one of 3600 decoded timestamps matched. Mean VMAF/SSIM/PSNR 97.029041/0.99970285/53.483473, delta +0.411683/+0.00059233/+3.413294; no frame lost more than two VMAF points; only **one negative VMAF window, second 114**, delta −0.0032004; zero SSIM/PSNR negative windows, worst positive windows +0.00038733/+2.695137. Sampled anonymous RSS quarter maxima [206020,206324,206408,206428] KiB. Near-equivalence on this particular repetitive source, but still a strict rejection; preserve the predeclared no-negative-window gate and independent motion rejection. No production change or generalization. Different source geometries/content/durations need independent controls rather than further optimizing against this same fixture.

### Independent 25fps H.264 dashboard holdout

A genuinely different neutral 36-second 1920x1080 H.264 8-bit source at 25fps (different chart design, labels, motion, color cutaways and noise) SHA `d589486459fd2f5c95bd934a664a4b9357a796208f007a1b02c401c08721ac37`. Same pinned binary, allocator and CPU bounds; extrapolate the effective CRF26/denoise reference with explicit four-second GOP 100 for **both** encoders. This is a controlled neutral test, not evidence of the actual web preset's 25fps command. All 900 source/output decoded timestamps independently align within 1 ms.

| Recipe | Wall s | CPU s | Peak child KiB | Bytes | Mean VMAF / SSIM / PSNR-Y |
| --- | ---: | ---: | ---: | ---: | --- |
| x265 reference | 25.518 | 49.514 | 388436 | 374741 | 96.384661 / 0.99969977 / 51.456970 |
| P9Q40T4 LP1/H4/LA8 TF off | 18.487 | 24.955 | 240488 | 340076 | 96.810084 / 0.99991457 / 53.365357 |

AV1 −27.553% wall, −49.600% CPU, −38.088% peak and −9.250% bytes, mean metric deltas +0.425422/+0.00021480/+1.908387; zero >2 VMAF losses, zero negative VMAF windows (worst +0.0138302), but one negative SSIM window (worst −0.00000044) and three negative PSNR-Y windows (worst −1.387308). **Strict reject** despite positive average metrics and lower resource use. Do not transfer the near-pass 120-second 30fps slideshow setting to new cadence/source families, and do not relax the gate on this new negative control. Video packet fingerprints x265 `8f0164d4089fe5f1e085c9ed5ce57a87fb024eae41ee686af8a6921394c91c58`; AV1 `714f739eed1bcb8b86dd680f13c58c17f6b59409e71c8d60252e0e894099f2f9`.

### Adaptive temporal filtering control

The upstream [SVT-AV1 options](https://github.com/AOMediaCodec/SVT-AV1/blob/main/Docs/Parameters.md) describe `enable-tf=2` as the adaptive mode. Test the pinned build with the existing neutral motion and slide controls, same effective CRF26/G96 reference, P9 tune4 LP1/H4/LA8 and matching CRFs from the earlier filtering studies. It accepted the option and distinct output packets confirm a changed bitstream. All 720 decoded source/output timestamps verified on each fixture, exact prior x265 packet fingerprints, bytes and mean metrics reproduced.

| Neutral source / recipe | x265 wall / CPU / peak KiB / bytes | AV1 wall / CPU / peak KiB / bytes | Mean VMAF / SSIM / PSNR-Y delta | Weak frames >2 | Negative windows |
| --- | --- | --- | --- | ---: | --- |
| Pan/texture 1080p30 Q38 | 35.502 / 68.204 / 394564 / 3882889 | 24.968 / 30.505 / 285012 / 3748207 | −0.629611 / −0.00013087 / −0.434760 | 237 | 21 / 21 / 22 |
| Slides 1080p30 Q41 | 16.643 / 31.188 / 387596 / 327071 | 12.229 / 15.604 / 281628 / 313398 | +0.383759 / +0.00055527 / +3.052836 | 0 | 1 / 0 / 0 |

Source containers: motion `532722eadeb8cbacead8884fe90140c21bcc66c8b9ba48e4618c5b89b7c87fdb`, slide `1569c52034fe013e5a6216a9d52987d757704df5a0e6f3ced5cbb3904973199a`. Motion versus same-run x265 −29.672% wall / −55.274% CPU / −27.765% peak / −3.469% bytes; slide −26.522% / −49.968% / −27.340% / −4.180%. Adaptive mode retains approximately the default temporal-filter memory allocation, not the ~35–40 MiB child savings from TF off. **Both reject:** motion large per-frame/window regressions, slide one negative VMAF window (worst −0.010170). No conservative reason to adopt adaptive mode given these controls. Do not generalize or alter production admission.

### Screen-content anti-alias aware control

The upstream [SVT parameters](https://github.com/AOMediaCodec/SVT-AV1/blob/main/Docs/Parameters.md) describe `scm=3` as an anti-alias aware adaptive screen-content mode. Test it as the only change from P9Q41T4 LP1/H4/LA8 on the earlier moving grid/text 1080p30 H.264 neutral control, same effective CRF26/G96/denoise x265. Source container SHA `42b96e9f23ebdb31e353cf2e5ff0c48b92cdf1c54d9a640be4aba50d5a923ca9`; 720 independent decoded PTS. Fresh x265 18.276 s, CPU 34.783 s, peak 391164 KiB, 615442 bytes. AV1 13.735 s, CPU 17.231 s, peak 281488 KiB, 526967 bytes, −24.847% wall / −50.461% CPU / −28.038% peak / −14.376% bytes. Both reference and candidate reproduce prior packet fingerprints exactly; AV1 fingerprint `c9e1615f1a7818d376ed0ee0f280f789d4479379583e66ece9fbdfacbc62d616` and all quality means match the default screen-detection test. Thus this setting did **not** change encoded video packets on this fixture, and time variation is not evidence of a speed improvement from the toggle. Mean deltas +0.195300 VMAF / +0.00064422 SSIM / −0.008003 PSNR-Y; 0 >2 VMAF loss, 7/0/13 negative windows. Strict reject; do not adopt or broaden production settings from a no-effect control.

### Exact-video AV1 input queue-size control (current trial recipe)

Instead of changing codec quality or CRF, compare FFmpeg input packet queue defaults to explicit sizes 8 and 256, two repeats in mirrored order (default, 8, 256, 256, 8, default). Neutral previously generated 24-second H.264 source SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, pinned build/allocator/two CPUs. P8Q43T5 LP1/H4/LA8 scale-only matches trial video recipe; **video-only** (no audio/subtitle output). All six results are exactly equivalent: identical 2095306 output bytes, packet fingerprint `895f7bc349fa875c74a6e11a4faafd0d6c07ca44a564548ece70a106a7498cb9`, complete stream metadata/extradata and all 720 independently source-aligned decoded frame timestamps and frame hashes `54cf3358da3e43d2c42c08dda02bbe8f05cd40c69413210ab7115f99064baead`.

| Input queue | Wall seconds (two runs) | CPU seconds | Peak child KiB |
| --- | --- | --- | --- |
| Default (no explicit flag) | 18.041 / 17.446 | 23.451 / 22.838 | 295572 / 295848 |
| 8 | 17.337 / 17.446 | 22.571 / 22.735 | 295604 / 296232 |
| 256 | 18.142 / 17.341 | 23.394 / 22.804 | 295892 / 296248 |

Queue 8 median wall about 2% lower than default, but repeat timings overlap and memory is slightly higher; all six peaks span less than 0.7 MiB. No meaningful repeatable improvement, no justification to alter the current default or admission floor. This is an exact-output AV1-vs-AV1 execution experiment only; it does not establish AV1-vs-x265 quality superiority or production cgroup behavior.

### Exact-video scaling filter thread control: independent replication

Compare one versus two FFmpeg scale-filter threads without changing the current trial video recipe (P8Q43T5 LP1/H4/LA8, scale-only, decoder/output threads two, default input queue, video-only). Mirror run order for each of two independent neutral H.264 1080p30 sources. Within each source all four output packets, stream metadata/extradata, bytes and 720 independently source-aligned decoded frame hashes are identical.

| Neutral source / filter threads | Wall s (two runs) | CPU s | Peak child KiB |
| --- | --- | --- | --- |
| Canary / 2 | 18.242 / 17.940 | 23.432 / 23.234 | 296128 / 296156 |
| Canary / 1 | 17.343 / 17.341 | 22.462 / 22.524 | 294964 / 295016 |
| Independent motion texture / 2 | 21.144 / 21.254 | 25.696 / 26.231 | 297232 / 297180 |
| Independent motion texture / 1 | 21.953 / 21.051 | 26.615 / 25.627 | 296288 / 296256 |

Canary source SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, 2095306 bytes, packet/frame fingerprints identical to above. Single filter thread median wall 17.342 versus 18.091 s (−4.14%), CPU median −3.59%, child peaks roughly 1.1 MiB lower. Independent motion source SHA `0dbc0af98c64aa24918cabed5ef42a4af9194c4d6bd49394255576bc0ea0c6f2`, 2692187 bytes, packet fingerprint `9ec9618f844867963d64b8168f69c273648e570591159d9ec09457658826488a`, decoded frame fingerprint `d097d3d462504428e2e799521220d564d4d60d64b8718baaaa8854f6554cccab`. Single filter thread median 21.502 versus 21.199 s (+1.43%), CPU median +0.61%, child peaks ~0.9 MiB lower. Small canary speed gain does not reproduce on motion control; retain current two-thread filter settings and trial floor. Exact-video equivalence is within AV1, not AV1-versus-x265 quality proof.

### Previously untested 60fps neutral cadence control

A new 18-second 1920x1080 H.264 8-bit neutral pan/rotation/texture/fade at 60fps, SHA `9b8514273a06f954a6dcf02d426c9e4bad0302b43105d0c3a0ac5527e40c0055`. Both encoders use the same effective CRF26 scale/denoise reference filter and explicit four-second GOP 240 (controlled extrapolation, not a verified web preset for 60fps). Pinned build, same allocator and two CPUs, P9Q38T4 LP1/H4/LA8 TF off. Verify every one of 1080 source/output decoded timestamps independently.

| Recipe | Wall s | CPU s | Peak child KiB | Bytes | Mean VMAF / SSIM / PSNR-Y |
| --- | ---: | ---: | ---: | ---: | --- |
| x265 | 44.222 | 85.482 | 392456 | 2888010 | 91.630794 / 0.99782881 / 42.995776 |
| AV1 Q38 TF off | 31.268 | 38.613 | 243688 | 4390142 | 91.852751 / 0.99802577 / 43.339312 |

AV1 −29.293% wall, −54.829% CPU, −37.907% peak, **+52.013% bytes**, mean metric deltas +0.221957/+0.00019696/+0.343536; 180/1080 weak VMAF frames, 9/1/1 negative windows (worst −0.731480 VMAF, −0.0000505 SSIM, −0.073178 PSNR-Y). Strict reject on both size and quality, even though average metrics and process memory improve. This does not justify expanding the measured 24–30fps admission rules to 60fps. Packet fingerprints x265 `a6eaf9ccb5b427de158994622a52b69e9ab5ed1cc274bb26527c10a3d3793fc2`, AV1 `c08e1464e538c00d045c33b84f506beafc7f7c34bf9311024e1fbdd5271a31dd`.

### Multi-stream trial memory and preservation control

Use the prior neutral synthetic canary, remux identical video with its original silent stereo AAC, an independently generated 5.1-channel silent AAC track and two neutral SRT cues (no private media). Remuxed source SHA `b1585db6b08d30a24b93282cd49a9dc9371e9a1a8598dffaa00d6e35918f337d`. Encode the same 720 input frames with the P8Q43T5 LP1/H4/LA8 trial video recipe, pinned two-CPU binary/allocator, default queue. Compare video-only to full maps twice in mirrored order; full mode maps both audio tracks to stereo 64k Opus and copies the subtitles, as in trial recipe.

| Maps | Wall s (two runs) | CPU s | Peak child KiB | Total bytes |
| --- | --- | --- | --- | ---: |
| Video only | 18.040 / 17.044 | 23.448 / 22.245 | 296460 / 295712 | 2095306 |
| Video + 2 audio + SRT | 17.440 / 17.835 | 23.049 / 23.238 | 305352 / 311504 | 2117593 |

All four runs have identical **video packets and all 720 source-aligned decoded frame hashes** (same fingerprints as prior canary). Full map produced AV1 + Opus + Opus + SubRip, both audio tracks stereo, language tags eng/deu and subtitle eng preserved, extracted subtitle text exactly contains both test cues, output 24.008 s vs 24.000 s video-only. Full output size +22287 bytes for these deliberately silent streams, not a realistic audio bitrate estimate. Full map peak 8.7–15.4 MiB above the video-only repeats; max full peak 304.2 MiB. Wall timings overlap. This validates local multi-stream overhead and preservation for a short neutral fixture, not production total RAM or a reason to lower the existing 576 MiB admission floor. Sources with additional tracks, complex filters, higher bit depth or long durations require separate validation.

### Longer multi-stream neutral memory/cadence check (120 seconds)

Repeat the prior neutral canary video five times with exact 24-second concat durations and independently generated stereo and 5.1 silent AAC tracks, two SRT cues including one at 112s. Single remuxed neutral input SHA `a82f6b4f8a67f0434eb68d157a612cb9b6b00090d8fb6112316d959780beed4c`. Same pinned P8Q43T5 LP1/H4/LA8 trial video recipe, scale-only, default queue, decoder/filter/output threads two. Source and each decoded output independently verify all 3600 normalized picture timestamps.

| Maps | Wall s | CPU s | Peak child KiB | Total bytes | Sampled anonymous RSS quarter maxima KiB |
| --- | ---: | ---: | ---: | ---: | --- |
| Video only | 92.116 | 119.918 | 296060 | 10479010 | 236488 / 255676 / 243440 / 238504 |
| Video + 2 audio + SRT | 94.543 | 124.185 | 318276 | 10587698 | 249628 / 254920 / 256668 / 263640 |

Video packet fingerprint `b2488ead63b1661d06f12b754a5f470e6b0bebaae8d121e69690a9bb437765ea` and decoded video frame fingerprint `c242803d264e3d4cfb682ed01e2f404a3410682315e849b0a7522d293ee9c7a9` are identical, all 3600 source-aligned frames. The full mapping preserves both stereo Opus audio tracks, eng/deu language tags and both copied SRT cues including the late one; total output 120.008 s vs 120.000 s video-only. Full map +2.63% wall, +3.56% CPU, +21.7 MiB child peak (310.8 MiB), +108688 bytes for deliberately silent audio. Anonymous RSS quarter maxima in the full mapping increased by ~13.7 MiB across this single short run; could be allocator/encoder state growth rather than a leak. Longer monitored repeats required; do not claim stable hours-long operation or lower the 576 MiB admission floor. Video quality equivalence is within the identical AV1 recipe only, not versus x265.

### Four-minute multi-stream neutral soak

Repeat the same synthetic canary ten times with explicit 24s concat durations, generate two silent AAC tracks and SRT captions including one at 232s; source SHA `06e5706fbff9faa597d25c35c8159737c7602a2e4c403116fe8094d0c8dbc273`. Full-map P8Q43T5 trial video recipe only. Encode 240 seconds in 188.515 s, CPU 246.256 s, peak child 316996 KiB (309.6 MiB), total 21168529 bytes. Preserve two stereo Opus tracks, language tags eng/deu/eng and both SRT captions; output 240.008 s. All 7200 decoded video timestamps independently align with source; output packet SHA `7fd81b2785d584750f60fbfd1d02369450090e35f52323d52a38aab71c98525f` and decoded frame SHA `cf25d4af2fcd383d441eacbcafde687d040adc300c929580fc49f0931f2f9875`. No second 240s video-only variant here, so hashes are evidence of exact cadence and a reproducible artifact only, not a paired quality comparison.

Anonymous RSS samples every ~2 seconds: quarter maxima [249316,258284,258232,260568] KiB, median [244696,250422,252356,254976]. The 240s full-map process high-water is ~1.25 MiB **lower** than the earlier 120s full-map run (318276 KiB). Excluding final 5s teardown and first quarter, fit simple least-squares anon RSS slope in the 120s/240s full-map runs: +95.4/+46.4 KiB per wall-second respectively; endpoint deltas +7.16/+6.34 MiB despite roughly doubled post-warm run time. This suggests bounded/slow allocation growth over these short repeated fixtures rather than evidence of a linear leak. It does not prove a plateau or hours-long stability. Keep the current 576 MiB admission floor; child RSS, synthetic repeated content and quiet audio cannot establish total production Railway memory. Longer varied-source workloads and actual cgroup events remain necessary.

### Eight-minute multi-stream neutral soak

Repeat the same neutral canary twenty times with explicit 24s concat durations, two silent AAC tracks and early/late (472s) SRT cues; source SHA `a1ba360c43cb5220c5804c0c6b71fdd4ec70f901012b84680aadf565da79382e`. Full-map P8Q43T5 LP1/H4/LA8 scale-only trial recipe with pinned two-CPU binary and allocator settings. Encode 480 seconds in 343.930 s, CPU 454.911 s, peak child 323952 KiB (316.4 MiB), total bytes 42325988. All 14400 independently decoded video timestamps match intended source cadence. Output video packet hash `aa4de4b1c1218bcba601ca993d29febbb7132d98853e6bd8bc265d115c883b80` and decoded frame hash `e0e3bb3273f6e158876514d3f8b9e3288398815dac999e3431cec202e699fd08`. Full output has AV1 + two stereo Opus tracks and SubRip, eng/deu/eng language tags, both early and late cues preserved, duration 480.008 s. No paired 480s x265 or video-only comparison; this is a bounded stream/cadence and process-memory test.

Anonymous RSS quarter maxima [276132,266712,269988,272740] KiB; quarter medians [255380,258436,261420,262056]. The early transient max is higher than subsequent quarters; total child peak is ~6.8 MiB above the four-minute run. Post-warm fit excluding first quarter and final 5s teardown: 127 samples, +20.974 KiB/wall-second, endpoints 259112→262248 KiB (+3.06 MiB). Corresponding slopes for the 120s/240s tests were +95.4/+46.4 KiB/wall-second. Growth is slowing across these separate bounded runs and high-water remains within ~7 MiB of the four-minute result. This is encouraging for allocator settling but not proof of leak freedom or hours-long production stability, and cannot establish total cgroup RSS or AV1-vs-x265 fidelity. Retain the existing 576 MiB trial admission reserve and source qualification; test more varied and longer neutral inputs before considering changes.

### Independent varied 120-second multi-stream fidelity and memory comparison

Generate six genuinely different neutral 20s H.264 1080p30 scenes (cropped/rotating motion, chart/text, dark/noisy texture, fades/static color, moving overlay), concat with exact cadence, two seeded non-musical pink/white noise diagnostic AAC tracks (stereo and 5.1), and early/late SRT cues. Source SHA `e9cba44c92be8d17d49e2ec5e88082b54bbc315ceec1dd0591d9207ee16935ca`. Same pinned binary/allocator/two CPUs, effective CRF26/G96/denoise x265 versus P9Q40T4 LP1/H4/LA8 TF off, identical 720p scale/denoise filter and GOP plus full audio/sub maps. Independently decode every one of 3600 source/output picture timestamps and verify each full output's two stereo Opus tracks, language tags eng/deu/eng, and both copied SRT texts. Both outputs decode **5,760,000 samples per audio track** (exact 120.0 seconds at 48k; first PTS 0, last 119.994), container duration 120.008 s. No private media.

| Recipe | Wall s | CPU s | Peak child KiB | Full output bytes | Mean VMAF / SSIM / PSNR-Y |
| --- | ---: | ---: | ---: | ---: | --- |
| x265 effective CRF26 | 136.663 | 260.354 | 404576 | 12103876 | 95.190889 / 0.99873449 / 46.974842 |
| AV1 P9Q40T4 TF off | 97.159 | 128.730 | 260064 | 10373009 | 94.570946 / 0.99877912 / 47.665175 |

AV1 −28.906% wall, −50.556% CPU, −35.719% child peak and −14.300% full output bytes. x265 anon RSS quarter maxima [361776,367136,368348,368440] KiB; AV1 [218440,221796,222428,222992]. AV1 per-frame mean deltas −0.619943 VMAF/+0.00004463 SSIM/+0.690333 PSNR, **849/3600 VMAF frames lost more than two points**, 73/61/66 negative one-second windows, worst −3.915773 VMAF/−0.00066743 SSIM/−2.010419 PSNR. Packet hashes x265 `8df9f1a2138bd3e0dc5f6407a00f89761ce48b173731ac462f627925b50d7369`, AV1 `5edbd411db961aa9587f542d4bf92c3fda1b53ea7b798454f7b1fec9a8861be7`. **Strict reject** despite throughput/size/memory wins and exact multi-stream duration preservation. This independent non-repetitive mixed-content source falsifies transfer of the near-equivalent repeated slide Q40 setting to heterogeneous content. Do not broaden admission or claim equivalent quality from mean SSIM/PSNR alone.

### Distinct video tuning objectives on prior motion control

The [upstream SVT parameter reference](https://github.com/AOMediaCodec/SVT-AV1/blob/main/Docs/Parameters.md) identifies tune 0 as VQ and tune 1 as PSNR; tune 3 is still-image-only and was excluded. Compare tune 0 and tune 1 with P9Q38 LP1/H4/LA8 and TF disabled, same measured effective CRF26/G96/denoise x265, previous 24s motion/texture neutral 1080p30 H.264 source regenerated SHA `6fdaf910007089e1019fa028d2aa6a7225da162ff44da2a21c5b0cfa70ea5e2e`. Previous x265 packet fingerprint, file bytes and mean metrics reproduced exactly; all 720 decoded source/output timestamps align.

| Recipe | Wall s | CPU s | Peak child KiB | Bytes | VMAF / SSIM / PSNR-Y delta | VMAF >2 weak | Negative one-second windows |
| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |
| x265 reference | 36.583 | 70.299 | 395112 | 3882889 | — | — | — |
| AV1 T1 PSNR, TF off | 18.241 | 23.598 | 243488 | 3679730 | −0.696559 / −0.00081395 / −0.417574 | 187 | 22 / 24 / 23 |
| AV1 T0 VQ, TF off | 18.152 | 23.908 | 245228 | 3702869 | −0.721255 / −0.00079533 / −0.379822 | 202 | 22 / 24 / 23 |

T1 −50.138% wall/−66.432% CPU/−38.375% peak/−5.232% bytes; T0 −50.381%/−65.991%/−37.935%/−4.636%. Distinct packet fingerprints T1 `89158fa0bdd208a25eac6a6e9a882e54769531ee6d8a2fa1a29127cf50fed9ba`, T0 `a304aca17665d411b85df96f2e82275629d15b28409a0bbfb1a59b66925672a3`. Both fail strict fidelity despite substantial encode-speed and memory gains in this local run. No same-size/same-quality case established; do not promote either to a preset.

### TF-off parallelism: exact-video LP1 versus LP2 on two neutral sources

Keep all codec/filter/GOP options fixed (P9 tune4/H4/LA8, TF off, 720p scale/denoise, G96, video-only, default input queue) and only vary logical-process level LP1 versus LP2. Pinned build, allocator, two CPUs, mirror sequence LP1/LP2/LP2/LP1 for each of two distinct earlier 24s neutral H.264 1080p30 fixtures. Regenerated motion source SHA `9e5fed3c5089aa0f62805ab7f4f00a82a481c8c5a375dc0515508679c645878f`, slide SHA `16233dc1fe734979439b9ad2b9f500b3999c6344a8ad315140fff664587a3385`. All four results within each source have exactly the same compressed video packet bytes and timestamps, stream metadata/extradata, output sizes, and all 720 independently source-aligned decoded timestamps/frame hashes.

| Source / LP | Wall s (two runs) | CPU s (two runs) | Peak child KiB (two runs) |
| --- | --- | --- | --- |
| Motion Q38 LP1 | 23.446 / 24.165 | 29.116 / 29.607 | 244912 / 245484 |
| Motion Q38 LP2 | 18.475 / 18.354 | 31.958 / 31.657 | 286212 / 286940 |
| Slides Q41 LP1 | 12.027 / 11.831 | 15.437 / 15.230 | 241612 / 242388 |
| Slides Q41 LP2 | 9.517 / 9.219 | 16.669 / 16.206 | 278676 / 278392 |

Motion LP2 median wall 18.4145 vs 23.8055 s (−22.65%), CPU +8.33%, max child +40.48 MiB (280.2 MiB total), identical 3754879 bytes, packet SHA `b2bdd236d5350b946d9e71934a9a3996b861f8ba0dd03cb3c559a24c8448b933`, decoded SHA `5124971c57a7ccf8533485c2243b9fdadd165cd09558760ea7d2b7b7eb0a1c1c`. Slide LP2 median wall 9.368 vs 11.929 s (−21.47%), CPU +7.20%, max child +35.44 MiB (272.1 MiB total), identical 313593 bytes, packet SHA `7a4cc60b9e260f9d135a61c186d0dbae856c3df4200fb10fcb6ce1aa4f7b3668`, decoded SHA `d51f890965882af3d5facb1f2aa66bb19f91c9a23f1720c596812f34b32fae5d`. This is a reproducible conditional wall-time gain with modestly more memory/CPU and no *within-AV1* quality or size change. The TF-off motion recipe already fails x265 fidelity and the slide recipe fails the full-duration strict gate. Do not confuse identical LP1/LP2 AV1 packets with equivalent x265 quality or new production admission; longer full-map case and robust actual cgroup headroom remain unverified.

### Longer heterogeneous full-stream LP1/LP2 exact A/V control

Regenerate the prior six-scene varied 120s neutral source (same synthetic video scenes, non-musical pink/white diagnostic audio, early/late SRT), source SHA `065b1cea4890f6e6d68ba5c5065f82667d556a006c70e04be301bce40df99c63`. Same P9Q40T4 TF-off/H4/LA8/G96/denoise recipe and both stereo Opus + copied subtitle maps; compare only LP1 and LP2 with pinned binary, allocator, two CPUs and default input queue. LP1 reproduces exact prior 120s compressed video packet hash and full output byte count despite regenerated source container.

| Recipe | Wall s | CPU s | Peak child KiB | Full size bytes | Anon RSS quarter maxima KiB |
| --- | ---: | ---: | ---: | ---: | --- |
| LP1 | 95.929 | 127.907 | 266168 | 10373009 | 224656 / 227732 / 228428 / 227708 |
| LP2 | 80.700 | 144.548 | 309180 | 10373009 | 267976 / 270808 / 270816 / 270436 |

LP2 −15.875% wall, +13.010% CPU, +42.004 MiB peak child (301.9 MiB total), identical full bytes, video stream metadata/extradata, all 3600 independently source-aligned PTS and decoded video frame hashes, video packets, each audio/subtitle packet hash, decoded sample counts and timing (both 5,760,000 samples at 48k, first PTS 0 last 119.994, duration120.008 s), two preserved SRT cues and language tags. Video packet SHA `5edbd411db961aa9587f542d4bf92c3fda1b53ea7b798454f7b1fec9a8861be7`, frame SHA `2f159a5b3600f72063b64b91b3734c4413fc0ad923a30d35b5a8eb660bb7669f`; audio 0 packet SHA `30290ea3725cb5f342ff5eb0cfec79ef05803ed91b9459eab3f3c15ede487472`, audio 1 `b2e287ac644000c666b7c92051d788d91699f97ffc19bf6e65fa400e2962e140`, subtitle `50d937150642bee43952b675892a551d310e405647e9469e54f27a1ae3eb1900`. The prior strict x265 quality rejection transfers to this identical AV1 video; this is conditional *execution* acceleration, not a higher-quality production recipe. The higher LP2 CPU/memory demand still requires measured cgroup admission; retained existing floors and no runtime change.

### Exact current trial video recipe (P8Q43T5 scale-only) parallelism control

Regenerate the independent six-scene 120s neutral H.264 1080p30 input with two seeded non-musical diagnostic audio tracks and early/late subtitles, source SHA `557064dd63867bcb240d802aacd74230d843b76140e8a059467989186f846ae8`. Use the actual built-in trial video recipe P8Q43T5, LP1/H4/LA8, scale-only, no explicit GOP, decoder/filter/output threads two, full audio/subtitle maps; compare only LP1 to LP2. Same pinned binary/allocator/two CPUs.

| Recipe | Wall s | CPU s | Peak child KiB | Full bytes | Anon RSS quarter maxima KiB |
| --- | ---: | ---: | ---: | ---: | --- |
| Trial LP1 | 93.942 | 120.353 | 316812 | 8198413 | 251240 / 255140 / 255472 / 269320 |
| Trial LP2 | 78.950 | 129.665 | 359208 | 8198413 | 289624 / 309444 / 297264 / 321096 |

LP2 −15.959% wall, +7.737% CPU, +41.402 MiB peak (350.8 MiB child maximum); exact full output bytes, video packet hash `651db95b0d9510fe2486a99942feb362f6decda1f97ac4ff19451c7f61cd7d77`, stream metadata/extradata and all 3600 independently source-aligned decoded video timestamps/frame hash `da436b2f7ed5447d1547596552a2784aa9ec4b1d76d32b115f034c47c086c6bf`, two audio packet hashes and subtitle packet hash identical to prior varied-source LP test, language tags and both subtitle texts preserved, both audio tracks exactly 5,760,000 decoded samples at 48k, output duration 120.008 s. This is a direct local conditional execution improvement for the trial recipe itself, **not** a new comparison against x265 or evidence that tune5 quality is equivalent across varied sources. Larger actual child RSS and CPU requirement must be supported by separate raw-cgroup admission and longer varied neutral tests before any future guarded LP2 trial. No production setting, admission floor, or preset changed.

### Four-minute actual trial LP2 replication and Railway feasibility

Same independent synthetic canary family as the earlier 240s full-map soak, repeated ten times with two silent AAC tracks and SRT early/late 232s. Source SHA `9a6b04c57aec1915113a88ed09155ef9798a7474e80150eed851f9916c113b28`. Exact trial P8Q43T5 LP/H4/LA8 scale-only, no explicit GOP, full maps. LP2 first and LP1 second, same-run comparison, pinned two CPUs and allocator.

| Recipe | Wall s | CPU s | Peak child KiB | Full output bytes | Anon RSS quarter maxima KiB |
| --- | ---: | ---: | ---: | ---: | --- |
| LP1 | 183.668 | 239.450 | 321336 | 21168529 | 257824 / 266952 / 275404 / 266480 |
| LP2 | 157.210 | 254.527 | 361836 | 21168529 | 294412 / 302692 / 305728 / 306136 |

LP2 −14.405% wall, +6.297% CPU, +39.551 MiB child peak (353.4 MiB total). Both retain exact prior 240s video packet hash `7fd81b2785d584750f60fbfd1d02369450090e35f52323d52a38aab71c98525f` and decoded frame hash `cf25d4af2fcd383d441eacbcafde687d040adc300c929580fc49f0931f2f9875` with all 7200 independently source-aligned picture timestamps. Full output byte count and both audio packet hashes `00c34cda7ca2014762b34db6c99fee0801d95d67b597617973120885034237cd`, subtitle packet hash `1baa0c4ea8df8c4af06f35381f6666335a710383ee33655acf718cd1e3f547a8`, language tags and SRT texts identical; duration 240.008 s. Quiet audio makes the two Opus payloads identical; non-silent varied-source 120s comparison above already verified distinct audio packet tracks. This is independent replication of the conditional ~14–16% trial-recipe AV1 wall-time benefit with ~40 MiB additional child memory. It is not a claim about x265 quality, whole cgroup memory, or actual Railway eligibility.

**Production feasibility check (read-only, not a cgroup admission sample).** On the current unchanged Railway deployment, 272 one-minute service-memory metric samples from 03:24Z through the 07:55Z observation range: min 78,873,581.5 B (boot), p10 704,285,179.5 B, median 839,091,096 B, max 918,006,691 B. Against the observed configuration limit of decimal 1,000,000,000 B, only two metric samples nominally leave ≥576 MiB free (03:24/03:25 boot, 78,873,581.5/269,953,438.5 B). Only those same two nominally leave ≥640 MiB, and one boot sample leaves ≥704 MiB. The lowest later sample was 418,201,756 B at 06:47Z (nominal 554.85 MiB free). These are coarse service-level samples, not raw instantaneous cgroup availability; do not use them to admit a job, change floors, infer that no admission is ever possible, or assert an actual memory rejection. They do show why blindly adding LP2 on this 1 GB tier would be a poor rollout strategy. Current actual AV1 launch count remains zero (source qualification fallback); production diagnostics should identify the source mismatch first, and any future LP2 option must use fresh raw headroom under existing prefetch hold without reducing established safety margins. No deployment or settings change.

### Current trial LP2 TF-off attempt: reject the memory shortcut

On the previously generated independent neutral 24s canary SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, compare nominal web x265 CRF28 scale-only (not effective production CRF26/denoise) to exact P8Q43T5 LP2 scale-only, default TF versus TF off, same decoder/filter/output concurrency and source/audio maps. Pinned allocator and binary/two CPUs. All 720 decoded source-aligned video timestamps, one stereo Opus output; original x265 and canonical AV1 video packet signatures, sizes and means reproduce exactly. TF-off changes the bitstream.

| Recipe | Wall s | CPU s | Peak child KiB | Full bytes | Mean VMAF / SSIM / PSNR-Y |
| --- | ---: | ---: | ---: | ---: | --- |
| Nominal x265 CRF28 reference | 25.204 | 47.485 | 396128 | 2278060 | 93.083034 / 0.997435 / 42.554883 |
| P8Q43T5 LP2 default TF | 15.981 | 25.592 | 333204 | 2106323 | 95.905946 / 0.996993 / 42.910350 |
| P8Q43T5 LP2 TF off | 15.816 | 25.478 | 296160 | 2155959 | 95.720627 / 0.996875 / 42.844432 |

Compared with canonical LP2 default TF, TF off saves 37044 KiB (36.18 MiB, −11.12% child peak) with negligible wall difference and **+2.36% bytes**; mean deltas −0.185319 VMAF / −0.00011803 SSIM / −0.065918 PSNR, 19/23/24 negative one-second windows and zero >2 VMAF frame losses. Against nominal x265, both still have all 24 SSIM windows negative and one >2 VMAF loss; TF off has three negative PSNR windows versus default's one. Both emit tune5 unsharp warnings. **Strict reject**: memory savings do not justify a change that worsens the canonical trial's quality and increases its size. Do not lower the reserve or promote this option. This is a local video/audio comparison on neutral synthetic data, not actual user media or Railway deployment.

### Exact current trial LP2 lookahead control

On neutral canary SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, keep P8Q43T5 LP2/H4/scale-only default TF, no explicit GOP, two CPUs and decoder/filter/output threads two, default input queue, video-only. Only request LA8 versus LA4 in mirrored order. The pinned encoder accepts both but effective lookahead is not separately printed by this measurement; do not assume actual internal buffer size changed. All four runs reproduce the exact canonical video packet hash `895f7bc349fa875c74a6e11a4faafd0d6c07ca44a564548ece70a106a7498cb9`, stream metadata/extradata, 2095306 video-only container bytes and all720 independently aligned decoded video PTS/frame hash `54cf3358da3e43d2c42c08dda02bbe8f05cd40c69413210ab7115f99064baead`.

| Requested LA | Wall seconds | CPU seconds | Peak child KiB |
| --- | --- | --- | --- |
| 8 | 16.441 / 15.832 | 26.028 / 25.064 | 335064 / 331620 |
| 4 | 16.736 / 16.037 | 26.572 / 25.573 | 331752 / 335568 |

LA4 median wall slightly higher (~1.55%), CPU slightly higher, max peak slightly higher; overlapping memory and timing variation, no robust savings. Identical video does not imply the encoder honored a distinct internal lookahead size. Reject as a way to lower trial LP2 memory requirements; no production change.

### Alternative software AV1 encoders: bounded initial screen

The pinned FFmpeg exposes libaom-av1, librav1e, and libsvtav1. The CPU-only options are documented in [FFmpeg's codec documentation](https://ffmpeg.org/ffmpeg-codecs.html) and verified in the local binary's encoder help. Test one initial setting for each alternative on the previous neutral 24s 1080p30 H.264 motion control, regenerated source SHA `278df6ff20ffba58da4b518dfdd8d9f0338271e379f00ad3fe3b0b6c6121efd5`, same 720p denoise, 10-bit, G96 and two CPUs. Quantizer numbers across encoder implementations are not equivalent; this is an initial speed/quality screen, not a matched-bitrate comparison.

| Recipe | Wall s | CPU s | Peak child KiB | Bytes | Quality |
| --- | ---: | ---: | ---: | ---: | --- |
| Effective x265 CRF26 | 45.353 | 85.123 | 395184 | 3882889 | Prior x265 video packet hash and mean VMAF/SSIM/PSNR reproduced exactly |
| libaom CRF38, b:v0, good, cpu-used8, row-mt1, lag8 | 120.263 | 199.956 | 284216 | 1319467 | −1.480592 VMAF / −0.00080851 SSIM / −0.662525 PSNR; 194 weak frames, 20/24/24 negative windows |
| rav1e QP150 speed10 | >150 s local encode bound | — | — | — | Timeout; no validated output |

Libaom −28.08% child peak, −66.018% size but **+165.171% wall** and +134.902% CPU; all 720 decoded PTS verified, packet SHA `8c8ab311a07566f845ae34a91bf9a1b8bee4af410a129f5d2b381f598fc4b93d`. Rav1e hit the explicit 150-second bounded encode deadline; no reliable size, memory or fidelity result. Neither tested alternative meets the user's speed/quality target, and lower libaom size does not compensate for poor fidelity. Do not conclude that every possible configuration or version of either library is worse, or change dependencies/production codec on the basis of this initial screen. SVT remains the practical research focus on Railway's CPU-only tier.

### Actual trial fidelity on heterogeneous full-stream source versus nominal web x265

Rebuild the same independent neutral six-scene 120s 1080p30 H.264 input with non-musical pink/white diagnostic audio and early/late copied subtitles, source SHA `94ab607fe0e867e062fc4cf10562e6d8144233250bc3ff80047c7559ea20be61`. Compare the **nominal web x265 CRF28, fast, LA15, scale-only, no explicit GOP** with the exact built-in P8Q43T5 LP1/H4/LA8 trial video recipe, scale-only, default TF, no explicit GOP; common maps/audio/filters, pinned binary, allocator, two CPUs. Both outputs preserve all 3600 independently decoded source-aligned picture timestamps, two stereo Opus audio tracks each exactly 5,760,000 decoded samples and the original language tags, copied early/late SRT text; duration 120.008 s. This is not the effective live CRF26/denoise recipe; that separate comparison is recorded above.

| Recipe | Wall s | CPU s | Peak child KiB | Full bytes | Mean VMAF / SSIM / PSNR-Y |
| --- | ---: | ---: | ---: | ---: | --- |
| Nominal x265 CRF28 | 125.847 | 238.451 | 409108 | 8764492 | 93.930411 / 0.99790889 / 45.163384 |
| Canonical AV1 trial | 98.623 | 126.607 | 315788 | 8198413 | 96.025771 / 0.99768784 / 44.941604 |

AV1 −21.633% wall, −46.904% CPU, −22.811% child peak and −6.459% full bytes. Mean deltas +2.095360 VMAF/−0.00022105 SSIM/−0.221780 PSNR-Y; **59 VMAF frames lost >2 points**, 16/80/48 negative one-second windows, worst −0.955804/−0.00161827/−5.313780. Anon quarter peaks x265 [364300,370152,372508,373320], AV1 [259752,256556,256548,261580] KiB. AV1 video packet SHA `651db95b0d9510fe2486a99942feb362f6decda1f97ac4ff19451c7f61cd7d77`, full bytes exactly reproduce previous P8 LP1/LP2 comparison; therefore prior LP2 identical output shares these same quality tradeoffs. x265 packet SHA `7815a168ee3c8dec56b445fbb0ec5beb8419788f08e6f74d81e9661e6c44e673`. **Strict reject for broader equivalence:** higher average VMAF cannot substitute for the explicitly predeclared frame and local-window criteria, or for the user's no-quality-loss requirement. This is a useful negative control on diverse content, not a reason to change active production settings or claim true fidelity of every AV1 output.

### Sample-gate validation on the actual trial's known diverse-content quality rejection

The research-only `SampleEvidence` / `summarize` gate predeclares five four-second offsets [10,35,60,85,110] on the independent varied 120s neutral mixed-content source. Regenerated source SHA `13765ca68d74f68fc72426af7c263ab7111a275d9f0423f30c93cbf035b4a044`, source decoded 3600 timestamps. For each planned sample, seek the original source exactly, use the nominal x265 CRF28 scale-only and canonical P8Q43T5 LP1 trial video-only recipes, verify 120 independently decoded source-aligned frame timestamps and all per-frame VMAF/SSIM/PSNR values. Stop at the first strict quality violation rather than spend the rest of the sample budget.

The **first four-second sample at offset 10s** correctly rejects the known full-length strict quality failure: 7 VMAF frames lost >2 and worst one-second delta +2.386313 VMAF / −0.00051567 SSIM / +0.327849 PSNR. Sample x265 6.414 s, 560395 B, child peak 385204 KiB; AV1 4.620 s, 500082 B, child peak 275768 KiB. Total wall including both encodes, independent PTS and quality measurement 22.175 s (excluding synthetic source generation). Gate `rejected/local_quality_threshold`, remaining four planned samples not evaluated. Faster/smaller sampled output cannot override local quality failure.

This demonstrates a useful early-rejection case on the known full-run negative control, not sensitivity/specificity or new production admission. Sample GOP/seek context differs from a continuous encode; an early rejection is intentionally conservative, a sampled pass cannot establish full-video quality. Even 22s screening overhead is nontrivial on short files, and a rejection adds that cost to the reference path; evaluating long-file amortization and independent positive/negative controls is still required. Do not add a production pre-encode gate or adjust the trial until robust measured benefit, safety and owner authorization.

### Motion-ranked sample ordering: independent reordered-content negative control

Reorder the six neutral scenes into static/chart content first, then motion/texture, regenerate 120s H.264 1080p30 source SHA `58decf4000dc3bff47d96269552f1728bd3a221e51f2749545ce250372640107`, all 3600 source PTS. Same predeclared 4s offsets [10,35,60,85,110]. Before encoding candidate samples, compute a source-only inexpensive proxy from 96×54 grayscale at 6fps: mean absolute change between adjacent frames. Rank descending risk [110,60,85,35,10] (scores 5.4331/4.5333/3.8390/3.5040/0.1098), 7.125s source-only ranking wall cost. For an unbiased counterfactual ordering comparison, independently execute **all five** sample pairs in chronological order; exact nominal x265 and AV1 trial video recipes, 120 decoded source-aligned timestamps per sample, full quality metrics and unchanged strict gate.

| Offset s | Motion score | Pair wall including metrics s | Weak >2 | Worst second VMAF / SSIM / PSNR-Y | Gate |
| ---: | ---: | ---: | ---: | --- | --- |
| 10 | 0.1098 | 14.807 | 0 | +2.009774 / +0.00031247 / −0.541903 | reject |
| 35 | 3.5040 | 15.131 | 0 | +0.555941 / −0.00148917 / −4.522471 | reject |
| 60 | 4.5333 | 22.083 | 7 | +1.985967 / −0.00024707 / +0.349747 | reject |
| 85 | 3.8390 | 27.189 | 0 | +2.858657 / −0.00062077 / +0.343092 | reject |
| 110 | 5.4331 | 19.911 | 4 | +1.364342 / −0.00083730 / −0.236160 | reject |

Chronological early-stop would reject after its first 14.807s pair. Motion-ranked early-stop would reject after its first 19.911s pair, **+7.125s ranking overhead = 27.036s**, roughly 1.83× chronological cost. Lower-motion chart content can still be a strict negative control due PSNR/SSIM despite positive VMAF; motion alone is not a reliable prioritizer. This sequence was independently regenerated/reordered; full continuous encode quality was not measured on this reordered sequence. Do not interpret all five failures as measured full-length ground truth. Preserve chronological simple planning rather than adding a speculative motion-classification cost; no production gate, setting, or admission floor change.

### Faster research-only early rejection using native luma PSNR

On the reordered neutral 120s source (regenerated container SHA `e40ab2732ff914cd48929a87831818375e9aa68d20c9b396a1c85d1c543c3791`), compare FFmpeg's native 10-bit luma PSNR stats to libvmaf's `psnr_y` on the same independently aligned 120-frame, four-second samples. Offsets 10s (static early scene, known strict PSNR rejection) and 60s (motion, known SSIM/VMAF rejection with PSNR positive) preselected. Same nominal x265 CRF28 and canonical AV1 video-only scale-only recipes; native metrics are measured separately before the unchanged full metrics on the **same encoded outputs**.

| Offset | Native PSNR pair wall | All-metric VMAF pair wall | Maximum absolute per-frame PSNR delta discrepancy | Worst native 1s PSNR delta | Worst libvmaf 1s PSNR delta |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 1.643 s | 8.661 s | 0.009371 dB | −0.541667 | −0.541903 |
| 60 | 2.777 s | 10.077 s | 0.009189 dB | +0.349667 | +0.349747 |

Native's individual per-frame values round to ~0.005 dB; both compared windows align. A research-only one-way early rejection margin below −0.1 dB would catch offset 10 in this observation, avoiding ~7.02s of metric wall cost (81% of full metric pair), before full sample rejection. At offset 60 it cannot reject; the full gate nonetheless rejects for seven weak VMAF frames and negative SSIM. Computing native PSNR first there adds ~2.78s overhead. Thus this can **only reject**, never admit; when native evidence is missing, nonfinite, unaligned, near-zero, or positive, retain the full existing metric gate. The 0.1dB margin is a research proposal, not an authorized threshold change or globally proven error bound. Validate independently before considering production, include overhead on passes/other failures, and keep the full strict criteria. No runtime change.

### Independent native PSNR screen check: no blanket two-stage saving

On the distinct prior neutral 24s canary SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, independently align 120 decoded frames for four-second sample offsets 4 and 16, nominal x265 CRF28 versus canonical AV1 P8Q43T5 recipe. Same video-only filters and separate native/full metrics on identical encoded inputs.

| Offset | Native PSNR pair wall | Full metric pair wall | Maximum per-frame PSNR delta discrepancy | Worst native 1s delta | Worst libvmaf 1s delta | Strict full gate |
| ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 4 | 3.676 s | 10.620 s | 0.009187 dB | +0.312333 | +0.312203 | reject (SSIM −0.00053873) |
| 16 | 3.182 s | 9.983 s | 0.009205 dB | +0.348333 | +0.348296 | reject (SSIM −0.00058397) |

The native PSNR delta agrees to within 0.01 dB per frame here as well, but the proposed −0.1 dB early filter cannot reject either sample, adding 3.2–3.7s wall before full required metrics. Across the four evaluated samples in these two fixture families, the native Y-PSNR margin catches one out of four full sample-gate negative cases; it is not a satisfactory unconditional optimization. Do not treat matching PSNR as matching fidelity. Further research can compare native SSIM and libvmaf float_ssim with a deliberately conservative separate rejection margin; the metrics are not assumed interchangeable. Keep the full current quality evaluation, no production change.

### Native luma SSIM is not interchangeable with libvmaf float_ssim

Repeat the independent neutral 24s canary offsets 4s and 16s with native FFmpeg SSIM's luma Y stats instead of native PSNR, compare to libvmaf float_ssim on the identical independently aligned 120 decoded frames per pair. Native pair cost 3.811s/3.426s versus full metrics 10.566s/9.890s. The differences are **not rounding error**: maximum per-frame reference/candidate absolute discrepancies 0.013171/0.012044 at4s and 0.012409/0.010598 at16s, maximum per-frame candidate-minus-reference delta errors 0.003517/0.004523. Native worst one-second deltas +0.0010131 and +0.00105843, while libvmaf float_ssim worst −0.00053873 and −0.00058397. Native SSIM reports positive deltas in all four windows of both samples, libvmaf float_ssim negative in all eight. Both full strict gates reject; a native SSIM rejection threshold of −0.0001 would reject neither. Native and float SSIM differ algorithmically; never substitute this faster native metric for the defined fidelity criterion or infer full-gate pass from positive native SSIM. No runtime change.

### Exact full-quality metric worker bound (independent mirrored canary probes)

Keep the full defined libvmaf VMAF/float_ssim/PSNR-Y per-frame computation and identical encoded sample outputs; change only libvmaf `n_threads=2` to `1` with both input decoder and filter-complex threads already one (the prior validated memory reduction). Two four-second neutral canary samples at offsets 4/16, each nominal web x265 and canonical trial output independently aligned to all 120 source timestamps. Mirror repeat order 2/1/1/2 for offset4, 1/2/2/1 at16. Every one of 16 metric evaluations reproduced exact float VMAF, float_ssim and PSNR-Y on every frame and identical strict gate results. No native surrogate, no subsampling.

| Sample / output | n_threads=2 wall s / max peak KiB | n_threads=1 wall s / max peak KiB |
| --- | --- | --- |
| 4s x265 | 5.616 / 5.812 ; 246296 | 7.623 / 7.243 ; 186900 |
| 4s AV1 | 5.822 / 5.818 ; 252148 | 7.215 / 7.423 ; 191948 |
| 16s x265 | 5.407 / 5.207 ; 248892 | 6.811 / 7.210 ; 184096 |
| 16s AV1 | 5.208 / 5.224 ; 251884 | 7.010 / 6.815 ; 191948 |

Sum of four within-case median wall times 22.057s versus 28.675s (+30.0% for one worker); max child peak 252148→191948 KiB (−58.79 MiB). This is a resource tradeoff with **zero quality metric change**, not a blanket speed upgrade. A future memory-constrained research sample gate could select the exact one-worker path if measured headroom requires it while keeping the strict full gate, but a production admission policy needs independent diverse-source replication and actual raw cgroup measurements. No runtime or threshold change.

### Exact full-metric worker bound: independent static/motion replication

Repeat the same mirrored two-versus-one libvmaf worker experiment on the independently reordered varied 120s neutral source SHA `918b60f08f5775370be58b4e38eea66dc99dd8873ecaaa58859a20383e9ea94d`. Static/chart first offset10 and motion offset60, each 4s, all 120 independently decoded source-aligned frames for both x265 and AV1. Same actual trial and nominal reference recipes, same immutable encoded outputs throughout each metric comparison, one decoder/filter-complex thread. Every per-frame VMAF/float_ssim/PSNR-Y value and gate exactly reproduced across all 16 metric evaluations (two repeats per thread/codec/sample). Prior strict PSNR and SSIM/motion rejections reproduced.

| Sample / output | n_threads=2 wall s / max peak KiB | n_threads=1 wall s / max peak KiB |
| --- | --- | --- |
| 10s static x265 | 4.207/4.206 ; 247756 | 6.213/6.008 ; 186332 |
| 10s static AV1 | 4.013/4.208 ; 250540 | 6.425/6.017 ; 190704 |
| 60s motion x265 | 4.816/5.016 ; 247852 | 6.214/6.447 ; 187304 |
| 60s motion AV1 | 4.833/4.621 ; 251644 | 6.630/6.214 ; 189684 |

Sum of four within-case wall medians 17.960→25.084 s (+39.67%), maximum child 251644→190704 KiB (−59.51 MiB). This replicates the ~59 MiB child memory saving without changing any strict metric or frame across two source families. One worker takes longer; retain two when safely affordable and consider a one-worker *memory-constrained* evaluation mode only if independently measured raw headroom and net benefit justify it. There is no current production VMAF sample gate. No change to encoding, user quality thresholds, or Railway.

### Reproducible bounded metric-worker research tool

Added `docs/research/research_av1_metric_threads.py` and independent stdlib unit tests. The CLI requires explicit local neutral **four-second MKV** source and encoded fixture hashes, both FFmpeg/ffprobe hashes, 24/30fps, exact measured 1080p→720p 10-bit geometry, a known scale-only/denoise filter, a two-CPU affinity, and bounded scratch. It independently verifies full decoded cadence and actual output mux timebase before all four sequential mirrored metric evaluations, requires every contiguous frame and finite numeric VMAF/float_ssim/PSNR-Y, and reports exact equivalence plus time/CPU/peak memory. No bot imports, network, production admission or deployment.

```sh
cd docs/research
python3 research_av1_metric_threads.py \
  --source /path/to/neutral-4s.mkv --source-sha256 SOURCE_SHA256 \
  --encoded /path/to/encoded-4s.mkv --encoded-sha256 ENCODED_SHA256 \
  --ffmpeg /path/to/ffmpeg --ffmpeg-sha256 FFMPEG_SHA256 \
  --ffprobe /path/to/ffprobe --ffprobe-sha256 FFPROBE_SHA256 \
  --fps 30 --filter scale --temp-root /dev/shm
python3 -m unittest -q test_research_av1_metric_threads
```

All six new unit cases and all **49** combined offline research tests passed locally. Fresh independently generated 4s 1080p30 H.264 testsrc2→canonical trial AV1 CLI integration completed: all120 source-aligned frames, exact all metrics; two-worker median 4.536s (max250144 KiB) vs one-worker 6.2405s (max188212 KiB), −60.48 MiB child peak, slower wall. Tool reports `runtime_admission=false` regardless of equivalence. The native metric shortcuts remain rejected; this tool preserves the full defined fidelity metrics and makes the measured resource tradeoff reproducible for explicit neutral inputs only.

### Actual trial LP2 input decoder thread control

Neutral 24s canary and independent motion texture, exact P8Q43T5 LP2/H4/LA8 scale-only, default TF/no explicit GOP, two filter and output threads/default input queue. Change only input decoder threads 2 versus 1 in mirrored repeats. Video-only, pinned build/allocator/two CPUs. All four outputs per source identical in every compressed video packet, codec metadata/extradata, bytes and 720 independently source-aligned decoded frame hashes; prior canonical packet hashes reproduced exactly.

| Source / decoder threads | Wall s | CPU s | Peak child KiB |
| --- | --- | --- | --- |
| Canary DEC2 | 16.546 / 16.833 | 26.254 / 26.916 | 334160 / 329832 |
| Canary DEC1 | 17.451 / 16.071 | 28.538 / 26.699 | 320220 / 320428 |
| Motion DEC2 | 19.254 / 19.447 | 30.207 / 30.559 | 333156 / 332412 |
| Motion DEC1 | 19.656 / 18.440 | 31.621 / 29.444 | 322656 / 322888 |

Canary source SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, exact 2095306 bytes; motion regenerated SHA `00212eb879c11b77f6fa5ab222b6b725358eba33dd59e6d5e7f178cbf702b751`, exact 2692187 bytes. DEC1 max child savings 13.41 and 10.03 MiB with overlapping wall timing (median +0.43% and −1.56%). This is a small reproducible memory saving for this particular trial LP2 configuration, not a proven throughput gain or a reason to alter production headroom. Earlier P9 decoder tests did not show reliable benefit; do not generalize across profiles. Longer full-map replication required.

### Longer heterogeneous full-map trial LP2 decoder-thread replication

Regenerate the prior six-scene real-complexity synthetic 120s source with two non-musical diagnostic AAC tracks and SRT; source SHA `ec4b1eb675eff755695562d5514bec84aad35d8684b34d98c8ff93f39f850c91`. P8Q43T5 LP2/H4/LA8 scale-only/default TF, no explicit GOP, same decoder/filter/output recipe except input decoder threads 1 versus 2, all full maps. Same pinned two CPUs and allocator.

| Decoder | Wall s | CPU s | Peak child KiB | Full bytes | Anon RSS quarter maximum KiB |
| --- | ---: | ---: | ---: | ---: | --- |
| DEC1 | 79.119 | 130.333 | 342808 | 8198413 | 273328 / 280336 / 286692 / 290916 |
| DEC2 | 81.051 | 132.592 | 351980 | 8198413 | 280620 / 285108 / 292560 / 312812 |

DEC1 reduced child peak by 9172 KiB (8.96 MiB), wall 2.38% lower and CPU 1.70% lower on this single adjacent pair. Exact all 3600 source-aligned decoded video PTS/frame hashes, video packet and stream metadata/extradata, both audio packet hashes/decoded sample counts and timing, copied subtitle hash/text/languages and full bytes; exact prior P8 varied output packet `651db95b0d9510fe2486a99942feb362f6decda1f97ac4ff19451c7f61cd7d77` and decoded hash `da436b2f7ed5447d1547596552a2784aa9ec4b1d76d32b115f034c47c086c6bf`, duration120.008. This confirms the modest ~9–13 MiB decoder memory saving on this specific LP2 recipe across short and longer fixtures, not a stable broad wall-speed gain. Still not enough evidence of actual Railway raw headroom, and prior canonical P8 diverse-source strict x265 fidelity rejection remains. Keep production decoder concurrency and safety floors unchanged.

### Canonical LP1 trial decoder-thread control

The current intended P8Q43T5 trial uses LP1, not proposed LP2. Repeat the same independent canary and motion 24s controls with LP1/H4/LA8/default TF/scale-only, no explicit GOP, filter/output threads two and default input queue. Video-only, mirrored decoder1/2 changes. Every output within each source has identical prior compressed video packet hash, metadata/extradata, full bytes, and 720 independently source-aligned decoded frame hashes.

| Source / decoder threads | Wall s | CPU s | Peak child KiB |
| --- | --- | --- | --- |
| Canary DEC2 | 18.942 / 17.957 | 24.369 / 23.163 | 295068 / 294712 |
| Canary DEC1 | 18.443 / 17.364 | 23.775 / 22.815 | 284368 / 285328 |
| Motion DEC2 | 21.768 / 21.758 | 26.689 / 26.427 | 295404 / 296376 |
| Motion DEC1 | 22.549 / 21.754 | 27.048 / 26.401 | 285496 / 285624 |

Canary prior source SHA `35f1a6e9146e10ff6b988f32002134dcad6f4c67c0674f8e7ab932834462e45d`, exact 2095306 bytes; motion regenerated SHA `cbeb369cb0a37c1da3baf6b34d2c5df9ee606957a3d078dfcafff0e47fa88050`, exact 2692187 bytes. DEC1 max child saving ~9.51 and 10.50 MiB, wall timing overlaps (canary median ~2.96% lower, motion ~1.76% higher). Modest canonical-recipe memory candidate with no within-AV1 bitstream/quality change; require longer full-map replication before even considering a guarded change. Existing trial admission recognizes decoder2 and its measured conservative floor; do not rewrite it, lower floors or promote LP1 decoder1 on this short evidence. No production change.

### Canonical LP1 decoder thread memory tradeoff on full varied two-minute source

Same six-scene synthetic 120s source regeneration, two non-musical diagnostic tracks and SRT, SHA `ed427131b6e2363ee93735b0fa4b4c5329b95bffef77dac4efe30e2d10fb9e52`. P8Q43T5 canonical LP1/H4/LA8 default TF/scale-only, no GOP override, filter/output threads two, identical full maps; change input decoder2→1 only. Same pinned allocator/two CPUs.

| Decoder | Wall s | CPU s | Peak child KiB | Full output bytes | Anon RSS quarter maxima KiB |
| --- | ---: | ---: | ---: | ---: | --- |
| DEC1 | 93.964 | 119.631 | 300904 | 8198413 | 236604 / 242836 / 243220 / 262856 |
| DEC2 | 93.936 | 120.376 | 315660 | 8198413 | 251044 / 255184 / 278636 / 256948 |

DEC1 −14756 KiB (14.41 MiB) child peak, wall essentially identical (+0.03%), CPU −0.62% in this adjacent full-stream pair. Exact all3600 source-aligned decoded picture PTS/frame hashes, video packet metadata/extradata and packet payload, each audio packet hash and decoded sample timing 5,760,000 samples per track, copied subtitle packet hash/text/languages and total bytes. Canonical prior varied video packet `651db95b0d9510fe2486a99942feb362f6decda1f97ac4ff19451c7f61cd7d77`, frame `da436b2f7ed5447d1547596552a2784aa9ec4b1d76d32b115f034c47c086c6bf`, duration120.008. This confirms ~9.5–14.4 MiB exact within-canonical-recipe memory benefit across the short and longer neutral clips, but not a robust wall-speed improvement, source admission breadth, or actual Railway raw headroom. Existing source-scoped recipe deliberately requires decoder2, and wider canonical trial fidelity remains rejected. Retain existing runtime policy and 576 MiB floor pending explicit authorization and real qualification.

### VFR cadence blind spot in nominal 30 fps metadata (neutral 12 s witness)

All sources H.264 1920×1080 yuv420p progressive MKV, decoded 360 strictly increasing timestamps, both reported rates `30/1`, time base `1/1000`. Synthetic testsrc2 generated at 30 fps, filter time base 1/120, PTS expressions below, libx264 veryfast CRF18, passthrough/source enc_time_base 1/120. Compare exact nominal web x265 CRF28 scale-only, canonical AV1 P8Q43T5 LP1/H4/LA8 scale-only, and **research-only** AV1 with explicit `-fps_mode passthrough -enc_time_base 1:1000`. Two CPUs, same pinned build/allocator, video-only; no production or headroom policy changes.

| Input PTS expression (1/120) | Source intervals ms | x265 mismatches / max paired Δ ms | AV1 mismatches / max paired Δ ms | AV1 explicit passthrough |
| --- | --- | --- | --- | --- |
| `N*4+2*mod(N,2)` | 16,17,50 | 359/34 | 359/34 | 0/0 |
| `N*4+mod(N,3)` | 17,41,42 | 240/16 | 240/16 | 0/0 |
| `N*4` (CFR control) | 33,34 | 0/0 | 0/0 | 0/0 |

No frame-count delta. Compared normalized independently decoded best-effort timestamps, not nominal rate or output duration. Alternating default x265/AV1 duration12.033 vs original/passthrough12.016; burst default duration12.000 vs original/passthrough12.016; CFR all12.000. Canonical AV1/default→passthrough child/wall/bytes: alternating 293256→293072 KiB,9.120→8.420s,1090931B each; burst 293192→292900 KiB,8.717→8.617s,1101656B each; CFR 293276→293384 KiB,8.923→8.820s,1099308B each. Single adjacent runs, not speed evidence or proof equal encoded packet payload. x265 child389996/389808/390160 KiB, wall11.329/11.125/11.873s, bytes1428240/1413889/1426156, respectively. Source SHA256 alternating `91ac7e02c0c993bc6a27f48240ac3dd9489231405c6df74fbc54cc0b1cedb0ed`, burst `6b8702a65f0cb79f61bc52db000438f4507b6879e77e692817958c6d4135c4d0`, CFR `705a3e359075ea3e69640c8b0f6bcaa5ce9c7d428044b2145ca666f828f60d57`.

The metadata-only source check cannot distinguish these VFR inputs from genuine CFR even by comparing avg/r_frame_rate. This is a shared FFmpeg default-cadence issue, not an AV1-specific quality or OOM regression. Do not treat average-rate eligibility or matched frame counts as temporal fidelity; retain strict decoded timing witnesses in research. Explicit passthrough is **outside current measured foreground recipe admission**; needs independent long multistream validation, packet/picture/audio/subtitle checks and format/time-base/lifecycle review before considering a draft runtime change. Do not blindly rewrite the preset or lower the AV1 floor.

### Longer mixed-CFR/VFR full-stream cadence replication (60 s)

Independent synthetic H.264 1080p testsrc2, SHA256 `f663700679282cdbf6554f37f0bdf2cebd0f58ac9f8a9112ccc48cc4916e0d14`, intervals 16/17/33/34/41/42/50ms. 1,800 frames, nominal avg/r both 30/1, MKV 1/1000. Source PTS in 1/120: `N*4+if(between(N,450,899),2*mod(N,2),if(between(N,900,1349),mod(N,3),0))`. Four 15s sections (CFR/alternating/burst/CFR). Two deterministic independent non-musical noise tracks (stereo and 5.1 AAC source → 2 stereo Opus outputs), two copied SRT cues, all language tags preserved. Same canonical scale-only x265 CRF28 and AV1 P8Q43T5 LP1 recipes as preceding witness, and matched per-codec explicit passthrough variants. All first video/audio decoded timestamps 0.000s.

| Recipe | Wall s | CPU s | Child peak KiB | Full output B | PTS mismatches / max ms | Container duration |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| AV1 default | 43.392 | 54.909 | 308556 | 6352024 | 1349/34 | 60.033 |
| AV1 explicit passthrough | 44.276 | 55.857 | 314152 | 6352024 | 0/0 | 60.018 |
| x265 default | 51.932 | 99.923 | 399420 | 7901919 | 1349/34 | 60.033 |
| x265 explicit passthrough | 52.406 | 100.810 | 399096 | 7901919 | 0/0 | 60.018 |

All 1,800 encoded picture-packet payload hashes and all decoded picture MD5s (ordered, excluding timestamp fields) are **identical within each codec pair**. AV1 video-payload SHA `00995ae793aa7c1196beef6f863f3177d88ac9ea2e82e8449a395eb1f26c4040`, decoded `50e1ad185bce9a65a019d4221cd59caa142cdb39ace0851b2e3e4d30aaae7ea2`; x265 payload `3db4f684ea88ac70b85567dc617f898b1fbf901f84d4c89cf611e56c2448113d`, decoded `fb2c79c758cb2b39e31087823e37c710808b8d985291e14cc737834bac9e38a2`. Both SRT payloads and timed packet hashes exact across all four. Each audio track retained 3,001 packets; decoded start0.000/end frame59.994 in all four. However, explicit cadence changes audio packet/timing digest and final decoded sample total from 2,880,512 to 2,880,504 (8 samples/track, ~0.167ms), **identically for both codecs**. Thus not exact aux equivalence against default even though size is unchanged. Do not claim bit-exact full A/V or broad quality superiority. Compare explicit AV1 vs explicit x265: same audio/SRT packet hashes, −15.51% wall, −44.59% CPU, −21.28% child peak, −19.61% bytes in this single source; inter-codec quality was not measured here. AV1 passthrough is +2.04% wall / +5.46 MiB child relative to default AV1 in this run. Explicit passthrough preserves true VFR timing (including the final CFR segment's PTS) but requires investigation of last audio sample discard and additional format/source/timebase/quality measurements. Keep current conservative runtime admission unchanged.

### Scope encoder time base to the video stream (auxiliary timing correction)

The preceding AV1 unqualified `-enc_time_base 1:1000` unexpectedly changed audio end sample count, despite improving video cadence. Test explicit video-only `-fps_mode:v:0 passthrough -enc_time_base:v:0 1:1000` on regenerated 60s neutral mixed-cadence multistream recipe, source SHA `d7347b3379aadf2d674fe4a57aed2cc53cd703ddd0cb5d04bc4ebadab03fde98` (container SHA differs from previous regeneration; do not assert byte-identical source). Pinned same build, two CPUs and allocator. Child314028KiB, wall47.021s, CPU59.018s, total6352024B. All1800 normalized source PTS exact, first0.000, duration60.018. Video payload hash `00995ae793aa7c1196beef6f863f3177d88ac9ea2e82e8449a395eb1f26c4040` and decoded ordered pixel hash `50e1ad185bce9a65a019d4221cd59caa142cdb39ace0851b2e3e4d30aaae7ea2` equal previous AV1 default and unqualified runs. **Video-scoped options restored previous default audio hashes** `206481a21456bdb0bff6f65eb78a768b8ff8dd821ddd159e8d5380a423ec4bd8` and `790c923eba6184184a60cc2c66bfb155253d1f06374925b6d5296808d5e47106`, decoded sample counts2,880,512 each, first0.000/last59.994, 3,001 packets per track, and SRT timed digest unchanged. This supports the suspected unqualified encoder timebase cause, with no measurable picture-content change and identical size; it does not prove every input or runtime path. Repeat paired comparisons on the exact same source file, with nonzero timestamps and another container/timebase, before considering a guarded runtime patch. Explicit fps_mode remains outside runtime measured admission; do not lower memory floor.

### Same-source offset A/V replication and MP4 timebase counterexample

Neutral 30s mixed-VFR/CFR full-map MKV source SHA `3725604ced0bd746cb3c899520ba3f1924d8e790b2f2c32fe5516d49cf967d3f`; same-file pair/triple, 900 decoded frames, audio starts 0.000 and video starts 0.500 s, rate labels both 30/1, time_base1/1000. Four 7.5s sections as previous, two noise AAC tracks and two subtitle cues. Canonical AV1 default vs explicit stream-scoped fixed and demux encoder timebase:

| Recipe | Wall s | CPU s | Child peak KiB | Output bytes | PTS mismatch/max ms | Duration |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| Default | 24.863 | 30.994 | 308444 | 3175876 | 675/34 | 30.533 |
| `-fps_mode:v:0 passthrough -enc_time_base:v:0 1:1000` | 24.763 | 31.109 | 304272 | 3175882 | 0/0 | 30.500 |
| `-fps_mode:v:0 passthrough -enc_time_base:v:0 demux` | 23.667 | 30.116 | 304056 | 3175882 | 0/0 | 30.500 |

Exact first video0.500s and first audio0.000s, decoded audio sample counts1,440,768 each/last frame30.014, 1,502 packets per track with identical hashes, two exact timed subtitle hashes. Exact ordered encoded picture payload SHA `a5c11a19f11af0410ad07b2570ef728ef005dd654eabe1f14df45f4b0f4000d9`, decoded pixel SHA `3cf0feff48ec99ef9724b0176a8ad376860c266789cd9e5a675675dcde1062ad`. +6 container bytes only; same 900 picture payloads. Same-file confirmation video-scoped options preserve auxiliary timing and exact picture pixels while correcting the measured VFR timestamp mismatch, including nonzero relative A/V start. One run per variant, not generic speed or memory evidence.

Separate video-only synthetic 12s mixed-cadence MP4 source SHA `664028e1834144f1b1106973befaf323e18c46393f9f761048351c13de2ce55e`, H2648 1920×1080 progressive, 360 decoded frames, `avg_frame_rate=30/1`, **`r_frame_rate=60/1`**, source timebase1/15360. Mixed CFR/alternating/burst/CFR sections; source decoded interval16.666–50ms. Output MKV timebase1/1000.

| Recipe | Wall s | Peak child KiB | Output B | Max normalized paired Δ ms | All360 within 1ms |
| --- | ---: | ---: | ---: | ---: | --- |
| x265 nominal default | 11.731 | 390620 | 947184 | 8.333 | no |
| AV1 canonical default | 9.122 | 291868 | 1089387 | 8.333 | no |
| AV1 video-only fixed timebase | 8.818 | 292956 | 1089387 | 0.333 | yes |
| AV1 video-only demux timebase | 9.240 | 292660 | 1089387 | 0.333 | yes |

All output frame counts360, FFprobe r/avg both60/1 despite actual count and ~12s duration. No exact microsecond matching (MKV rounding); scoped PTS within1ms is the separately justified quantization bound, not relaxation of previously exact MKV-to-MKV witness. AV1 output +15.0% size vs x265, so **fails size criterion for this source**, regardless of timing correction. Actual AV1 output duration11.984 vs x26512.000 and source12.000; frame-end duration needs separate verification. Since media_profile derives fps primarily from average, the original opt-in 30fps trial recognizer would qualify this explicit nominal-60fps case. Draft [#942](https://github.com/Ammmae0x/Enc-v2/pull/942) narrowly rejects explicitly parsed nominal rates >30 for the exact VMAF trial; no broader rate/codec/profile restriction, no change to default or memory floor. Missing/unknown nominal rate remains previous behavior; equal labels from earlier MKV tests do **not** certify CFR. Explicit cadence options remain research-only, outside the current measured admission rule.

### High nominal-rate AV1 end-of-stream duration remains uncorrected

Same exact neutral mixed-VFR MP4 source SHA `664028e1834144f1b1106973befaf323e18c46393f9f761048351c13de2ce55e`, 360 frames. Source final frame PTS11.966667s + duration0.033333s =12.000s. Independently compare AV1 video-scoped demux timebase `passthrough` vs `vfr` (MKV), and passthrough to MP4 (research container control only). Each on same pinned build, video-only.

| Output | Wall s | Peak KiB | Bytes | Max paired Δ ms | Last PTS | Last frame/packet duration | Container duration |
| --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| MKV pass | 9.719 | 293176 | 1089387 | 0.333 | 11.967 | .016 | 11.984 |
| MKV vfr | 9.419 | 293512 | 1089387 | 0.333 | 11.967 | .016 | 11.984 |
| MP4 pass | 8.519 | 292772 | 1090124 | 0 | 11.966667 | .016667 | 11.983333 |

Both MKV variants report nominal/avg60/1 and final five packet/frame durations .016s despite actual PTS intervals 33/34ms. MP4 preserves exact microsecond PTS for all360 and previous four final packets correctly show duration.033333; **last duration still .016667**, nominal60/1, avg21600/719, total video duration11.983333. Thus merely switching `vfr` vs `passthrough`, or output container, does not preserve the last-frame duration. This further supports excluding explicit above-30 nominal cadence from the trial pending properly scoped evidence. Do not force an output framerate or blindly patch packet duration: those may misrepresent genuine VFR, alter frames, or change auxiliary timing. Exact PTS alignment alone is insufficient to prove temporal completeness. Runtime remains unchanged; #942 draft narrow guard passed full GitHub CI 9/9, exact head `9d35ba44c60aff22c67ba00d143266595c9d1585`, run52722956896.

### 30000/1001 CFR MP4 control for the nominal-rate guard

Independent neutral H2648 1080p MP4 with both rate labels30000/1001, timebase1/30000, SHA `24bc35201e9f45a8e4895009525692e0274671cb99e55a277ccca24cf5ab1d83`, 360 frames. Source final PTS11.978633 + duration.033367 =12.012s. Canonical AV1 default MKV:10.055s/293624KiB/1098504B; scoped demux passthrough MKV:9.154s/296128KiB/1098504B; scoped demux VFR MKV:9.019s/294340KiB/1098504B. All360 preserved with maximum .5ms normalized PTS rounding at MKV1/1000, both rate labels remain30000/1001, final PTS11.979 + duration.033, container12.012. MP4 scoped passthrough:9.166s/293844KiB/1097992B, all360 exact microsecond PTS, final duration.033367 and container12.012 exact. This is an in-range CFR temporal control; it supports retaining existing eligibility for 30000/1001 rather than rejecting every fractional or MP4 timebase. No AV1-vs-x265 quality/throughput claim, no production flag or container changes.

### In-range 30000/1001 full-stream quality witness (60.06 s)

Independent three-scene synthetic H2648 1080p, source SHA `04bdd616071005de33a55c029bba3637e5fcf952b079eb5747b25dcf2e4415c7`, 600 frames each of moving noisy crop, chart/moving text, rotating noisy variation. MP4 source segments generated exactly at 30000/1001 with track timebase1/30000, concat at 20.02s intervals into MKV (avg/r 30000/1001, timebase1/1000), two seeded non-musical noise tracks AAC stereo/5.1 and copied SRT. Compare actual canonical trial to nominal web x265 CRF28 scale-only with identical filter/map/audio settings; not the effective CRF26 denoise reference. Local pinned build, 2 CPUs, allocator.

| Codec | Wall s | CPU s | Peak child KiB | Full bytes | VMAF mean | float SSIM mean | PSNR-Y mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x265 nominal | 73.697 | 138.285 | 405580 | 5878936 | 93.229183 | .997553948 | 43.641556 |
| canonical AV1 | 54.533 | 71.844 | 309632 | 5631630 | 95.838668 | .997335891 | 43.537958 |

Both all1,800 independently decoded normalized source PTS **exactly identical**, full two Opus tracks with 2,883,584 decoded samples each, first0.000/last60.074, language tags and both subtitle cues, duration60.082. AV1 child anon quarter maxima241240/261192/248536/248996KiB vs x265360676/364928/369912/370284. AV1 −26.00% wall, −48.05% CPU, −23.66% child peak, −4.21% total bytes. Mean VMAF +2.60949, all60 30-frame (1.001s) windows positive (min+0.99654), but 24/1800 individual frame VMAF losses >2; mean SSIM −.00021806 with46 negative windows (worst−.00088727), PSNR −.10360dB with20 negative windows (worst−2.82678dB). **Fails the strict no-regression fidelity rule**, despite passing speed/size/peak criteria; do not promote canonical trial to a broad in-range fractional-rate replacement. Same existing opt-in source gate and 576MiB headroom retained. This distinct neutral result confirms prior varied-source tradeoff also at fractional CFR; no Railway benchmark or permission change.

### Twelve-minute full-stream neutral child-memory soak and durable checkpoint

An attempted 1,200-second extension verified 36,000 source decoded PTS but lost the local exec transport after its turn ended; the temporary input/output disappeared and no encode-complete or peak record survived. That is **an inconclusive lab interruption, not an encoder OOM or measurement**. To keep evidence recoverable, the next 720-second run stayed within one active turn and wrote atomic 30-second partial RSS checkpoints alongside a separate encode-complete record and subsequent full validation result.

Source: exact previously generated neutral24s H2648 1080p30 canary repeated30 times, source MKV SHA `5346ff28b067633e40689b588ab0635dac96d433493d86ecfe0e087752ce84f0`, 21,600 independently decoded source frame timestamps, two generated silent AAC inputs (stereo/5.1) to stereo Opus and copied SRT early and late source cues (late cue11:52–11:56). Canonical P8Q43T5 LP1 H4 LA8 scale-only, exact existing pinned build, two CPU allocation, decoder/filter/output threads2, same allocator. Bound1000s child encode deadline, 192MiB output cap, /dev/shm temp. Result 588.141 wall s, 826.451 CPU s, 319916 KiB **child** peak (312.42MiB), 63,490,203 total bytes; completed exit0. 21,600 decoded output timestamp witness records matched source within existing 1ms MKV bound, compact video packet SHA256 `5993c8376ba10dcf700de3d36e0fb744e86461372ea8d06c1893f0c309f31c54` (new compact serialization format, not comparable to previous JSON packet digests), decoded frame witness SHA `f8f7a3bdfd6a312a758a3a4e5160fa493d3ee384565aded3ffd9cd36a21e56a1`. Both Opus audio streams retained 34,560,000 decoded samples each, first0.000/last719.994, expected channel count/language tags, two copied subtitle texts and output duration720.008.

| Source duration | Child wall s | Full child peak KiB | Anon median last30s excluding teardown KiB | Postwarm anon slope KiB/wall-s | Second-half anon slope KiB/wall-s |
| --- | ---: | ---: | ---: | ---: | ---: |
| 240s | 188.515 | 316996 | 255004 | 46.417 | previously not reported |
| 480s | 343.930 | 323952 | 262240 | 20.974 | 9.777 |
| 720s | 588.141 | 319916 | 258288 | 7.820 | 6.828 |

The 720s child peak is 3.94MiB below the earlier 480s run, with anonymous-RSS quarter maxima269096/280368/265176/267732KiB, medians250788/256332/257444/258184KiB (292 usable samples, final5s excluded). Post-first-quarter slope +7.820KiB/wall-sec, observed endpoint delta+4,996KiB. Slower apparent growth over these particular repeated neutral runs is encouraging, **not proof of a plateau, arbitrary input quality, hours of production stability, or Railway cgroup headroom**. Wall speed varies between local runs; this was not a paired x265 speed experiment. Retain exact source qualification and conservative 576MiB headroom policy.

Added [offline soak summary](research/research_av1_soak_summary.py) on this research branch. It reads only an explicitly supplied local checkpoint/result JSON (2MiB bound), rejects invalid timestamps/RSS values, distinguishes partial checkpoints (no reported child peak) from encode-complete records, omits final5s teardown only for complete records, and reports fixed30s/quarter windows and slopes without claiming runtime admission. Nine new deterministic tests plus previous49=58 local research tests; exact branch head `3bb195f2e2775135c9d1f44ba230b0bcc7213d6c`, CI52730055943 9/9 success. Full output/media witness remains separate from memory summary. No production changes.

### Scoped video output worker-count control (retain existing setting)

Neutral 24s canary remuxed into MKV with two seeded non-musical noise AAC inputs → 2 stereo Opus tracks and 2 copied subtitle cues. Exact source SHA `4936f860e815bf4189ac037afa2a7a24ad9418c613511ae2617d32bb18bd819f`, 720 CFR source PTS. Same actual trial canonical P8Q43T5 LP1/H4/LA8 scale-only, pinned build, 2 CPUs, decoder/filter2 and global `-threads 2` retained. Only add `-threads:v:0 1` in candidate to avoid altering audio output threads. Mirror 2→1→1→2.

| Video output threads | Wall s | CPU s | Peak child KiB |
| --- | --- | --- | --- |
| 2 | 20.647 / 20.364 | 28.737 / 28.639 | 305408 / 305576 |
| 1 (scoped) | 20.648 / 20.729 | 28.864 / 29.067 | 305176 / 305424 |

All four exact source-aligned decoded 720 PTS; video packet payload `0fd83ac652b9d36fec3758b205c2d7eb7723cd91991adf2ee8627500cd10cc8d`, ordered decoded frame payload `11b0906c7703af5517210563b99602dd1285ba9aaa0e396c9a5c82c65d229a06`; both audio timed packet digests exact (1,201 packets per track; 1,152,000 decoded samples each, first0 / last23.994), subtitle timed digest identical, final duration24.008 and total2,407,178B exact. Scoped 1 max child reduction only 152KiB (~0.15MiB); median wall **+0.89%**, CPU +0.97%; no meaningful memory or speed win. Do not complicate current output thread policy or admission rules for negligible benefit. Retain proven decoder/filter/scope distinctions; no runtime edit.

### Combined decoder/filter worker reduction, full multistream exact-output replication

Test existing canonical P8Q43T5 LP1/H4/LA8, output threads2 retained; reduce only input video decoder2→1 and scale filter threads2→1 together. Previously each isolated reduction was tested, but combined effect required fresh same-file validation. No changed codec/CRF/maps, no headroom floor reduction.

Neutral24s full-map same-file source SHA `30b4b3fe875d9b764e4635be7676c4e7adaee6c98d37d0240a9cea7a388a5b42`, synthetic canary remux with non-musical noise stereo/5.1→Opus and SRT; mirror default→candidate→candidate→default.

| Decoder/filter | Wall s | CPU s | Child peak KiB |
| --- | --- | --- | --- |
| 2/2 | 20.988 / 20.875 | 29.148 / 29.412 | 310760 / 305284 |
| 1/1 | 20.652 / 20.264 | 28.946 / 28.216 | 294484 / 300812 |

Candidate maximum child peak −9,948KiB (9.72MiB), median wall −2.26%, CPU −2.39%. All720 normalized source PTS exact, video packet payload/pixel MD5 digests match previous canary full-map control, both timed audio packets and 1,152,000 decoded samples each, SRT timed payload, duration24.008 and full2,407,178B identical within the same source.

Independent new varied 60s source SHA `dd9f4eeefafe59b6979a9067feed1bb8fd0d92003479d61a13332829abc62043` (three scenes: rotated/noisy texture, panned/hflip texture, screen/chart/moving text/noise), exact1800 normalized source PTS, same noise AAC→Opus stereo/5.1 and SRT, candidate then reference adjacent run. Both full-stream output signatures exact: packet SHA `8c7c3b1cec857e0719fdd66ff5c256d41b90ae5505149739128061ce529cfb58`, decoded witness `504098bfe4120dcaeabfa4ab5a3d09ff09c9f5ee03f349d43a7b7e8c17171032`, codec extradata/metadata, both timed audio packet hashes/2,880,512 samples each, start0/last59.994, languages, subtitle digest and duration60.018. Total4,382,509B identical.

| Decoder/filter | Wall s | CPU s | Child peak KiB | Anon quarter max KiB |
| --- | ---: | ---: | ---: | --- |
| 2/2 | 58.362 | 81.456 | 309188 | 244140 / 247064 / 247768 / 266260 |
| 1/1 | 56.297 | 76.113 | 302156 | 241512 / 239012 / 239684 / 250648 |

Candidate −3.54% wall / −6.56% CPU / −7032KiB child peak (6.87MiB), exact picture/auxiliary output in this measured source. Combined reduction is promising but local run-to-run variation remains; no generic throughput guarantee, no actual Railway headroom data, and no change to AV1-vs-x265 fidelity rejection for varied sources. Current canonical trial admission explicitly requires original decoder2/filter2, retain until separately qualified opt-in change is authorized. Do not reinterpret existing saved custom templates or lower the576MiB floor.

### Combined worker reduction: two-minute varied source, fractional CFR and practical opt-in

Independent full 120s varied source SHA `a6a13cd363ffa809376e2d6b9e2b810f6b83bf5222cf19db00192345a1b7f926`, six synthetic20s scenes, noise AAC stereo/5.1 → stereo Opus and SRT. Same P8Q43T5 LP1/H4/LA8, no quality/filter expression/GOP/map change; default decoder/filter2/2 then candidate1/1 with same exact source. All3600 independently decoded normalized PTS exact; full video packet hash `651db95b0d9510fe2486a99942feb362f6decda1f97ac4ff19451c7f61cd7d77`, decoded frame hash `da436b2f7ed5447d1547596552a2784aa9ec4b1d76d32b115f034c47c086c6bf`, video metadata/extradata, both audio timed packet hashes and 5,760,000 decoded samples per track, subtitle timed digest, duration120.008 and 8,198,413 total bytes exact.

| Decoder/filter | Wall s | CPU s | Child peak KiB | Anon quarter maxima KiB |
| --- | ---: | ---: | ---: | --- |
| 2/2 | 100.213 | 137.271 | 312400 | 244456 / 249320 / 255840 / 248700 |
| 1/1 | 100.195 | 134.504 | 308928 | 248316 / 268532 / 256144 / 256672 |

Candidate only −3,472KiB (3.39MiB) child peak and −2.02% CPU; wall essentially unchanged (−.018%). In this longer run anonymous maxima did not all decrease, so do not infer lower steady anonymous memory or stable speedups from the earlier24/60s tests. Exact output was reproduced.

Independent short 30000/1001 CFR full-map MKV source SHA `3d64fe84e6ee3208415176fdb2a9bb19489502eb5160eb5a35bf2c0f1bb2b600`, 360 frames, 12.012s video, both nominal/avg30000/1001, timebase1/1000. Default2/2 10.021s/13.125CPU/301616KiB vs1/1 9.418s/12.241CPU/294340KiB; both all360 PTS exact, video payload `c7a6a6622a7e9ceb94277404a1ac5e01c0d8b58c2ad595ac764f82ef21b6e6fe`, decoded pixels `beda5ad109fccd6efea39bebcae89879c655eeaacec58e3362f1b96df2a90500`, audio timed packet hashes and577536 samples each, SRT digest, duration12.040,1258693B identical. Single short pair only; no general fractional-rate fidelity or speed claim.

Practical routing finding: with a **synthetic** complete 1GiB/2CPU memory record, available600MiB, used41%, anon300MiB, file80MiB, zero PSI, cooldown false, the actual unchanged `apply_cgroup_tune` and exact `plan_launch` return BALANCED/moderate_headroom, filters1, output threads2, lookahead8. Original2/2 template is capped to 2/1 and fails exact trial recognition; measured 1/1 stays 1/1 and qualifies for the same576MiB floor. This does **not** reduce required raw headroom or imply current Railway has 600MiB available.

[Draft #943](https://github.com/Ammmae0x/Enc-v2/pull/943) adds a separately named exact built-in `av1_railway720_vmaf_workers1` while preserving the original preset/name/template, no default or saved custom override reinterpretation. It is stacked on #942's explicit above-30 nominal-rate guard, includes it in the main-targeted draft for CI, and must not merge without approval (review #942 first or authorize combined work). Both measured 2/2 and 1/1 only; mixed pairs remain unqualified; all existing source/ladder/fallback/prefetch/retry and576MiB floor safeguards retained. Eleven isolated pure policy tests with exact parser helpers, actual routing-function selection/fallback checks, and exact governor plan with synthetic memory sample passed locally; full GitHub CI pending. No production AV1 activation and no selection/default change.

### Worker-count VFR relative non-regression, but not a speed upgrade

A source with equal nominal/average 30/1 can still be VFR. Repeat the known neutral mixed CFR/VFR MKV source class with both canonical worker pairs; **compare relative output timing**, not an absolute source-cadence pass. No scoped passthrough flag here, no quality claim.

60s full-map same-file pair source SHA `aaac9226714f097c61758f92f168671784f8b5b5eb07dfa193958d2f605699f6`, actual intervals16/17/33/34/41/42/50ms. 2/2 46.393s,62.858CPU,315776KiB; 1/1 56.266s,75.052CPU,305628KiB. Candidate −10,148KiB (9.91MiB) max child peak, **+21.28% wall / +19.4% CPU** in this one pair. Both default outputs mismatch 1,349/1,800 normalized source PTS (max34ms), but exact same output PTS digest `4bc195d3f5059a800306a888c20b54b1c98ef2de6fc876f6ef82c653c2073e7a`, picture payload `00995ae793aa7c1196beef6f863f3177d88ac9ea2e82e8449a395eb1f26c4040`, ordered decoded pixel digest `50e1ad185bce9a65a019d4221cd59caa142cdb39ace0851b2e3e4d30aaae7ea2`, both audio+SRT timed digests, 2,880,512 samples each, total6,352,024B and duration60.033.

Independent shorter 24s mixed VFR source SHA `f80ba036ca28cd974c12eb4a5524224afd3ec846bc22aed6897696811c4e2c16`, same class of irregular intervals, 720 frames, mirror2/2→1/1→1/1→2/2.

| Decoder/filter | Wall s | CPU s | Peak child KiB |
| --- | --- | --- | --- |
| 2/2 | 19.658 / 18.749 | 26.324 / 25.283 | 305864 / 309884 |
| 1/1 | 18.914 / 19.997 | 24.934 / 26.309 | 293940 / 295800 |

Candidate max −14,084KiB (13.75MiB); median wall +1.31%, CPU −0.71%. Wall variation within repeats. All four same normalized output PTS digest `a70eedae2d8e72225f6eecf3e11c98a782a951c00157ebef6d4c6d63e8a6a5b5`, but mismatch539/720 source PTS, max34ms; exact picture payload `5d3927ba1d07cd73cc5e6d585cc0afc6a979abb6fc854209d47ed9301da02261`, decoded pixel digest `9962ffaac572c0aca3a39cc765be39ccd6694ee7c7847c9bb394e1308c2d5b9e`, aux digests and1,152,000 audio samples each, 2,541,529B/duration24.033 exact. No new timing regression relative to existing trial, **no source-cadence fix**. Worker1/1 is not a universal speed improvement: VFR runs are mixed, and the 60s pair is materially slower. Keep optional. [Draft #943](https://github.com/Ammmae0x/Enc-v2/pull/943) initial full CI52735309758 all9 passed; added docs-only caveat at head `da2858018a070f4b119292739268e61061db7a8a`. Existing QC/fallback, default, headroom and production remain unchanged.

### Production route attribution and diagnostic/worker draft compatibility (read-only observation)

The live fork-backed Railway deployment at the time of this check is still the earlier image, not these drafts. A bounded full deployment log read (375 rows after boot) at 11:07 UTC returned eight fixed early `source is not qualified` AV1 fallback messages; zero admitted/late-recipe/memory-rejection events were observed for those jobs. No source shape fields were present in the available log records, so it would be misleading to attribute them to a specific codec, geometry, rate or RAM condition. No source media or contents inspected. The new worker-count option cannot make an unqualified source eligible.

[Draft #944](https://github.com/Ammmae0x/Enc-v2/pull/944) reconciles #933's bounded early-source labels with the exact nominal-rate predicate already in #942, so an explicitly reported nominal60/1 with average30/1 produces fixed `nominal_frame_rate` when rejected rather than a generic stream-layout label. It was reconstructed on exact current main + #942 to preserve intervening unrelated worker code; original #933 untouched, no double merge. No logging of raw file names, paths, source values or contents. Six isolated pure-policy methods and five actual selector/log cases passed locally; full CI52737117438 all9 passed at exact head `f97cea4eb58b5cbaddb727ccea107a7774b9e979`. #943 docs-only VFR caveat head `da2858018a070f4b119292739268e61061db7a8a` also passed CI52736389729.

Prospective combined local integration of the two draft features (no repository write or merge) preserved both exact preset-name/template pairs, common source/nominal gate, and diagnostic helper. 12 isolated pure policy methods and 12 actual selector cases passed for valid original/worker presets, nominal-rate rejection, unsupported codec, missing profile, ladder, and mismatched custom name/template pairs which were not reinterpreted. This is a useful compatibility check only; not hosted CI of a combined branch or a deployment approval. Actual source qualification and one neutral eligible end-to-end production run remain separate requirements.

### Actual ffprobe/profile witness exposes raw interlaced source gap

Pinned neutral FFmpeg 8.1 synthetic input (no user files): 1920×1080 testsrc2 at60fps, `tinterlace=mode=interleave_top,format=yuv420p`, x264 `-flags +ilme+ildct -top 1`, four-second MKV. Control generated progressive H2648 1080p30 with otherwise equivalent source format. Actual ffprobe video reports `field_order=tb` on interlaced source and `progressive` on control, both average/nominal30/1. The exact current `parse_ffprobe_payload` preserves selected raw video stream in `video_streams` but does **not** flatten field_order/interlaced. Original trial source qualifier (including #942) accepted both, despite intended progressive restriction. This is a real source safety mismatch, not a conclusion from a fabricated profile dict.

Updated draft #944 to use a single shared field-order predicate in admission and bounded reason helper. It rejects explicit non-progressive flattened or selected raw primary video field order (and explicit interlaced marker), retains prior handling of unknown/missing field order, no change to other AV1 profiles, and returns fixed `field_order` for rejected interlaced sources. Re-ran actual neutral ffprobe payload through exact parser: tb rejected, progressive stays qualified. Seven isolated policy tests passed; full hosted CI rechecking head `848c07ecdb5a68b778411bf2c17fe62b16ad0365`. Neither #943 worker option nor production changes are authorized; review #944's source safety before introducing optional workers1. No logs or private user media inspected for this fixture.

### Actual probe admission matrix and prospective integration after interlaced guard

Run the exact production `parse_ffprobe_payload` and draft #944 source qualifier/diagnostic on ten short neutral FFmpeg/ffprobe-generated sources (no external or user media), pinned build. Progressive H.2648 1080p30 accepted; 720p rejected `geometry`; 1080p60 rejected `frame_rate`; H.26410 rejected `pixel_format_or_depth`; HEVC8 rejected `codec`; explicit H.2648 PQ/HLG transfer (actual ffprobe `smpte2084`/`arib-std-b67`) rejected `hdr`; H2648 1080p30 interlaced raw tb rejected `field_order`. For two true video streams with exact trial map `0:V:0`, interlaced first rejected and progressive first accepted even with an unused interlaced second stream. This tests selected raw stream ordering, not the presence of arbitrary other video streams. All ten matched expected outcomes. Initial synthetic PQ/HLG tagging via ordinary encoder options did not actually write the transfer value visible to FFprobe; it was **not valid HDR evidence** and did not imply a new guard defect. Explicit neutral H.264 metadata bitstream filter produced verified transfer values for the valid controls. Missing/unknown transfer is still not proof of SDR; the original unknown handling is retained.

Prospective local integration of latest #944 field/nominal source guards + #943 exact worker1 preset: 13 isolated pure-policy methods and 16 actual selector cases (both exact templates, known progressive, actual interlaced source, nominal-rate rejection, codec, unavailable profile, ladder and two swapped custom names) passed; four actual-probe memory floor checks admitted progressive at same576MiB and rejected interlaced for both worker pairs. No repository merge or hosted prospective combined CI. Latest #944 exact head `848c07ecdb5a68b778411bf2c17fe62b16ad0365` full hosted CI52737915639 9/9 success. Original production and default remain unchanged.

### Bounded packet cadence observation: sparse sampling misses localized VFR

Equal nominal/average fps is not proof of constant cadence. Neutral24s H2648 1080p MKV controls, all rate labels30/1 and timebase1/1000, two B-frame reordering depth. Compare all720 packet presentation timestamps sorted vs three bounded ffprobe windows `-read_intervals 0%+#90`,8,16 seconds; trim eight sorted points at each edge (74 retained per window) to reduce boundary reordering artifacts; outliers deviate from 1/30s by >1ms.

| Source SHA (prefix) | Full packet delta outliers | Sample-window outliers at 0/8/16 | Sparse result |
| --- | ---: | --- | --- |
| CFR `7949add8` | 0 | 0 / 0 / 0 | no irregularity observed |
| mixed VFR `95b8f822` | 360 | 0 / 73 / 52 | irregularity detected |
| localized VFR `c6d65337` | 30 | 0 / 0 / 0 | **missed** the localized alteration |

Full JSON packet probes took .034–.054s and ~40.8kB for these tiny neutral clips. Three samples each cost ~.025–.030s and ~5kB. Sparse absence is emphatically not CFR certification, even on this controlled short input; do not install it as a pass gate.

Added [bounded streaming cadence witness](research/research_av1_cadence_scan.py), offline research only. It consumes timestamp-only local ffprobe CSV via stdin with fixed-decimal validation, bounded line length128, ≤500,000 packets, bounded reorder heap (default32+one insertion, max65), rational reference rate and ≤1ms tolerance. Nonmonotonic/duplicate/missing/malformed/over-limit input is **inconclusive**, not passed; absent observed irregularity is never decoded CFR certification or runtime admission. Seven new deterministic tests and previous58=65 local research methods passed. Explicit illustrative invocation:

```sh
ffprobe -v error -select_streams v:0 -show_packets -show_entries packet=pts_time -of csv=p=0 neutral.mkv | python research_av1_cadence_scan.py --fps-num 30
```

Use a bounded external process timeout and fail on probe error (research shell used explicit timeout and checked both process exit codes). Do not paste this into live bot until a separately measured admission/resource/cancellation design is reviewed.

Local pinned ffprobe, two CPUs, tmpfs-only neutral controls, independent timing via wait4. 12-minute repeated synthetic canary video-only MKV (1,006,307,500B, SHA `46b5c0fd6744c882a049a1693516c92621591175ff463971e2bb339e4b8b791d`), full21,600 packet scan: zero outliers, max quantization delta.667ms, heap33; combined pipeline wall .3749s, ffprobe child peak37,120KiB CPU.3667s, scanner peak9,600KiB CPU.1722s. Distinct localized VFR24s source (25,912,121B, SHA `6ab402035d505237445eba0d4843295fb2e489e8dcacb7c2fe6cbb43d4ae086c`) full720 packet scan detected30 outliers, max17.333ms, heap33, wall.0500s, ffprobe peak36,628KiB and scanner9,600KiB. These peaks are separate process peaks, not a measured total cgroup peak. Tmpfs read time is not Railway disk/network or proof of safety under its memory ceiling. Packet PTS do not by themselves establish decoded picture cadence/end duration. No runtime scan, source rejection expansion or admission-floor change has been applied.


### Native 720p H.264 mixed-contrast independent holdout: do not widen the trial

Dec 30, still on the pinned FFmpeg/SVT build, 2-CPU affinity and allocator settings, independent neutral 1280x720 H2648 30fps 24s testsrc2, contrast .62 / brightness -.06 during seconds 8–16, deterministic temporal noise 4 seed 30571, libx264 veryfast CRF18 GOP120. Source SHA256 `c8d27725db6664ee069d7d34a7b8d202ad0db5196061e1e4b3d5533ee625cb82`. Video-only encodes, exact nominal web x265 CRF28/LA15 Lanczos-only reference and matching scale-only filter, implicit GOP, decoder/filter/output threads2. Not the separate observed effective CRF26/denoise recipe, not Railway wall time. All 720 normalized decoded source/output PTS identical; all 720 full-frame quality observations per recipe.

| Recipe | Wall s | CPU s | Peak child KiB | Bytes | VMAF | SSIM | PSNR-Y | Frames VMAF drop >2 | Negative 1s windows VMAF/SSIM/PSNR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| x265 CRF28 | 59.067 | 111.906 | 367408 | 4568166 | 92.998622 | .996823 | 41.344265 | — | — |
| P8/Q43/T5 LP1/H4/LA8 | 26.027 | 31.911 | 272032 | 4715564 | 95.512576 | .996312 | 41.960175 | 11 | 0/24/1 |
| P8/Q43/T4 LP1/H4/LA8 | 36.038 | 39.997 | 272888 | 4714724 | 94.249010 | .997171 | 41.709769 | 51 | 0/0/2 |
| P8/Q42/T5 LP1/H4/LA8 | 26.278 | 32.093 | 272152 | 5130941 | 95.455277 | .996475 | 42.272372 | 5 | 0/24/0 |

All candidates used less CPU/child RSS, but all were larger than x265. Q43/T5: +3.23% bytes with SSIM lower across all windows. Q43/T4: +3.21% bytes and 51 weak VMAF frames despite higher SSIM. Q42/T5: +12.32% bytes and persistent SSIM regression. One same-session run per recipe; wall ratios are unreplicated. No production eligibility expansion, preset or floor change. This independent holdout adds counterevidence to the earlier native 720p30 comparison: lower RSS/CPU alone is not sufficient to satisfy the joint size and quality requirement.

Additional narrow negative guard controls on the same pinned build: a 6s neutral H264 1080p30 fixture remuxed with SAR4:3/DAR64:27 produced 1280x720 with identical SAR/DAR metadata in both exact nominal reference and trial outputs (single short video-only run, not quality validation). Three 12s neutral video fixtures with 2/16/32 duplicated synthetic silent stereo AAC tracks mapped to 2/16/32 Opus tracks successfully; respectively 293792/311868/331532 KiB child peak, 9.074/9.305/11.248s wall, 11.763/12.719/15.686s CPU. These short synthetic process peaks are not total cgroup measurements and do not certify hours of real mixed/multichannel audio. No new runtime guard warranted from these controls.


#### Matched effective CRF26/denoise control after verifying the actual fallback command

The nine production encoder start records on Dec 30 all indicated x265 fast CRF26, pools2/frame-threads1; most LA14/G96–121, two LA12 with filter threads1. The ninth used decoder/filter/output threads2, LA14/G120 and the existing Lanczos + hqdn3d=1.2:1.2:4:4 chain. No private source media was accessed or used. This is why the nominal scale-only CRF28 test above is not an effective production comparison.

Fresh same-generation neutral 720p30 24s input (container SHA `c82dfc203611765cb62d526529b07414b91aa4c5c781057f2a89a466a82c8cdf`), same pinned binary/allocator/2-CPU affinity, both encoders use the verified denoise chain and G120, video-only. All 720 decoded source/output normalized timestamps and full-frame metric alignments verified. Compare P9/T4 LP1/H4/LA8 independent of the guarded nominal trial:

| Recipe | Wall s | CPU s | Peak child KiB | Bytes | VMAF | SSIM | PSNR-Y | Weak frames >2 | Negative VMAF/SSIM/PSNR windows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| x265 effective CRF26/LA14 | 26.526 | 50.785 | 367060 | 6109772 | 94.676501 | .998389 | 43.195755 | — | — |
| P9/Q38/T4 LP1/H4/LA8 | 21.269 | 24.465 | 260184 | 6073958 | 95.301205 | .998355 | 42.883777 | 36 | 2/16/24 |
| P9/Q39/T4 LP1/H4/LA8 | 20.266 | 23.635 | 260416 | 5388030 | 94.762731 | .998166 | 42.329456 | 85 | 9/23/24 |

Q38 is only .59% smaller, with ~19.8% lower wall and 29.1% lower child RSS, but negative SSIM/PSNR and per-frame VMAF tails. Q39 ~11.8% smaller, ~23.6% faster and ~29.1% lower child RSS, but worse quality tails. Both reject strict fidelity. These are single within-session timing comparisons, not a runtime or universal codec claim. No admission expansion, new preset or floor change. #930 prior docs commit `d9bc485cb414cb9db0e8abf07265a515a80c0ef4` CI52749394930 passed 9/9 checks.
