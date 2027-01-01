# Bounded original-pixel stage for AV1 resolution retention

![Measured original-pixel stage and rejection controls](av1-original-pixel-stage.svg)

This internal, report-only stage context prepares a disposable **unfiltered** 1920×1080 H.264 8-bit, square-pixel, integer-30 fps window for the original-display resolution proof introduced in #1163. The current production codec, preset and queue are unchanged.

## Verified local evidence

Pinned FFmpeg 8.1.3, neutral 90-second pan fixture C, four seconds starting at 16 s, two local lab cores. This is not private media or Railway cgroup telemetry.

| Operation | Measured result | Bound |
|---|---:|---:|
| FFV1 stage | 36,385,217 bytes (34.70 MiB) | 160 MiB |
| Original framehash | 13,662 bytes | 32 KiB |
| Stage framehash | 13,662 bytes | 32 KiB |
| Independently matched original and stage | 120 SHA-256 pixels + 120 exact decoded PTS | exactly 120 |
| Deliberate 121-frame FFV1 stage | 121 actual hash rows; rejected | exactly 120 |

Final direct resource sample: stage 3.938 s / 159,376 KiB peak child RSS, original hash 2.325 s / 111,012 KiB, stage hash 3.046 s / 81,376 KiB. The entire new context was also exercised with real local FFmpeg **and FFprobe** using a local subprocess harness: 2.083 + 3.374 + 4.108 + 3.164 + 3.435 = 16.164 s measured subprocess wall time; exact paired pixel/PTS witnesses; no remaining scratch files; semaphore released. The combined pixel SHA-256 `ece94f8a01cc8233ce4f5ea242b50f7ce174a6e9558c8e4347c3af3a06872192` and stage size match the previously qualified C proof.

## Safety and lifecycle

- Native raw-frame SHA-256 is produced independently for source and lossless stage, with strict 8-bit 4:2:0 frame size, 1080p square-pixel geometry and 30 fps clock. Witness commands deliberately do **not** stop at 120 frames: an extra source frame within the window or appended stage frame must fail.
- Each original/stage hash seek uses file-only protocol, no overwrites, bounded output, and no rescaling. FFV1 stage uses an output byte cap and a post-write stat check.
- The context treats geometry/color conflicts, source/stage identity change and any pixel or PTS discrepancy as failures; no incomplete proof is yielded. It owns a disposable directory and the existing optional media semaphore, with 60-second staging and 210-second total deadlines. Cancellation closes the directory and releases the slot.
- Each FFmpeg step calls the existing watched probe with the conservative **768 MiB floor**. The two independent FFprobe witnesses retain the existing 320 MiB probe floor. This floor is not a claim that a 1 GiB Railway replica has that much headroom. The real subprocess lab replaced the watcher with a controlled local harness; the floor, cancellation/oversize rejection and lifecycle were verified independently by 36 strict unit tests and changed-file CI Ruff checks.
- This is a building block for a future explicitly selected, bounded report-only original-display 900p scout. It does not run from the normal encode or current preview path; do not select/activate AV1 based on stage success.

