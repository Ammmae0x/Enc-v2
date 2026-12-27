"""Local metadata/genre rules with optional isolated visual safety inference."""

import itertools
import re
import unicodedata
from bot.utils.file_io import temporary_directory
from pathlib import Path


from bot.utils.media_sampling import frame

# Each entry supplies a keyword expression, AQ mode and deblock strength.
RULES = {
    "nsfw": (
        (
            r"nsfw|n s f w|not safe for work|xxx|porn|pornography|brazzers|"
            r"adult video|adult only|adults only|adult content|only ?fans|porn ?hub|"
            r"x ?videos|x ?hamster|bang ?bros|reality ?kings|naughty america|"
            r"hentai|18 plus|explicit adult|explicit content|fansly|digital playground|"
            r"red ?tube|erotic film|jav uncensored|x rated|"
            r"اباحي(?:ة|ه)?|للبالغين فقط|للكبار فقط|"
            r"solo para adultos|contenido para adultos|pornografic[oa]|"
            r"reserve aux adultes|contenu pour adultes|nur fur erwachsene|"
            r"для взрослых|порнография"
        ),
        2,
        0,
    ),
    "anime": (
        r"anime|subsplease|erai raws|crunchyroll|horriblesubs|funimation|aniplex|fansub|animepahe|bdrip anime|ghibli|one piece|naruto|shingeki no kyojin|jujutsu kaisen",
        3,
        1,
    ),
    "screencast": (
        r"screencast|screen recording|desktop capture|screen capture|screenrecord|obs studio|desktop recording|software demo|screencapture",
        1,
        -1,
    ),
    "gaming": (
        r"gaming|gameplay|walkthrough|esports|twitch|playthrough|speedrun|minecraft|fortnite|valorant|counter strike|let s play|xbox|playstation|elden ring|dota 2",
        2,
        -1,
    ),
    "sports": (
        r"sports|football|nba|soccer|premier league|fifa|uefa|formula 1|motogp|nfl|mlb|cricket|tennis|olympics|ufc|la liga|bundesliga",
        2,
        -1,
    ),
    "lecture": (
        r"lecture|webinar|course|tutorial|classroom|university|udemy|coursera|masterclass|seminar|keynote|lesson|mit opencourseware",
        1,
        0,
    ),
    "music_video": (
        r"music video|official mv|vevo|official video|lyric video|official audio|official music|live concert|kpop mv|music clip",
        3,
        0,
    ),
    "documentary": (
        r"documentary|national geographic|natgeo|bbc earth|planet earth|docuseries|discovery channel|history channel|wildlife|nature documentary",
        3,
        0,
    ),
    "mobile_vertical": (
        r"shorts|tiktok|reels|instagram reel|youtube short|vertical video|portrait video|snapchat",
        2,
        0,
    ),
    "live_action": (
        r"live action|feature film|movie|bluray|blu ray|feature length|cinema|hdtv|netflix|prime video|web dl|webdl|web rip",
        3,
        0,
    ),
    "general": ("", 2, 0),
}


def normalize(value):
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


# Structured adult labels and descriptive fields only. Technical encoder,
# handler, language, and filename-extension metadata are not content labels.
_NSFW_FLAG_KEYS = {"nsfw", "isnsfw", "adult", "isadult", "adultcontent", "explicitcontent"}
_NSFW_RATING_KEYS = {"rating", "contentrating", "agerating", "classification"}
_NSFW_TEXT_KEYS = {
    "title", "description", "comment", "genre", "category", "keywords", "tags",
    "subject", "synopsis", "summary", "contentwarning", "artist", "album",
    "show", "series", "originaltitle", "subtitle",
}
_NSFW_RULE = re.compile(r"\b(?:" + RULES["nsfw"][0] + r")\b")
# Preserve the plus sign before word normalization; 18 alone is often an episode.
_AGE_MARKER = re.compile(r"(?<![^\W_])(?:18\s*\+|\+\s*18)(?![^\W_])")


def _nsfw_text(value):
    # Match harmless Unicode formatting/accent variants in multilingual labels.
    folded = unicodedata.normalize("NFKD", value)
    return normalize("".join(c for c in folded if not unicodedata.category(c).startswith("M")))


def _explicit_age_marker(value):
    # Arabic-Indic/Persian decimal digits and bidi formatting are common in
    # localized filenames. Preserve the plus sign and the same strict word boundaries.
    folded = unicodedata.normalize("NFKC", value)
    if not folded.isascii():
        folded = "".join(
            str(unicodedata.decimal(c)) if c.isdecimal() else c
            for c in folded if unicodedata.category(c) != "Cf"
        )
    return _AGE_MARKER.search(folded) is not None


def _tag_map(value):
    return value if isinstance(value, dict) else {}


def _nsfw_fields(name, p):
    yield "", str(name or "")
    fmt = _tag_map(p.get("format"))
    yield from _tag_map(fmt.get("tags")).items()
    # MediaProfile exposes normalized stream lists; accept raw ffprobe profiles
    # as well. Attached cover pictures are not the video being classified.
    for key in ("video_streams", "audio_streams", "subtitle_streams", "streams"):
        rows = p.get(key)
        if not isinstance(rows, (list, tuple)):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if key == "streams" and row.get("codec_type") not in ("video", "audio", "subtitle"):
                continue
            if _tag_map(row.get("disposition")).get("attached_pic") in (1, "1"):
                continue
            yield from _tag_map(row.get("tags")).items()
    # Normalization retains chapter title but not every raw chapter tag.
    # Keep explicit content labels in either representation, including raw
    # FFprobe chapter tags stored under the normalized profile's raw payload.
    for source in (p, _tag_map(p.get("raw"))):
        chapters = source.get("chapters")
        if isinstance(chapters, (list, tuple)):
            for chapter in chapters:
                if isinstance(chapter, dict):
                    yield "title", chapter.get("title")
                    yield from _tag_map(chapter.get("tags")).items()


def _is_nsfw(name, p, overrides):
    custom = [
        _nsfw_text(word) for word in _tag_map(overrides.get("nsfw")).get("keywords", ())
        if isinstance(word, str)
    ]
    custom_match = False
    for raw_key, raw in _nsfw_fields(name, p):
        key = normalize(str(raw_key)).replace(" ", "")
        if not isinstance(raw, (str, bool, int)):
            continue
        value = str(raw)
        text = _nsfw_text(value)
        if key in _NSFW_FLAG_KEYS and text in ("1", "true", "yes", "on"):
            return 0.95
        if key in _NSFW_RATING_KEYS and text in ("adult", "explicit", "adults only"):
            return 0.95
        if key and key not in _NSFW_TEXT_KEYS | _NSFW_RATING_KEYS | _NSFW_FLAG_KEYS:
            continue
        if _NSFW_RULE.search(text) or _explicit_age_marker(value):
            return 0.95
        if any(word and f" {word} " in f" {text} " for word in custom):
            custom_match = True
    return 1.0 if custom_match else 0.0


def validate_overrides(data):
    if not isinstance(data, dict) or len(data) > 48:
        raise ValueError("Expected up to 48 category definitions")
    result = {}
    for name, raw in data.items():
        if not re.fullmatch("[a-z][a-z0-9_]{0,31}", name) or not isinstance(raw, dict):
            raise ValueError("Invalid category")
        row = {}
        for key, v in raw.items():
            if (
                key == "keywords"
                and isinstance(v, list)
                and len(v) <= 64
                and all(
                    isinstance(x, str) and 0 < len(x) <= 80 and normalize(x) for x in v
                )
            ):
                row[key] = sorted(set(map(normalize, v)))
            elif (
                key in ("aq_mode", "crf_delta")
                and re.fullmatch("-?[0-4]", str(v))
                and (key != "aq_mode" or int(v) >= 0)
            ):
                row[key] = int(v)
            elif key == "deblock" and re.fullmatch(r"-?[0-6](?:,-?[0-6])?", str(v)):
                row[key] = str(v)
            elif key == "auto_spoiler" and str(v).lower() in (
                "true",
                "false",
                "on",
                "off",
            ):
                row[key] = str(v).lower() in ("true", "on")
            elif (
                key == "preset"
                and isinstance(v, str)
                and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}", v)
            ):
                row[key] = v
            else:
                raise ValueError(f"Invalid category setting {key}")
        result[name] = row
    return result


def classify(name, p, motion=None, flat=0, overrides=None):
    p = _tag_map(p)
    tags = _tag_map(_tag_map(p.get("format")).get("tags"))
    text = normalize(" ".join([str(name or ""), *map(str, tags.values())]))
    overrides = _tag_map(overrides)
    if score := _is_nsfw(name, p, overrides):
        return "nsfw", score
    for category in sorted(c for c in overrides if c != "nsfw"):
        if any(
            f" {word} " in f" {text} "
            for word in overrides[category].get("keywords", ())
        ):
            return category, 1.0
    for kind, (rule, _, _) in RULES.items():
        if kind != "nsfw" and rule and re.search(r"\b(?:" + rule + r")\b", text):
            return kind, 0.95
    if (p.get("height") or 0) > (p.get("width") or 0) > 0:
        return "mobile_vertical", 0.9
    if motion is not None:
        if motion < 3 and flat > 0.65:
            return "screencast", 0.76
        if motion > 40 and p["fps"] >= 50:
            return "sports", 0.71
        if flat > 0.87 and motion > 8:
            return "anime", 0.71
    return "general", 0.0


async def detect(src, name, p, overrides=None, visual=True, *, nsfw_mode="off", nsfw_outcome=None):
    result = classify(name, p, overrides=overrides)
    if result[0] == "nsfw":
        if nsfw_outcome is not None and nsfw_mode != "off":
            nsfw_outcome.clear()
            nsfw_outcome.update(status="metadata_flag", mode=nsfw_mode)
        return result
    # The dedicated safety model also runs for known anime/movie/vertical labels.
    if nsfw_mode != "off":
        from bot.utils.nsfw_visual import visual_score

        kwargs = {"outcome": nsfw_outcome} if nsfw_outcome is not None else {}
        if (score := await visual_score(src, p, nsfw_mode, **kwargs)) is not None:
            return "nsfw", score
    if not visual or result[0] != "general":
        return result

    from PIL import ImageChops, ImageStat

    from bot.utils.media_profile import visual_track_seek_window

    start, duration = visual_track_seek_window(p)
    if duration <= 0:
        return result
    async with temporary_directory() as tmp:
        images = [
            (await frame(src, start + duration * f, Path(tmp) / f"{f}.png", 128)).convert(
                "L"
            )
            for f in (0.15, 0.5, 0.85)
        ]
        motion = (
            sum(
                ImageStat.Stat(ImageChops.difference(a, b)).mean[0]
                for a, b in itertools.pairwise(images)
            )
            / 2
        )
        flat = (
            sum(
                sum(
                    ImageChops.difference(im, ImageChops.offset(im, 1, 0)).histogram()[
                        :5
                    ]
                )
                / (im.width * im.height)
                for im in images
            )
            / 3
        )
        return classify(name, p, motion, flat, overrides)


def category_command(raw):
    import json
    import shlex
    from copy import deepcopy

    from bot.config import _bot
    from bot.utils.preset_utils import get_preset
    from bot.workers.handlers.settings import update_runtime_setting

    parts = shlex.split(raw)
    op = parts[0].lower() if parts else "list"
    name = parts[1].casefold() if len(parts) > 1 else ""
    data = deepcopy(_bot.classifier_overrides)
    if op == "list":
        if not name:
            return (
                "Categories · "
                + ", ".join(sorted(set(RULES) | set(data)))
                + "\nUse /autorule category list NAME to inspect keywords and tuning."
            )
        if name not in RULES and name not in data:
            raise ValueError("Unknown category")
        expr, aq, db = RULES.get(name, RULES["general"])
        return f"{name} · {expr}\n" + json.dumps(
            dict({"aq_mode": aq, "deblock": db}, **data.get(name, {})),
            ensure_ascii=False,
        )
    if op == "add" and len(parts) >= 3:
        data.setdefault(name, {}).setdefault("keywords", []).append(" ".join(parts[2:]))
    elif op == "remove" and name in data:
        if len(parts) == 2:
            del data[name]
        else:
            data[name].get("keywords", []).remove(normalize(" ".join(parts[2:])))
    elif op == "bind" and len(parts) >= 3 and (name in data or name in RULES):
        for pair in parts[2:]:
            key, value = pair.split("=", 1)
            if value == "reset":
                data.setdefault(name, {}).pop(key, None)
                continue
            if key == "preset" and not get_preset(value):
                raise ValueError("Unknown preset")
            data.setdefault(name, {})[key] = value
    else:
        raise ValueError(
            "Use /autorule category list | add NAME WORD | remove NAME [WORD] | bind NAME KEY=VALUE"
        )
    update_runtime_setting("classifier_overrides", data)
    return f"Updated {name}"
