# Executable original-display AV1 retention window (report-only)

![Measured full window results](av1-original-display-window.svg)

The new internal asynchronous report runner combines #1163's strict
original-display comparison and #1164's verified, cancellable pixel-exact
stage. It runs only when called explicitly; normal encoding and the default
preview are unchanged. It uses the measured x265 Q28/LA12 720p reference
and SVT-AV1 P4 Q43.75 900p LumaBias10 candidate. It never chooses or enables
a codec.

## Real end-to-end local verification

Pinned FFmpeg 8.1.3 and SVT-AV1 4.3, neutral 1080p H.264 source windows;
both 120-frame windows independently verified by FFmpeg plus FFprobe.
The previous proof results were reproduced **exactly** (entire parsed
decision report and encoded output byte counts) by the new runner:

| Window | x265 720p | AV1 900p | bytes | VMAF v0 / v1 delta | weak frames / negative local windows / FR CAMBI | full subprocess time |
|---|---:|---:|---:|---:|---|---:|
| C, nominal neutral pan at 16 s | 485,559 B | 366,577 B | −24.504% | +5.594 / +4.155 | 0 / 0 / 0 | 102.655 s |
| B, independent BT.709 at 24 s | 789,657 B | 710,874 B | −9.977% | +7.674 / +5.614 | 0 / 0 / 0 | 146.706 s |

The candidate retains 56.25% more display pixels (1600×900 versus
1280×720). Reference/candidate encode wall times were 9.167/27.476 s
(C) and 13.957/51.001 s (B); slower quality-first preview is an explicit
tradeoff. Both contexts cleaned their scratch directory and released the
media slot. No actual private media was used.

The local harness executed the real media tools and applied the
same low-memory command rewrite (AST-identical to current
`build_low_memory_command`); it isolated the Railway-specific live memory
watcher rather than simulating Railway performance. The unchanged runtime
guard path and requested floors were tested independently. This is
four-second source-specific report evidence, not a whole-video or
global production qualification.

## Guardrails

- Explicit local source window, verified stage identity, source and all
  output PTS, exact source/stage pixels, expected encoder profiles and
  color preservation. Independently checked artifact identities before
  and after metrics; output cap 32 MiB per disposable sample.
- Existing optional probe admission and watched FFmpeg floor remain
  768 MiB (or stricter if the admission result requires it); bounded
  FFprobe witnesses retain 320 MiB. Four distinctly named metric files are
  read through the 1 MiB bounded reader. Full context deadline 210 s.
- The first real SVT run showed standard encoder info printed to stderr
  under `-v error`. The runner follows the existing encoder behavior:
  require process success, `-xerror`, verified codec/geometry/timestamps,
  and full decode metrics; never treat informational stderr as an encoding
  failure or waive strict stderr on the metric processes.
- Any invalid/mutated/incomplete witness or resource admission refusal
  produces no qualification. Size regression or a single weak frame rejects
  even if global quality improves. 47 focused strict tests passed
  (11 runner and 36 staging), plus changed-file Ruff.

No command or runtime default was wired in this change. A future explicit
command integration must present the report as limited evidence and keep
normal encoding untouched.
