# Explicit AV1 original-display retention command

Once deployed, use `/crftest retention --offset 16` while replying to a video, or pass a quoted authorized local path. The offset is an explicit integer in seconds; the comparison is four seconds, not full length. This is a new opt-in report route, not the existing adaptive command or an automatic codec selection.

The command checks fresh high-resolution optional-probe headroom (768 MiB) before acquiring media, uses the existing authorized media acquisition and cleanup path, and then invokes the verified bounded retention window. A source/profile mismatch, low memory, timeout or incomplete metric witness never yields a pass. Existing encode/preset and queue settings are unchanged.

![Rendered report example using measured controlled sample](av1-retention-command.svg)

## Example rendered by the actual formatter

The following report was generated from the real controlled four-second C result in #1166 (not a Telegram screenshot or live Railway result):



```text
AV1 original-display retention — report only
Window: 16–20s · 120 frames
x265 Q28 720p: 474.2 KiB
AV1 P4 Q43.75 900p: 358.0 KiB (-24.50%)
Mean VMAF delta: +5.59 / +4.15
Weak frames (v0/v1): 0/0
Negative metric-window cells: 0
Full-reference banding: pass
Encode time: 9.17s / 27.48s
PASS: sample quality and size gates
Four-second evidence only; not full-video qualification. Active encoder and preset unchanged.
```

26 focused local tests passed with strict resource/thread warnings, including actual command dispatch authorization and low-memory early refusal before source acquisition. Changed-file Ruff passed.


## Original color proof is mandatory

The report compares the original display, not just encoded sample pixels. Its native selected video stream/profile must explicitly and consistently identify color range, matrix, transfer and primaries. Unknown, missing or contradictory source declarations are not inferred from resolution or replaced by encoder defaults. Such a source returns a fixed unavailable explanation immediately after the source probe, before allocating an FFV1 stage. The existing shared adaptive-scout color policy is unchanged.

![Controlled before/after original-display qualification flow](av1-retention-color-gate.svg)

An isolated regression replay of the actual decision function used a complete BT.709 fixture and 13 incomplete-source cases (four fields × missing/unknown/unspecified, plus a missing original range with known output tags). Before the change all 13 incomplete cases yielded a pass; afterward all 13 were rejected. The complete fixture still passed. An isolated execution of the actual stage function, with an instrumented media tool boundary, observed one attempted FFV1 launch before the fix and no launch after it on an unqualified source. These are controlled code-path checks, not measured production RAM or video-quality results. No RAM floor, deadline, reference or candidate recipe changed.

### Actual local media-tool replay

On a controlled silent H.264 1920×1080/30 fps source (120 frames, square pixels, all four color fields absent), the actual source probe and staging functions were replayed with FFmpeg/ffprobe 8.1.3 on two pinned local cores. The offline runner measured each child independently; it did not exercise Railway admission or collect aggregate cgroup memory.

| Measurement | Before | After |
| --- | ---: | ---: |
| Total source preparation wall time | 12.794 s | 1.872 s |
| Largest media-tool child peak RSS | 151,976 KiB | 54,308 KiB |
| Media-tool invocations | 5 | 1 |
| FFV1 stages launched | 1 | 0 |
| Result | Staged, then rejected on pixel/clock witness | Rejected on original color before staging |

This one replay avoided 85.4% of source-preparation wall time and 64.3% of the largest child RSS on that unqualified fixture. Both paths rejected the actual video; the 13 false-pass cases above are separate controlled decision fixtures. The numerical result is not a general speed claim or a production qualification.


## Explicit MP4 rational-clock report (H.264 8-bit 1080p30)

When a qualified original has native rational timestamps that are not representable in the MKV sample's millisecond time base, use `/crftest retention --offset 16 --container mp4 --metric-workers 1 --reference q26-la14` on a reply or authorized local source. This opt-in route is initially qualified only for H.264 8-bit 30fps, square pixels and complete native color declarations. It compares MP4-to-MP4 file bytes **and** all selected video-packet bytes, proves exact integer-PTS rational clocks, and applies the same strict quality conditions. Default MKV reports, production presets, and RAM/deadline floors are unchanged. See [actual rational-clock compatibility proof](av1-retention-native-mp4-clock.md).

For a native 1080p24 HEVC 10-bit source, the separately measured exact MP4-clock path is available explicitly with `--container mp4 --fps 24 --source-profile hevc10`. Native 10-bit pixels and all rational 24fps timestamps must be independently witnessed; no automatic source/profile selection. [HEVC10/24fps measured compatibility and strict result](av1-retention-native-mp4-hevc10-24fps.md).

Native 1080p25 H.264 8-bit can explicitly request `--container mp4 --fps 25`. Unlike 30fps, its clock is already exact in MKV; the benefit is the additional paired complete packet-size gate in the selected MP4 report. The controlled Q40 comparison passed one flat-art window, rejected a different flat-art holdout for local banding, and safely timed out on a textured window. [Measured 25fps results](av1-retention-native-mp4-h264-25fps.md).


For the native H.264 8-bit 1080p25 MP4 route only, explicitly selecting `--candidate q38.5 --container mp4 --fps 25 --reference q26-la14` is supported. The complete identity is required; Q38.5 with different frame rate, container, source or reference is refused before acquisition. See [measured quality-margin report](av1-retention-native-mp4-h264-25fps-q385.md). No automatic activation.
