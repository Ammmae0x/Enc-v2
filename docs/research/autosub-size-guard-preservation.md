# Preserve generated subtitles during size-guard substitution

A generated English subtitle is appended to the FFmpeg command directly and not necessarily represented by `ctx.mux_args`. A source-only substitution can discard that track or a burned-in result after the job has succeeded. The existing uploaded-subtitle exception did not cover Auto-Sub.

![Actual FFmpeg and ffprobe reproduction with policy comparison](autosub-size-guard-preservation.svg)

## Local reproduction (neutral fixture)

An original four-second video has video/audio only (59,933 bytes). The existing exact Auto-Sub mux builder inserted a supplied test English cue at 0.500–1.500s. The encoded file was 1,049,686 bytes and ffprobe confirmed title `Auto-Sub (EN)`, language `eng`, and subrip. The cue was independently extracted.

The open feature PR #1133 (1c611baac4c86494beb439886118280cd58df055) allowed the smaller-remux guard to replace that artifact with a 59,941-byte source-only remux; ffprobe confirmed **no subtitle track**. This is an isolated reproduction, not a production incident. The current main branch lacks that remux path, but its actual `upload_original` size-policy selection also returned the original without checking the planned Auto-Sub.

## Fix on main

Reuse the uploaded-subtitle warn exception for a live Auto-Sub note or a saved soft/hard attempt with status `planned` (including resumed jobs). Keep the existing size warning, preserve the encoded artifact, and do not change the configured policy, codec parameters or skip cases. Eleven local helper/policy cases cover web subtitle, live generated notes, resumed plans, skipped/error/invalid metadata and ordinary original substitution. Integration cases exercise the final upload path; full CI is required.

The unmerged user-owned #1133 remains untouched. When integrating that separate feature, its new `prefer_smaller_remux` guard must also honor the same predicate before allowing a source-only remux.

[Raw reproduction metadata](autosub-size-guard-preservation.json). No private video or audio; the generated text cue was a supplied test fixture rather than a speech-recognition benchmark.
