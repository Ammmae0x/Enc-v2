"""Output metadata edits and bounded chapter generation for FFmpeg argv."""

import math
import re
from pathlib import Path

from bot.utils.media_naming import sanitize_title_stem
from bot.utils.preprocess_studio import render_ffmetadata_chapters

_JUNK_KEYS = {
    "comment", "description", "synopsis", "long_description", "purl",
    "url", "website", "trackers", "tracker", "release_group", "group",
}
_SPAM = re.compile(
    r"(?:https?://|ftp://|magnet:|www\.|\bt\.me/|\bdiscord\.gg/|"
    r"\b(?:uploaded|encoded|released|distributed)\s+by\b)", re.I,
)
_TITLE_SPAM = re.compile(r"(?:https?://|ftp://|magnet:|www\.|\bt\.me/|\bdiscord\.gg/)\S+", re.I)


def _spam_tags(tags):
    return {
        key for key, value in (tags or {}).items()
        if re.fullmatch(r"[\w .-]{1,80}", key)
        and (key.lower() in _JUNK_KEYS or _SPAM.search(str(value)))
    }


def metadata_args(profile, name):
    tags = (profile.get("format") or {}).get("tags")
    stream_keys = set().union(*(_spam_tags(s.get("tags")) for s in profile.get("streams", ())))
    args = []
    for scope, keys in (("", _spam_tags(tags) | _JUNK_KEYS), (":s", stream_keys | _JUNK_KEYS)):
        for key in sorted(keys):
            args.extend([f"-metadata{scope}", f"{key}="])
    for i, chapter in enumerate((profile.get("raw") or {}).get("chapters") or ()):
        for key in sorted(_spam_tags(chapter.get("tags"))):
            replacement = f"Chapter {i + 1}" if key.lower() == "title" else ""
            args.extend([f"-metadata:c:{i}", f"{key}={replacement}"])
    stem = re.sub(r"\[[^\]]*(?:tracker|release[ _-]?group)[^\]]*\]", "", str(name), flags=re.I)
    stem = _SPAM.split(_TITLE_SPAM.sub("", stem), maxsplit=1)[0]
    title = sanitize_title_stem(Path(stem).name) or "Video"
    return [*args, "-metadata", f"title={title}"]


def generated_chapters(profile, duration, threshold):
    if (
        not threshold or not profile.get("has_video") or profile.get("chapters")
        or not math.isfinite(duration) or duration < threshold
    ):
        return ""
    count = min(24, max(2, math.ceil(duration / 300)))
    return render_ffmetadata_chapters([
        {"index": i + 1, "start_sec": i * duration / count, "end_sec": (i + 1) * duration / count}
        for i in range(count)
    ])


def apply_metadata(cmd, profile, *, name, sanitize, chapter_path=None, output=None):
    if not isinstance(cmd, list) or "-i" not in cmd or cmd.count(output) != 1:
        return cmd
    rewritten = list(cmd)
    if chapter_path:
        # Insert immediately after the last input so explicit source maps keep their indices.
        n_inputs = rewritten.count("-i")
        last_input = len(rewritten) - 1 - rewritten[::-1].index("-i")
        rewritten[last_input + 2:last_input + 2] = ["-f", "ffmetadata", "-i", str(chapter_path)]
        pos = rewritten.index(output)
        rewritten[pos:pos] = ["-map_chapters", str(n_inputs)]
    if sanitize:
        args = metadata_args(profile, name)
        # Also remove explicit spam values authored by the encode/mux template.
        for i, flag in enumerate(rewritten[:-1]):
            if flag == "-metadata" or flag.startswith("-metadata:"):
                key, _, value = rewritten[i + 1].partition("=")
                if _spam_tags({key: value}):
                    rewritten[i + 1] = f"{key}="
        pos = rewritten.index(output)
        rewritten[pos:pos] = args
    return rewritten
