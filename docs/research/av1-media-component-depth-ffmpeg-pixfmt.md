# MediaProfile — accurate FFmpeg component depth

![Actual FFmpeg pixel format catalog and parser comparison](av1-media-component-depth-ffmpeg-pixfmt.svg)

Missing raw sample-depth metadata is common. The previous parser only recognized 10- and 12-bit patterns, so known 9-, 14-, 16-, 32-bit and packed high-precision pixel formats could be incorrectly described as 8-bit. That can make a measured 8-bit codec path look applicable even though its decoder layout is different.

The parser now recognizes explicit standard planar/semi-planar depth suffixes and packed format component depths (e.g. RGB48 is 16 bits per channel, not 48). Existing explicit positive bits_per_raw_sample remains authoritative, missing format remains unknown (0), conventional 8-bit and Bayer classification remain unchanged.

## Reproducible local evidence

Pinned FFmpeg 8.1.3 -pix_fmts enumerates known formats and each component's depth. For every listed format, feed a neutral synthetic FFprobe stream with pix_fmt but no explicit raw sample depth through the **actual extracted MediaProfile parser**; compare inferred depth to the maximum documented component depth. Of 176 formats with component depth >8, before 68 matched (108 incorrect), after 176 match. For the 75 listed formats with component depth 1–8, there are zero false high-precision results after. This is format metadata inference evidence, not a full-file decode test, a performance win or a new codec qualification. The previous 8-bit fallback remains for low-depth packed formats; the comparison only claims correct identification of high-precision formats and no false high labels.

[Exact pinned FFmpeg catalog parser fixture rows](av1-media-component-depth-ffmpeg-pixfmt.jsonl). Regression tests cover 9/10/12/14/16/32-bit, packed formats, lower/unknown precision and explicit raw depth precedence. No preset, codec or deployment changes.
