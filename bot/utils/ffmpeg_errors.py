"""Short actionable diagnostics, independent of retry policy."""

import re

RULES = (
    (r"moov atom not found", "Incomplete MP4. Download a complete source again."),
    (r"no space left|enospc", "Disk full. Free workspace storage before replay."),
    (r"permission denied", "Permission denied. Check workspace permissions."),
    (
        r"no such file|file not found",
        "Missing file. Restore or download the source again.",
    ),
    (
        r"supported for webm",
        "Incompatible WebM codec. Use VP8/VP9/AV1, Opus/Vorbis, and WebVTT, or switch to MKV.",
    ),
    (
        r"could not find tag|not currently supported in container|subtitle encoding",
        "Incompatible stream. Use MKV or convert text subtitles to mov_text.",
    ),
    (
        r"invalid data|corrupt|error while decoding",
        "Corrupt input. Replace the source file.",
    ),
    (
        r"unknown encoder|unsupported codec|decoder .*not found|no decoder",
        "Unsupported codec. Select an available codec or replace the source.",
    ),
    (
        r"filtergraph|no such filter|error parsing filter|failed to configure output pad",
        "Invalid filtergraph. Check filter syntax and dimensions.",
    ),
    (
        r"timeout|timed out|stall",
        "Encoding stalled. Check CPU and disk load before retrying.",
    ),
)


def diagnose(stderr, rc):
    if rc in (-9, 137):
        return "SIGKILL, possible OOM. Reduce encoder threads or resolution."
    return next(
        (
            msg
            for pattern, msg in RULES
            if re.search(pattern, str(stderr), re.IGNORECASE)
        ),
        "",
    )
