# Why the configured AV1 preset can run HEVC

The live Overview previously showed a configured AV1 trial preset and an actual `libx265` encode. The worker logs confirmed that the source was not qualified for the measured SVT trial. That is an intentional safety fallback, not a failed encode or a change to the configured preset.

![Illustrative before/after Overview cards showing an actual HEVC fallback and incomplete scan coverage](assets/dashboard-av1-fallback-reason.svg)

*Redacted explanatory mock-up, not a live screenshot. “Frame rate outside measured scope” is an example from a regression case; it is not a diagnosis of the observed production source.*

- Only the running matching encoder attempt's fixed decision labels are exposed. A configured preset alone cannot produce a fallback badge. Unknown reasons are displayed generically.
- Distinguish an initial source rejection, a resolution ladder, and a late recipe rejection. The established encoder admission and fallback commands are untouched.
- An incomplete thorough classification with zero successfully scored frames now explicitly shows **0/16 frames**. It is not a negative classification, and the dashboard does not invent successful scores.

Verification: the existing Overview rendering harness exercises transitions between HEVC, AV1, and unknown codecs, stale/invalid reasons, and incomplete scan counters. Python regression cases cover attempt ownership, source selection, label allowlisting and valid coverage bounds. No preset, worker concurrency, admission floor or deployment is changed by this patch.
