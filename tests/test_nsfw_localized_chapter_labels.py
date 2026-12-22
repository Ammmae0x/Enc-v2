"""Explicit localized age markers and chapter metadata survive profile normalization."""
import asyncio
import shutil
import subprocess

import pytest

from bot.utils.content_classifier import classify, detect
from bot.utils.media_profile import parse_ffprobe_payload, probe_media_profile


@pytest.mark.parametrize("name", [
    "clip [١٨+].mkv", "clip [+۱۸].mkv", "clip [١٨\u200f+].mkv", "clip [１８＋].mkv",
])
def test_explicit_localized_age_markers(name):
    assert classify(name, {})[0] == "nsfw"


@pytest.mark.parametrize("name", [
    "episode ١٨.mkv", "clip ١٨-٢٠.mkv", "clip ١٨٠+.mkv", "clip A١٨+.mkv",
])
def test_unrelated_localized_numbers_are_not_age_markers(name):
    assert classify(name, {})[0] != "nsfw"


@pytest.mark.parametrize("tags", [
    {"TITLE": "NSFW"},
    {"title": "Chapter 1", "content_rating": "18+"},
    {"title": "Chapter 1", "isAdult": "true"},
])
async def test_chapter_labels_in_raw_and_normalized_profiles(tags):
    raw = {"format": {"duration": "1"}, "chapters": [
        {"start_time": "0", "end_time": "1", "tags": tags},
    ]}
    profile = parse_ffprobe_payload(raw, "untitled.mkv")
    for candidate in (raw, profile):
        assert classify("anime", candidate)[0] == "nsfw"
        assert (await detect("unused", "anime", candidate, visual=False))[0] == "nsfw"


def test_unrelated_chapter_tags_and_negative_flags_are_not_positive():
    raw = {"format": {"duration": "1"}, "chapters": [
        {"start_time": "0", "end_time": "1", "tags": {
            "title": "Episode ١٨", "encoder": "NSFW", "isAdult": "false",
        }},
    ]}
    profile = parse_ffprobe_payload(raw, "untitled.mkv")
    for candidate in (raw, profile):
        assert classify("anime", candidate)[0] != "nsfw"


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable")
async def test_real_chapter_rating_reaches_classifier_after_probe(tmp_path):
    metadata = tmp_path / "chapters.txt"
    metadata.write_text(
        ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\n"
        "TITLE=chapter\nCONTENT_RATING=١٨+\n",
        encoding="utf-8",
    )
    source = tmp_path / "clip.mkv"
    await asyncio.to_thread(subprocess.run, [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:d=1",
        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:v", "-map_metadata", "1",
        "-map_chapters", "1", "-c:v", "libx264", "-threads", "1", str(source),
    ], check=True, timeout=15)
    profile = await probe_media_profile(str(source), raise_on_error=True)
    assert profile["chapters"][0]["title"] == "chapter"
    assert classify(source.name, profile)[0] == "nsfw"
