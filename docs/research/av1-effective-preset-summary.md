# Display the effective AV1 CRF in preset summaries

![Illustrative preset summary before/after](../images/av1-effective-preset-summary.svg)

The [measured nested SVT CRF precedence](av1-nested-crf-probe.md)
demonstrates that an explicit CRF inside `-svtav1-params` controls
the output even when a different wrapper `-crf` appears.

A saved preset such as
`-c:v libsvtav1 -preset 9 -crf 28 -svtav1-params lp=1:crf=33.5:aq-mode=1`
previously displayed the wrong quality in the short preset summary.

Actual local function output after correction:

| Template quality configuration | Summary |
|---|---|
| wrapper28 + nested33.5 | libsvtav1 \| crf=33.5 \| 9 |
| nested42.25 only | libsvtav1 \| crf=42.25 \| 9 |
| wrapper38, no nested CRF | libsvtav1 \| crf=38 \| 9 |
| duplicate or malformed nested CRF | libsvtav1 \| crf=unverified \| 9 |

Reuse the same conservative nested quality parser as CRF tests.
Non-SVT and wrapper-only presets retain their existing behavior.
This is a display correction only; no preset data, active encoder,
runtime policy or deployment is changed. The illustration is a
code-derived view of the actual tested summary, not a live screenshot.
