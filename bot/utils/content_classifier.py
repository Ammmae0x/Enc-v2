"""Deterministic, inspectable local rules. No network or downloaded models."""

import itertools
import re
import tempfile
from pathlib import Path

from PIL import ImageChops, ImageStat

from bot.utils.media_sampling import frame

# Each entry supplies a keyword expression, AQ mode and deblock strength.
RULES = {
    "nsfw": (r"nsfw|xxx|porn|brazzers|adult video", 2, 0),
    "anime": (r"anime|subsplease|erai raws|crunchyroll|horriblesubs", 3, 1),
    "screencast": (r"screencast|screen recording|desktop capture", 1, -1),
    "gaming": (r"gaming|gameplay|walkthrough|esports|twitch", 2, -1),
    "sports": (r"sports|football|nba|soccer|premier league|fifa", 2, -1),
    "lecture": (r"lecture|webinar|course|tutorial|classroom", 1, 0),
    "music_video": (r"music video|official mv|vevo|official video", 3, 0),
    "documentary": (r"documentary|national geographic|natgeo|bbc earth", 3, 0),
    "mobile_vertical": (r"shorts|tiktok|reels", 2, 0),
    "live_action": (r"live action|feature film|movie|bluray", 3, 0),
    "general": ("", 2, 0),
}


def classify(name, p, motion=None, flat=0):
    tags = p.get("format", {}).get("tags") or {}
    text = re.sub(
        r"[^a-z0-9]+", " ", " ".join([name, *map(str, tags.values())]).lower()
    )
    for kind, (rule, _, _) in RULES.items():
        if rule and re.search(r"\b(?:" + rule + r")\b", text):
            return kind, 0.95
    if p["height"] > p["width"] > 0:
        return "mobile_vertical", 0.9
    if motion is not None:
        if motion < 3 and flat > 0.65:
            return "screencast", 0.76
        if motion > 40 and p["fps"] >= 50:
            return "sports", 0.71
        if flat > 0.87 and motion > 8:
            return "anime", 0.71
    return "general", 0.0


async def detect(src, name, p):
    result = classify(name, p)
    if result[0] != "general" or not p["duration"]:
        return result
    with tempfile.TemporaryDirectory() as tmp:
        images = [
            (await frame(src, p["duration"] * f, Path(tmp) / f"{f}.png", 128)).convert(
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
        return classify(name, p, motion, flat)
