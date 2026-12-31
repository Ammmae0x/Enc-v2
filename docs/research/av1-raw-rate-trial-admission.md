# AV1 trial: cross-check selected raw stream cadence

![Actual controlled policy comparison](av1-raw-rate-trial-admission.svg)

The opt-in trial previously considered flattened source FPS and nominal rate only. A source profile with flattened 30 fps and explicitly conflicting selected raw video rates could still be admitted (including the narrower Matroska cadence trial).

The measured scope is unchanged: reject positive selected nominal rates above 30, or positive reported average rates outside 29.9–30, from either flattened or selected raw stream metadata. The exact integer-30 cadence variant also rejects an explicitly conflicting raw rate. The ordinary and low-worker trials retain existing fractional 29.97 behavior; absent optional raw metadata retains existing compatibility. No new source family, smaller headroom floor or preset change.

Controlled before/after execution of the actual policy functions, using the same injected profile and template:

| Selected raw rates (flat 30/1) | Before ordinary / cadence | After ordinary / cadence |
|---|---|---|
| Nominal 60/1, avg 30/1 | admit / admit | reject / reject |
| Nominal 30001/1000 | admit / admit | reject / reject |
| Nominal 30/1, avg 60/1 | admit / admit | reject / reject |
| Both 30000/1001 | admit / admit | admit / reject |
| Both 30/1 | admit / admit | admit / admit |
| Optional raw rates absent | admit / admit | admit / admit |

Additional regression tests cover raw average 24/1, invalid optional rates in the exact cadence variant, flattened positive average conflicts, and fixed rejection diagnostics. The raw nominal evidence also informs the existing research class. Controlled tests do not establish that the conflicting metadata occurs in any actual queued video.

No runtime deployment or active settings change.
