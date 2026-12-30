# Output encoder scope for AV1 quality decisions

![Measured parser before/after for explicit input decoder](../images/av1-output-codec-quality-scope.svg)

FFmpeg options before `-i` can select an input decoder, which is
not the output encoder. A complete user template may have both:

```sh
ffmpeg -c:v hevc -threads:v 1 -i "{}" -c:v libsvtav1 -preset 9 -crf 28 \
  -svtav1-params lp=1:lookahead=8:crf=33.5:aq-mode=1 "{}"
```

The earlier target-size parser selected the first matching codec
option even when it was a decoder. The explicit quality-update
builder also used the first codec for its nested SVT logic. Actual
isolated execution of the old and corrected parser functions produced:

| Decision | Before | After |
|---|---|---|
| Codec | hevc (input decoder) | libsvtav1 (output) |
| Size probe points | CRF22 / 28 | CRF28 / 38 |
| Allowed probe bounds | 14 / 38 | 18 / 52 |
| Current effective quality read | wrapper28 | nested33.5 |
| Explicit CRF38 update | nested still33.5 | nested38 |
| Input decoder args | unchanged | unchanged |

This is a parser witness, not a measured encoder speed claim.
[nested CRF precedence](av1-nested-crf-probe.md) independently
reproduces why changing only the shadowed wrapper is incorrect.

Use the already-established output codec detector for target-size
quality and template decisions. Scope numeric quality access and
rewrites to output arguments; preserve decoder-thread ceilings.
When a final generic `-c copy` overrides the earlier video codec,
the probe settings now describe the actual copy output rather than
the earlier explicit encoder. Tests cover input decoders, output
stream aliases, nested fractional CRF, final copy overrides, and
output-only probe argument lists. Existing memory policy, active
preset, encoder defaults and deployment are unchanged.
