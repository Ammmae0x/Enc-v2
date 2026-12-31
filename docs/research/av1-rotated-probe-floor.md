# AV1 optional probe — coded vs display orientation

![Controlled parsed rotation and memory-floor evidence](av1-rotated-probe-floor.svg)

MediaProfile's real FFprobe parser stores **display-oriented** width/height: it swaps coded axes at ±90°/270°. The selected raw stream still stores coded width/height. The selected-source consistency guard introduced for optional retries/probes compared these different coordinate systems, falsely rejecting legitimate phone-style rotated input.

Normalize the raw dimension expectation using a known quarter-turn before checking explicit contradictions. The default orthogonal FFmpeg autorotation is compatible with the existing display-dimension estimate. Arbitrary nonorthogonal rotations and explicit display overrides are unverified and skip optional probes/retries rather than estimating the wrong output geometry. Explicit autorotation overrides on rotated inputs are also skipped. No foreground encode geometry or codec is changed.

## Actual parser/floor fixture

Pass synthetic FFprobe payloads through the actual MediaProfile parser and actual AV1 floor recognizer. At ±90°, the parser reports 1080×1920 display dimensions and retains 1920×1080 raw coded dimensions. Before: both falsely rejected. After: both return 512 MiB for the existing 720p downscale. Matching default 180° remains 512 MiB; a true dimension contradiction still rejects. Arbitrary 45° and explicit rotation override previously returned a floor but now reject as unverified; disabling autorotation on rotated input remains rejected. The prior six inconsistent-input and four matching/unknown controls remain unchanged. New tests include ±90/270°, arbitrary rotation, scoped autorotation overrides, and 180°/unrotated controls.

Measured **policy decisions** on real extracted parser/floor functions, not FFmpeg process RSS or a production OOM. Optional paths only; no deployment.
