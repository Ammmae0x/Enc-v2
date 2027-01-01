# Circuit admission deferral is not a failed transfer

![Circuit-only versus real transfer retry](host-admission-no-attempt.svg)

A source job can be selected just before a host circuit opens, or while a
different half-open probe holds admission. The circuit breaker may then deny
every source/mirror candidate **without invoking the media operation**.
The existing generic TimeoutError went through failed-download processing,
including the real transfer retry budget. With `MAX_JOB_RETRIES=2` a job
already carrying one real attempt could be retired solely because of a
subsequent admission denial. We reproduced that outcome directly against
the exact prior `defer_retry` blob
`1b60659cea9045538d7a50476b46f8d7900be448`.

This change distinguishes an internal `HostCoolingDownError` from a genuine
transfer exception, even when a remote error has exactly the same text.
The downloader sets a scoped flag only for that typed exception. The
worker skips false failure notices, persists the usual queue retry metadata
under the existing locks, preserves the number of actual attempts, and waits
for the actual host cooldown (at least three seconds for a zero-cooldown
half-open race). A genuine error still follows the existing retry-budget
and failed-job path. No auth challenge, mirror validation, source
restriction or security guard is bypassed.

## Controlled regression verification

| Case | Previous | New |
|---|---|---|
| One actual attempt + admission denial | retry refused | retained, attempts still 1 |
| No actual attempts + admission denial | consumes one attempt | retained, attempts still 0 |
| Open circuit with 75 seconds remaining | job delay counted as attempt | 75-second deferral without consuming attempt |
| Half-open probe holds admission, 0 seconds open | may consume final attempt | 3-second bounded wait, attempts unchanged |
| Actual `TimeoutError("Media host cooling down")` | real failure | still real failure |
| Ordinary real failure after one attempt | retry refused | retry refused |

12 focused unit tests cover the typed exception, actual downloader entry
point, cooldown/no-cooldown retry budget and real-failure controls; strict
resource/thread warnings and changed-file CI Ruff checks passed. The
actual production incident was logged on an earlier deployed revision;
this is a preventive fix for the remaining race on main, not a claim
that production has been paused, deployed, or that past jobs are restored.
No private job data was included.

