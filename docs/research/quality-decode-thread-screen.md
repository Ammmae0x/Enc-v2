# UHD quality-check decode screening

## Production incident and diagnostic change

A Jan 1 Railway run completed encoding and delivery, but the optional QA stage at 19:58:14 UTC emitted an empty `TimeoutError` and cancellation traceback. The retained artifact was not rejected. The existing 20 s per-window and 60 s total deadlines remain unchanged; an incomplete comparison must not score or trigger an automatic quality decision. The new exception reports the number of distinct completed/planned windows and window vs total deadline, omitting arbitrary subprocess error text. External cancellation still propagates. A completed previous score is not overwritten if a later candidate comparison times out.

## Neutral synthetic experiment (not production evidence)

Local FFmpeg 7.1.6, two-core CPU affinity (`taskset -c 0,1`), synthetic 3840×2160 60 fps H.264 source (7 s), independently encoded 720p H.264 output. Metrics execute the same 5 s paired comparison at t=1, 12 fps, 480×270, bilinear scale and single filter/output decoder thread. Only *source* decoder threads differ. Four interleaved runs, isolated subprocess peak RSS (not aggregate Railway cgroup), no audio. Timing is wall elapsed time, not encoder speed.

| Source decode threads | Elapsed (s), runs | Mean seconds | Largest child RSS (KiB) | SSIM | PSNR dB |
|---|---|---:|---:|---:|---:|
| 1 | 7.3633, 6.7692 | 7.06625 | 123548 | 0.996724 | 49.280789 |
| 2 | 5.6613, 5.2268 | 5.44405 | 165180 | 0.996724 | 49.280789 |

22.96% lower elapsed time with two decode threads, at a cost of 40.66 MiB additional observed maximum child RSS. An additional, separately executed stats-file replay had identical raw per-frame output hashes at 60 frames for both settings:

- SSIM: `033869689b584ba3a8d1ecb8ba60ee41b38e498998195451fe2f0e5d89547d7c`
- PSNR: `30ffb7d062e8803cbd81a061da99c96b78673000db7faca12ca0035bcbb8370e`

![UHD quality probe screen, measured child process tradeoff](quality-decode-thread-screen.svg)

**Decision: no decoder thread change in production.** This is one authored fixture on a different FFmpeg build, not real-source coverage, not a proof that the 20 s deadline is met on Railway, and not proof of 1 GB cgroup safety. The same quality samples remain unchanged. Validate pinned FFmpeg on multiple UHD H.264, HEVC and AV1 sources, including long GOP and HDR, with full-stack cgroup memory before proposing bounded adaptive admission.

## Reproduce

Generate inputs (no external assets):

```sh
ffmpeg -nostdin -v error -f lavfi -i 'testsrc2=size=3840x2160:rate=60' -t 7 -c:v libx264 -preset ultrafast -threads 4 -g 120 -crf 23 -pix_fmt yuv420p -y source.mp4
ffmpeg -nostdin -v error -threads 2 -i source.mp4 -an -vf 'scale=1280:720:flags=lanczos' -c:v libx264 -preset veryfast -threads 3 -crf 25 -y out.mp4
```

For each source decoder thread setting `n=1,2,1,2` (fresh FFmpeg process; measure wall time and child peak RSS with `resource.getrusage(RUSAGE_CHILDREN)` in a fresh Python wrapper):

```sh
taskset -c 0,1 ffmpeg -nostdin -hide_banner -nostats -threads "$n" -filter_threads 1 -filter_complex_threads 1 -ss 1 -t 5 -i source.mp4 -ss 1 -t 5 -threads 1 -i out.mp4 -filter_complex '[0:V:0]setpts=PTS-STARTPTS,fps=12,scale=480:270:flags=bilinear,setsar=1,format=yuv420p,split[a][b];[1:V:0]setpts=PTS-STARTPTS,fps=12,scale=480:270:flags=bilinear,setsar=1,format=yuv420p,split[c][d];[a][c]ssim=shortest=1[s];[b][d]psnr=shortest=1[p]' -map '[s]' -map '[p]' -an -f null -
```

Repeat with `ssim=shortest=1:stats_file=ssim.txt` and `psnr=shortest=1:stats_file=psnr.txt` for independent per-frame text hashes. Do not conflate these timing and stats-file replays. Use temporary files and remove them afterward.
