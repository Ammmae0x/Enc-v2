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
