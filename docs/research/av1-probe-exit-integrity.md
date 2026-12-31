# Output integrity: reject JSON from a known failed ffprobe

![Actual controlled uncached probe comparison](av1-probe-exit-integrity.svg)

The comprehensive MediaProfile probe decoded JSON without checking the actual process status. A nonzero ffprobe exit could therefore return plausible streams and duration, which downstream AV1 output checks might accept and the profile cache could retain.

Known nonzero process status now fails before parsing JSON. Strict callers receive a fixed exit-status error; nonstrict callers receive the existing empty profile and do not cache partial metadata. Valid exit-zero behavior and the existing AV1 decoder-diagnostic checks remain unchanged. The actual subprocess wrapper returns a Process whose returncode is populated after completion.

Controlled actual uncached-path comparison with identical injected JSON and return code: AV1 exit 1, AV1 exit −9, H.264 exit 1 all previously returned metadata in both modes; now strict rejects and nonstrict returns empty. AV1 exit-zero control still returns metadata. Additional regression tests ensure failed partial metadata cannot poison the profile cache and a later successful probe is performed. No private stderr is attached to the new failure reason.

No claim of a live failed job or any production deployment.
