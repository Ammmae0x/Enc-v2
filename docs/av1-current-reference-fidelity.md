# AV1 qualification against the December 29 CRF 28 reference

**Research only. Do not treat these results as production admission or a default-preset recommendation.** The live x265 recipe observed on December 29, 2026 used `fast`, CRF 28, lookahead 15, 10-bit output and Lanczos scaling without denoising. Earlier CRF 26 / lookahead 14 / denoising tests are not interchangeable with this baseline.

Three generated, non-user-media inputs were encoded on Linux with the repository-pinned FFmpeg 8.1/SVT-AV1 4.3 build, constrained to two lab CPU cores. All encoder/decoder/filter threads were bounded to two, SVT LP=1, lookahead=8, hierarchy=4. Audio and subtitles are excluded from these isolated video measurements. The source and outputs preserve cadence and scale to 720p; no intentional GOP override. Process RSS is an FFmpeg process peak, **not** whole-container memory or evidence of Railway safety. Wall-clock comparisons are within each run, as available host CPU varies.

## Complete-frame comparisons

Positive percentages are time or file-size savings versus the corresponding x265 row. “Loss >2” counts corresponding frames with a VMAF decrease greater than two points. The final column counts one-second windows whose mean VMAF or mean SSIM is lower than the reference. All frames were evaluated (720, 360, and 1,800, not every sixth frame); the HEVC10 and independent 60-second runs also explicitly verified all decoded presentation timestamps against the source.

| Fixture | Recipe | Seconds (saving) | Video container bytes (saving) | Peak process RSS MiB | Mean VMAF | Mean SSIM | VMAF loss >2 | Negative VMAF / SSIM windows |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| H.264 8-bit mixed contrast, 24 s | x265-current-CRF28 | 53.167 (+0.0%) | 2,250,809 (+0.0%) | 384.3 | 93.029 | 0.997394 | — | — / — |
| H.264 8-bit mixed contrast, 24 s | P8q42-H4-default | 31.654 (+40.5%) | 2,048,833 (+9.0%) | 285.6 | 93.746 | 0.996931 | 24 | 1 / 24 |
| H.264 8-bit mixed contrast, 24 s | P8q43-H4-tune5 | 33.552 (+36.9%) | 2,090,315 (+7.1%) | 286.9 | 95.843 | 0.996938 | 1 | 0 / 24 |
| H.264 8-bit mixed contrast, 24 s | P8q44-H4-tune5 | 39.604 (+25.5%) | 1,862,057 (+17.3%) | 286.9 | 95.653 | 0.996854 | 1 | 0 / 24 |
| HEVC 10-bit fractal (BT.709 matrix), 12 s | x265-current-CRF28 | 27.842 (+0.0%) | 872,452 (+0.0%) | 401.5 | 85.918 | 0.996426 | — | — / — |
| HEVC 10-bit fractal (BT.709 matrix), 12 s | P8q42-H4-tune5 | 23.656 (+15.0%) | 897,860 (-2.9%) | 307.4 | 87.370 | 0.996861 | 33 | 0 / 0 |
| HEVC 10-bit fractal (BT.709 matrix), 12 s | P8q43-H4-tune5 | 21.204 (+23.8%) | 829,491 (+4.9%) | 306.6 | 87.048 | 0.996694 | 39 | 0 / 1 |
| HEVC 10-bit fractal (BT.709 matrix), 12 s | P8q44-H4-tune5 | 21.537 (+22.6%) | 768,754 (+11.9%) | 307.1 | 86.712 | 0.996562 | 46 | 0 / 2 |
| H.264 8-bit mixed contrast, 60 s | x265-current-CRF28 | 103.296 (+0.0%) | 5,619,199 (+0.0%) | 384.3 | 93.140 | 0.997363 | — | — / — |
| H.264 8-bit mixed contrast, 60 s | P8q43-H4-tune5 | 88.691 (+14.1%) | 5,225,912 (+7.0%) | 287.4 | 95.890 | 0.996960 | 6 | 0 / 60 |

The P8 CRF 43 `tune=5` combination is an exploratory candidate: all three fixtures show smaller output, faster encoding and better mean VMAF. The minimum corresponding-frame VMAF changes were -2.301 and -7.322, however. In the first fixture SSIM was slightly lower in all 24 one-second windows; in the harder fixture 39 out of 360 frames lost more than two VMAF points. The candidate therefore **does not qualify as strictly quality-equivalent**. The pinned SVT encoder explicitly reported that its VMAF tune applies an internal unsharp-mask preprocessing step in the longer run. This can change image characteristics beyond codec quantization; a VMAF-optimized tune should not be judged only on mean VMAF. A full video may also exhibit other scene transitions, motion, or texture not represented by the synthetic sources.

The independent 60-second H.264 test used a different noise seed (9923) and altered contrast during seconds 20–40. At CRF 43 tune5, x265 103.296 s / 5,619,199 bytes / 384.3 MiB peak became 88.691 s / 5,225,912 bytes / 287.4 MiB peak (14.1% faster, 7.0% smaller, 25.2% less process peak). The AV1 RSS samples taken every two seconds were 275,140 KiB at 10 s, then mostly around 277,700 KiB after warm-up through 86 s. All 60 one-second VMAF windows improved, but all 60 SSIM windows were lower and six of 1,800 individual frames lost more than two VMAF points. These are short controlled process observations, not a guarantee for a multi-hour encode or a 1 GB cgroup with concurrent work.

The full-frame check caught 24 weak frames in the P8 CRF 42 default mixed-contrast result versus two when sampling every sixth frame. Use the full comparison for qualification rather than extrapolating a sampled score.

## Reproduction

On a separate Linux lab with the pinned FFmpeg binary, `taskset` and GNU time available. Keep media local and generated; do not run the benchmarks alongside the production encoder. These commands use synthetic visual input only.

```sh
# Example fixture: 24 seconds, 720 frames, mixed contrast and deterministic noise.
FF=ffmpeg
VF="scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos"
taskset -c 0-1 "$FF" -hide_banner -nostdin -y -f lavfi \
  -i 'testsrc2=s=1920x1080:r=30:d=24' \
  -vf "eq=contrast=0.62:brightness=-0.06:enable='between(t,8,16)',noise=alls=4:allf=t+u:all_seed=4137" \
  -filter_threads 2 -an -c:v libx264 -preset veryfast -crf 18 -threads 2 \
  -g 120 -pix_fmt yuv420p source.mkv

/usr/bin/time -v taskset -c 0-1 "$FF" -hide_banner -nostdin -y -threads 2 -i source.mkv \
  -an -vf "$VF" -filter_threads 2 -pix_fmt yuv420p10le \
  -c:v libx265 -preset fast -crf 28 \
  -x265-params 'pools=2:frame-threads=1:rc-lookahead=15:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0' \
  -threads 2 ref.mkv

/usr/bin/time -v taskset -c 0-1 "$FF" -hide_banner -nostdin -y -threads 2 -i source.mkv \
  -an -vf "$VF" -filter_threads 2 -pix_fmt yuv420p10le \
  -c:v libsvtav1 -preset 8 -crf 43 \
  -svtav1-params 'lp=1:lookahead=8:hierarchical-levels=4:tune=5' -threads 2 candidate.mkv

for name in ref candidate; do
  taskset -c 0-1 "$FF" -hide_banner -nostdin -y -threads 2 -i "$name.mkv" -threads 2 -i source.mkv \
    -filter_complex_threads 2 -filter_complex \
    "[0:v]setpts=PTS-STARTPTS,format=yuv420p10le[d];[1:v]${VF},setpts=PTS-STARTPTS,format=yuv420p10le[r];[d][r]libvmaf=log_fmt=json:log_path=${name}.json:n_threads=2:n_subsample=1:feature='name=psnr|name=float_ssim'" \
    -an -f null -
done
```

For the independent 60-second H.264 fixture, use `d=60`, `between(t,20,40)` and `all_seed=9923` in the H.264 source-generation command. For the HEVC10 fractal fixture, start in a separate empty lab directory and replace the source-generation step with:

```sh
taskset -c 0-1 "$FF" -hide_banner -nostdin -y -f lavfi \
  -i 'mandelbrot=size=1920x1080:rate=30' \
  -vf 'eq=contrast=0.62:brightness=-0.04:saturation=0.82,noise=alls=2:allf=t+u:all_seed=2029' \
  -filter_threads 2 -t 12 -an -c:v libx265 -preset ultrafast -crf 18 \
  -x265-params 'pools=2:frame-threads=1:rc-lookahead=8:colorprim=bt709:transfer=bt709:colormatrix=bt709' \
  -threads 2 -g 120 -pix_fmt yuv420p10le \
  -colorspace bt709 -color_primaries bt709 -color_trc bt709 source.mkv
```

The HEVC10 source generator requests BT.709 primaries and transfer, but the inspected stream exposed only the BT.709 matrix. Do not use this fixture as proof of a fully tagged BT.709 SDR admission match.

Before comparing the two JSONs, verify the same decoded frame count and normalized PTS; pair the same frame indices and form contiguous 30-frame windows at 30fps. Compare minimum, fifth percentile and per-window mean alongside the pooled metrics. The tuning parameter meaning is documented in [SVT-AV1 v4.3 parameters](https://gitlab.com/AOMediaCodec/SVT-AV1/-/raw/v4.3.0/Docs/Parameters.md).

## MS-SSIM tune (tune 4), repeatability and CPU cost

The VMAF-preprocessing result above is not the only candidate. SVT tune 4 targets MS-SSIM; no unsharp-mask warning was observed for these runs. That is not proof that image characteristics are unchanged. Evaluate each corresponding frame as before.

Two alternating local repetitions per recipe used exactly the same source packet signature, source stream metadata, FFmpeg executable, scale filter and decoded normalized PTS as the original full-frame comparisons. Each output packet signature and decoded PTS matched the previously evaluated output before reusing any full-frame quality metrics. Wall and CPU times were remeasured, never reused. LP1 and LP2 produced identical video packets for the mixed-content tune4 CRF43 experiment; LP2 took 52.549 s versus 43.181 s for LP1 and increased peak RSS from 295,472 to 435,756 KiB, so allocating more threads/memory is not automatically faster on two cores.

| Fixture | Recipe (LP1, H4, LA8 for SVT) | Two wall times (s) | Median wall s | Median CPU s | Max peak KiB | Bytes | VMAF / SSIM | VMAF losses >2 | Negative VMAF / SSIM 1s windows |
|---|---|---|---:|---:|---:|---:|---|---:|---:|
| 24 s mixed H.264 | x265 CRF28 | 45.916 / 49.471 | 47.694 | 90.359 | 392,272 | 2,250,809 | 93.029 / .997394 | — | — |
| 24 s mixed H.264 | P8 tune4 CRF43 | 47.769 / 45.627 | 46.698 | 57.647 | 295,780 | 2,031,118 | 94.444 / .997702 | 15/720 | 0 / 0 |
| 24 s mixed H.264 | P8 tune4 CRF42.25 | 43.613 / 47.538 | 45.576 | 56.242 | 296,660 | 2,209,068 | 94.566 / .997750 | 15/720 | 0 / 0 |
| 12 s hard HEVC10 | x265 CRF28 | 28.843 / 34.333 | 31.588 | 59.413 | 410,764 | 872,452 | 85.918 / .996426 | — | — |
| 12 s hard HEVC10 | P8 tune4 CRF48.25 | 32.590 / 32.884 | 32.737 | 41.641 | 315,220 | 862,425 | 86.862 / .997497 | 48/360 | 0 / 0 |

For H.264 q43, the repeated median CPU cost decreases by 36.2%, maximum process peak by 24.6% and bytes by 9.8%; wall time decreases only 2.1%. Fractional q42.25 has a similar CPU gain and 1.85% smaller output. On the hard HEVC10 fixture the same q43 setting was 50.3% larger than x265; matching the reference size required q48.25 (1.15% smaller), with 29.9% less CPU cost and 23.3% less process peak but 3.6% slower median wall time. Its minimum VMAF change was -7.147, even though all twelve one-second VMAF, PSNR-Y and SSIM means improved. A fixed quality value cannot therefore be promoted based on mean quality or the ordinary H.264 result alone.

To reproduce the tune4 q43 run, change the SVT params in the example above to `lp=1:lookahead=8:hierarchical-levels=4:tune=4`. For fractional CRF, omit the public integer `-crf` flag and use `crf=42.25` (or `crf=48.25` on the hard fixture) in the private SVT parameter string. The pinned encoder log explicitly confirmed the fractional value. This is a lab invocation, not a recommendation to paste it into the bot: the existing measured admission recognizer does not qualify the Lanczos-only/tune4/private-fractional-CRF recipe, and its HEVC10 path requires an explicit measured GOP and fully verified SDR metadata. Do not widen the recognizer or lower a cgroup safety floor from these observations.

## Safety decision

Do not extend measured headroom exceptions, LP2 automatic expansion, or optional retry qualification to this different scale-only/tune4 or tune5 commands merely because its short lab RSS is lower. Require separate longer-format validation and explicit opt-in. Keep the existing actual x265 preset and deployment unchanged.

### Optional measured worker-count variant (same safety floor)

The separate built-in `av1_railway720_vmaf_workers1` keeps the existing VMAF trial's codec, CRF, scale, audio/subtitle maps, LP1 and output worker count; only the decoder and filter worker counts are reduced together from 2/2 to 1/1. The original `av1_railway720_vmaf_trial` name and exact template remain unchanged, and edited/custom templates are not reinterpreted. The same source gate, nominal-rate ceiling, HEVC fallback, 576 MiB foreground admission, prefetch hold and optional-retry exclusion remain mandatory. Both measured pairs are recognized; mixed pairs are not.

The neutral same-source 24/60/120-second full-map experiments preserved every aligned video PTS, coded picture and decoded picture fingerprint, audio/SRT packet digests and final bytes. The combined worker change saved approximately 3–10 MiB child peak and gave roughly 0–3.5% wall-time improvement in those tests, with a separate short 30000/1001 CFR control also matching exactly. At a synthetic complete 1 GiB cgroup sample with 600 MiB available, the existing governor retains 1/1 while it clamps the original 2/2 to an unqualified 2/1 combination. This is not a lower-memory admission threshold or general AV1-vs-HEVC quality claim. Keep the default preset and deployment unchanged; opt in only after review and authentic production headroom qualification. See the neutral research record in PR #930.

Additional equal-label VFR controls (both nominal/average30/1) reproduced the original trial's default timestamp mismatch to source, not an improvement or new regression from this worker change: within each source the two worker combinations had exactly the same output timestamp digest, encoded/decoded picture payloads, auxiliary timed packet digests, and bytes. In 24-second mirrored VFR runs the candidate used about 13.8MiB less peak child RSS but median wall time was 1.3% slower; in one 60-second VFR pair wall time was 21.3% slower despite ~9.9MiB lower peak. Thus the worker variant is **optional, not an automatic throughput upgrade**; equal rate labels do not certify constant cadence, and the known FFmpeg VFR timing issue remains separate. No default switch or production claim.


### Explicit opt-in Matroska timing-preserving variant

The additional `av1_railway720_vmaf_cadence` retains the exact optional workers1 trial video/audio/subtitle recipe and 576 MiB foreground floor, adds only video-scoped `-fps_mode:v:0 passthrough -enc_time_base:v:0 demux`, and admits only the measured 1080p30 H.264 source family with raw primary Matroska millisecond timebase, both rate labels 30/1, and Matroska output. Original templates and defaults unchanged, unknown timing overrides remain unmeasured. Independent neutral 120s offset mixed-cadence input SHA `517a5fe3ab1a0b11cbfe0069e0ef4b8e197bbd05872b6575b2858a333d425cec`: canonical default 2699/3600 PTS mismatches, max34ms; scoped 0/3600, exact source end120.516s. Both same ordered video payload/pixel hash, two Opus track hashes/sample counts5,760,000 and timed SRT packets; full bytes12363896→12363895, child RSS308804→310416KiB, wall89.405→89.108s (single pair, no speed claim).

Independent 24s VFR Matroska offset source SHA `ea7f61e7432de14bc043cd90d632a658088d2fe6a7b2c85323876514895dfa56`: nominal x265 default 539/720 PTS mismatches max34ms, scoped late HEVC reference zero, identical 3,142,436 bytes and video/audio/subtitle packet+pixel fingerprints. Scoped AV1 workers2 and workers1 both 720/720 PTS exact, exact matching AV1 video payload and frame hashes, all auxiliary packets and 2,543,114 bytes; peak309148→294276KiB, wall19.441→19.086s (single pair). Neither establishes universal quality versus x265 or CFR detection. This is a separate optional timing-correctness recipe, not automatic source eligibility expansion; no deployment or preset switch.


See also: [measured adaptive-preview cadence witness and before/after chart](research/av1-adaptive-cadence-witness.md).

See also: [1080p25 independent holdout, size/speed/memory and quality comparison](research/av1-1080p25-holdout.md).

See also: [prefiltered HD adaptive preview: measured packet and PSNR equivalence](research/av1-prefiltered-preview.md).

See also: [adaptive preview early cost rejection and measured time savings](research/av1-preview-early-cost.md).

See also: [native 360p SVT and libaom comparative holdout](research/av1-native360-encoder-holdout.md).


See [measured nested CRF precedence and parameter order](research/av1-nested-crf-probe.md) for why explicit custom dictionary ordering must remain unchanged during a quality sweep.
