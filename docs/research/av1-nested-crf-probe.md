# SVT nested CRF: preserve effective rate control and dictionary order

![Measured nested CRF override and AQ order](../images/av1-nested-crf-probe.svg)

A custom AV1 template can specify a fractional CRF in
`-svtav1-params`. The SVT dictionary value can override the
separate FFmpeg integer `-crf` option. Previously, a CRF test or
target-size probe could change the latter while the nested value
stayed fixed. That is not a valid two-point size model.

## Reproduced actual encoder behavior

Pinned FFmpeg 8.1 / SVT 4.3, native neutral HEVC10 720p24 sample
from the 45s fixture at offset6s, same filter and encoder settings
(P9, tune4, 4s sample, 96 packets). The dictionary contains
`crf=33.5:aq-mode=1` in the old examples.

| Variant | Requested quality | Actual logged CRF | Actual AQ | Video-only sample bytes |
|---|---:|---:|---:|---:|
| old wrapper-only | 28 | 33.50 | 1 | 788262 |
| old wrapper-only | 38 | 33.50 | 1 | 788262 |
| rewrite nested | 28 | 28.00 | 1 | 1147362 |
| rewrite nested | 38 | 38.00 | 1 | 574415 |
| direct nested control | 33.5 | 33.50 | 1 | 788262 |

Both original outputs and the direct nested control have the same
packet signature SHA-256
`bfc2337f198b72a148fc775661f680c2b2f63c4e8e7bdda35a588cd07b17a541`.
The two corrected sweeps produce distinct 96-packet signatures:
`238ac85453dcaee0dbd09c4f04c57dc08579a76f46fda88a53569959d387453e`,
`80140ead7a0b63863cfc9ab1d7ff9ff91d3885215a30ffb58f6212110755e006`.
This is a measured repro of the previous flat probe, not a
quality guarantee or automatic codec selection.

Another independent neutral mixed-motion HEVC10 source, offset9s,
shows that SVT option order matters. With both CRF33.5 and AQ1 requested:
- `aq-mode=1:crf=33.5` logged **AQ2**, variance boost strength3,
  966766 bytes.
- `crf=33.5:aq-mode=1` logged **AQ1**, variance boost disabled,
  780910 bytes.

The exact same numeric CRF did not imply the same configuration or
packets. Accordingly, do not normalize/reorder arbitrary SVT
dictionaries. A quality override updates the existing nested CRF in
place, leaving other options and ordering intact.

## Runtime scope

- Recognize the effective nested numeric CRF for selected
  `/crftest` defaults and adaptive CRF prechecks. Preserve
  fractional nested values, not a stale wrapper value.
- In the CRF test and target-size probe, update the actual nested
  quality field at each point. Avoid adding a redundant wrapper flag.
- When an explicit selected-template or argv quality change is
  requested, update the nested field in place; preserve an existing
  wrapper and all other settings (the nested field remains authoritative).
- Ambiguous duplicate/noncanonical or invalid nested quality cannot be
  automatically measured or nudged. Normal wrapper-only SVT and other
  codec behavior is unchanged. Existing memory/deadline safeguards
  remain. No preset defaults or active production changes.

The raw encoder configuration is evidence of effective semantics, not
just the requested command text. Existing confirmed results are not
silently reclassified by this fix.
