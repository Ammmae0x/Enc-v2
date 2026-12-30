# AV1-aware Visual Preset Composer

![Illustrative visual composer before/after, based on tested controls](../images/studio-av1-quality-controls.svg)

The composer previously used a single H.26x-oriented CRF range
14–36 and its default 24 even after selecting SVT-AV1. It therefore
could not create a CRF38 or higher AV1 draft, despite the native
software range 0–63, and had no direct P9/P10 speed control.
The generic medium label mapped to SVT P6.

The Visual Preset Composer is a **local draft**, not an automatic
preset activation. On first selecting AV1:
- show CRF 0–63 and start at CRF38;
- add numeric AV1 P9/P10 options, starting at P9;
- retain the existing fast/medium/slow mappings (8/6/4);
- explain that this is a starting point and that CRF across codecs
  is not a quality equivalence.

H.264/HEVC retain their existing 14–36 composer range. Each codec
group remembers its preceding local draft CRF; AV1-specific numeric
speed never leaks into H.26x. Switching codecs or changing quality
does not call the filter planner, activate a preset, save or deploy.

The existing Node regression now also proves the AV1 draft can select
CRF57/P10, switch to H.264/HEVC and recover the previous range/value,
then return to the remembered AV1 draft. It checks the generated command,
including the exact numeric preset, and no additional planner requests.
Existing stale response, close, planner error/retry, and template
copy tests remain. The illustration is based on this verified UI
component, not a live Railway screenshot or an encoding recommendation.
