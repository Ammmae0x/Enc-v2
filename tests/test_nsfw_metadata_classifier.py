"""Local content labels detect sensitive metadata without examining private media."""

import shutil
import subprocess

import pytest

from bot.utils.content_classifier import classify, detect
from bot.utils.media_profile import probe_media_profile


@pytest.mark.parametrize("name", [
    "clip [18+].mkv", "clip [+18].mkv", "clip [ＮＳＦＷ].mkv",
    "clip_１８＋_v2.mkv",
    "clip n.s.f.w.mkv", "clip Only-Fans.mkv",
    "فيديو إباحي.mkv", "فيديو إِبَاحِيّ.mkv",
    "للبالغين فقط.mkv", "solo para adultos.mkv", "réservé aux adultes.mkv",
])
def test_explicit_filename_labels(name):
    assert classify(name, {})[0] == "nsfw"


@pytest.mark.parametrize("name, profile", [
    ("episode 18.mkv", {}),
    ("Adult education lecture.mkv", {}),
    ("clip 18-20.mkv", {}),
    ("clip.mkv", {"format": {"tags": {"rating": "TV-MA"}}}),
    ("clip.mkv", {"format": {"tags": {"rating": "R"}}}),
    ("clip.mkv", {"format": {"tags": {"nsfw": "false", "adult": "0"}}}),
    ("adult.mkv", {"format": {"tags": {"title": "video"}}}),
    ("clip", {"format": {"tags": {"title": "adult", "artist": "video"}}}),
    ("clip", {"format": {"tags": {"encoder": "nsfw"}}}),
    ("clip", {"streams": [{"codec_type": "video", "disposition": {"attached_pic": 1},
                           "tags": {"title": "NSFW"}}]}),
])
def test_unrelated_and_negative_labels_are_not_enough(name, profile):
    assert classify(name, profile)[0] != "nsfw"


@pytest.mark.parametrize("profile", [
    {"format": {"tags": {"NSFW": "true"}}},
    {"format": {"tags": {"isAdult": 1}}},
    {"format": {"tags": {"content_rating": "Explicit"}}},
    {"format": {"tags": {"age-rating": "18+"}}},
    {"video_streams": [{"tags": {"title": "NSFW"}}]},
    {"streams": [{"codec_type": "video", "tags": {"title": "NSFW"}}]},
    {"chapters": [{"title": "NSFW"}]},
])
async def test_structured_metadata_is_prioritized(profile):
    # No pixel classifier/model required, even if a filename already suggests another genre.
    assert classify("anime", profile)[0] == "nsfw"
    assert (await detect("unused", "anime", profile, visual=False))[0] == "nsfw"


def test_custom_nsfw_overrides_remain_prioritized():
    overrides = {"nsfw": {"keywords": ["custom label"]},
                 "anime": {"keywords": ["custom label"]}}
    assert classify("custom label", {}, overrides=overrides) == ("nsfw", 1.0)
    assert classify("custom label", {"format": {"tags": {"title": "NSFW"}}},
                    overrides=overrides) == ("nsfw", 0.95)
    assert classify("clip", {"format": {"tags": {"title": "custom", "artist": "label"}}},
                    overrides={"nsfw": {"keywords": ["custom label"]}})[0] != "nsfw"


def test_legacy_profile_fields_are_tolerated():
    p = {"format": {"tags": ["bad"]}, "video_streams": [None, {"tags": "bad"}],
         "chapters": [None, {"title": "normal"}]}
    assert classify("demo", p) == ("general", 0.0)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable")
async def test_real_media_stream_tag_survives_probe(tmp_path):
    path = tmp_path / "untitled.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:d=1",
        "-c:v", "libx264", "-threads", "1", "-metadata:s:v:0", "title=NSFW",
        str(path),
    ], check=True, timeout=15)
    profile = await probe_media_profile(str(path), raise_on_error=True)
    assert classify(path.name, profile)[0] == "nsfw"
