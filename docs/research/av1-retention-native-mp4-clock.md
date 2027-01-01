# Explicit native rational-clock MP4 retention

This initial exact-clock compatibility proof covers native H.264 8-bit 1080p30. A separately qualified [native HEVC10 24fps MP4 report](av1-retention-native-mp4-hevc10-24fps.md) now uses the same explicit route. The [native H.264 25fps MP4 report](av1-retention-native-mp4-h264-25fps.md) adds the same packet gate with an already-MKV-exact cadence. This is a source-clock compatibility improvement, **not** activation of AV1. The default MKV sample path continues unchanged. The exact native timeline, source and stage pixel hashes, color tags, output geometry, file bytes and video-packet bytes all have to qualify; no guessed color tags or rounded clock comparison.

`/crftest retention --offset 16 --container mp4 --metric-workers 1 --reference q26-la14`

![Measured native-clock compatibility and strict result](av1-retention-native-mp4-clock.svg)

## Compatibility defect and verified replacement

A controlled silent H.264 fixture at 1920×1080 / 30fps with square pixels, explicit TV/BT.709 color tags, native MP4 time base 1/90000 and 120 frames could not pass the original MKV stage's exact clocks. The existing path decoded and staged the source, then safely refused `Original and retention stage differ` after 5 media tools (17.510 s, largest child 152,308 KiB). The source's rational native clock 1/30 s cannot be represented exactly by the default MKV millisecond timestamp units. Decimal display timestamps alone cannot establish an exact rational match either.

The alternate FFV1 MP4 stage uses a 90,000 Hz track time base, original native pixels, no filter, explicit original color witness, and exact `best_effort_timestamp × time_base` rational values. Actual source and stage matched all 120 native decoded SHA-256 hashes and rational times, not a tolerance-based comparison. Both encoded HEVC 720p and AV1 900p MP4 samples also preserve the complete native colors and exact 120-frame display timeline. For the separate MKV/MP4 controlled renderings of the same content, the four role pairs (source, FFV1 stage, x265 ref, AV1 candidate) each matched all 120 decoded pixel hashes and all 120 compressed video-packet hashes/sizes; 480/480 frames and 480/480 packets. Differences are container clock/overhead in this measured example.

| Observable | Existing MKV sample | Exact MP4 sample |
| --- | --- | --- |
| Native MP4 source clock proof | stage rejected after 5 tools | exact rational source/stage/output proof |
| Reference file bytes | 756,890 | 757,675 |
| Candidate file bytes | 401,288 | 401,230 |
| Reference video packet bytes | 752,954 | 752,954 |
| Candidate video packet bytes | 399,887 | 399,887 |

The MKV columns are the separately witnessed rounded-clock source/render comparison of identical encoded contents, not an assertion that the native MP4 source passed the existing stage. Both containers' paired quality fields exactly match in the independent metric replay. AV1 Q43.75 remains **rejected** despite a ~47% file/payload saving: VMAF +2.881707/+1.728657, four negative SSIM windows, one weak V1 frame (−2.044109), positive FR CAMBI windows [0,3], worst +0.1327348. Same exact rejection after integration, not a newly accepted preset.

## Integrated local report

The actual patched report helper, with an instrumented local media runner, completed all sources, encoded outputs, packet probes and four paired metric calls in **188.039 s** of its unchanged 210 s total scope. Stage 60 s, encode 40/80 s, one-worker metric timeout 55 s and metric/encode floor 768 MiB; exact clock and packet-only ffprobe tools use the existing 320 MiB floor/12 s bound. Largest measured child 388,584 KiB (not aggregate Railway RAM); private work area and media semaphore released. Seven detailed quality decision fields exactly match the prior independent MP4 replay. Source recipe and packet equivalence are controlled silent synthetic experiments, not natural footage or a production admission.

```text
AV1 original-display retention — report only
Window: 0–4s · 120 frames · 30fps
Native source: H264 / yuv420p
Sample container: MP4 · exact rational clock
x265 Q26/LA14 720p: 739.9 KiB
AV1 P4 Q43.75 900p: 391.8 KiB (-47.04%)
Video packet bytes: 752954 → 399887
VMAF workers: 1
Mean VMAF delta: +2.88 / +1.73
Weak frames (v0/v1): 0/1
Negative metric-window cells: 4
Full-reference banding: reject
Rejected gates: weak frames, SSIM, FR CAMBI
REJECT: sample did not pass every gate
```

[Exact native-clock, payload, quality and integrated local report JSON](av1-retention-native-mp4-clock.json).

### Additional real-tool safety checks

- Four-second stage-only compatibility check on the previously verified silent [NASA/STScI Helix observatory comparison](https://science.nasa.gov/asset/webb/observatory-comparison-hubble-spitzer-webb/): all 120 native pixel hashes and exact rational timestamps matched; stage 56,676,522 bytes in 32.799 s, within the 60 s source-stage bound. This is a stage compatibility check, not new AV1 tuning or a quality pass.
- Remuxed controlled source with a 90-degree display matrix: exact route refused before FFV1, after one ffprobe (1.856 s) with a fixed original-source proof explanation.
- A native 8-second repeated controlled fixture at offset 4 s verified the source/stage/output sample clocks and packet probes. Its one-worker full trial then reached the unchanged overall deadline during the fourth metric call (210.261 s including cleanup). It correctly returned incomplete/timeout, never a partial PASS; the temporary workspace and semaphore were released. No extension of the total deadline. The same nonzero offset, with default two metric workers, then completed in **164.530 s**, all four metrics under 35 s, exact same seven quality fields, file and packet sizes as the completed offset-zero proof (strict REJECT). Its largest measured child peak was 544,324 KiB. This is a time/memory tradeoff measured locally, not a throughput or Railway aggregate memory guarantee.

The new route accepts only the explicitly qualified native MOV/MP4-family clock/codec profile. Display matrices (including rotation/scale/reflection metadata) are not yet measured or supported in this narrow route, and are rejected before allocating the stage. The new route does not support unmeasured cadence/profile combinations; unsupported or malformed clocks, output colors, packets, incomplete stats or timeout remain fail-closed. The decoder and encoder commands use the existing local-file bounds and watched runner; no automatic runtime codec selection or production setting change. Full CI is required.
