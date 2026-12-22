"""A derived stream length must not be mistaken for a container end timestamp."""
import json
import os
import shutil
import subprocess

import pytest

from bot.utils import content_classifier, nsfw_visual
from bot.utils.media_profile import parse_ffprobe_payload


def partial_profile(real_container=None):
    format_meta = {"start_time": "0"}
    if real_container is not None:
        format_meta["duration"] = str(real_container)
    return parse_ffprobe_payload({
        "format": format_meta,
        "streams": [{"codec_type": "video", "codec_name": "h264",
                     "width": 1280, "height": 720, "start_time": "10", "duration": "4"}],
    }, "fixture.mp4")


def test_nsfw_plan_uses_track_length_when_container_duration_was_derived():
    profile = partial_profile()
    assert profile["duration"] == 14
    stamps, cap = nsfw_visual._plan(profile, "thorough")
    assert len(stamps) == 16 and cap == 384
    assert 10 < stamps[0] < stamps[-1] < 14
    # A partial profile whose total duration was previously derived as just
    # the track length should still not lose its explicit video interval.
    profile["duration"] = 4
    assert nsfw_visual._plan(profile, "thorough") == (stamps, cap)


def test_fallback_container_extent_uses_explicit_stream_start_but_not_duration_tag_end():
    payload = {"format": {"start_time": "2"}, "streams": [
        {"codec_type": "video", "start_time": "5", "duration": "4", "width": 100, "height": 100},
        {"codec_type": "audio", "start_time": "2", "duration": "8"},
        {"codec_type": "subtitle", "start_time": "2", "duration": "90"},
    ]}
    assert parse_ffprobe_payload(payload, "fixture")["duration"] == 8
    payload["streams"][0].pop("duration")
    payload["streams"][0]["tags"] = {"DURATION": "00:00:07.000"}
    payload["streams"][1]["duration"] = "1"
    assert parse_ffprobe_payload(payload, "fixture")["duration"] == 7


def test_nsfw_plan_still_respects_a_real_container_endpoint_and_legacy_profiles():
    profile = partial_profile(12)
    stamps, cap = nsfw_visual._plan(profile, "balanced")
    assert len(stamps) == 8 and cap == 384
    assert 10 < stamps[0] < stamps[-1] < 12
    # A legacy caller supplying an explicit total length but no raw FFprobe
    # payload must keep the same existing bound.
    legacy = {"duration": 12, "width": 1280, "height": 720,
              "format": {"start_time": "0"},
              "video_streams": [{"duration": "4", "start_time": "10"}]}
    assert nsfw_visual._plan(legacy, "balanced")[0] == stamps
    assert nsfw_visual._plan(partial_profile(9), "balanced") == ([], 0)
    # Track-only legacy metadata can also provide a valid picture interval,
    # while duration tags on an actual container still bound the timeline.
    track_only = dict(legacy)
    track_only.pop("duration")
    stamps, _ = nsfw_visual._plan(track_only, "balanced")
    assert len(stamps) == 8 and 10 < stamps[0] < stamps[-1] < 14
    tagged = partial_profile()
    tagged["format"]["tags"] = {"DURATION": "00:00:12.000000"}
    stamps, _ = nsfw_visual._plan(tagged, "balanced")
    assert len(stamps) == 8 and 10 < stamps[0] < stamps[-1] < 12


def delayed_clip(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src = tmp_path / "clip.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-itsoffset", "4", "-f", "lavfi", "-i",
        "color=blue:s=128x72:r=10:d=2", "-f", "lavfi", "-i",
        "sine=frequency=440:duration=1", "-c:v", "libx264", "-threads", "1",
        "-c:a", "aac", str(src),
    ], check=True, timeout=20)
    raw = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_format", "-show_streams",
        "-print_format", "json", str(src),
    ], timeout=10))
    raw["format"].pop("duration", None)
    raw["format"].pop("tags", None)
    profile = parse_ffprobe_payload(raw, str(src))
    assert profile["duration"] == pytest.approx(6, abs=0.1)
    assert float(profile["video_streams"][0]["start_time"]) == pytest.approx(4)
    # Exercise the older partial-profile case independently of normalization.
    profile["duration"] = 2
    return src, profile


async def test_delayed_real_picture_with_missing_container_duration_still_classifies(tmp_path, monkeypatch):
    src, profile = delayed_clip(tmp_path)
    stamps, cap = nsfw_visual._plan(profile, "balanced")
    assert len(stamps) == 8 and 4 < stamps[0] < stamps[-1] < 6
    assert await content_classifier.detect(str(src), src.name, profile) == ("screencast", 0.76)
    if os.environ.get("ENC_NSFW_MODEL_PATH"):
        monkeypatch.setattr(nsfw_visual, "read_container_memory",
                            lambda: {"source": "cgroup_v2", "free_bytes": 1024**3})
        scores = await nsfw_visual._run_worker(src, stamps, cap, "balanced")
        assert isinstance(scores, list) and len(scores) == 8
        assert nsfw_visual._positive_score(scores) is None


async def test_delayed_picture_fallback_produces_screenshots_and_contact_sheet(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from bot.config import _bot
    from bot.utils import media_profile, screenshot_utils, sheet_utils

    src, profile = delayed_clip(tmp_path)
    monkeypatch.setattr(media_profile, "probe_media_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(screenshot_utils, "get_video_metadata", AsyncMock(return_value=(2, 128, 72)))
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    frames = await screenshot_utils.generate_screenshots(
        str(src), count=3, work_dir=str(tmp_path / "frames"), overlay_timestamps=False,
    )
    assert len(frames) == 3
    assert all(4 < stamp < 6 for stamp, _ in frames)

    render = Mock(wraps=sheet_utils.render_contact_sheet)
    monkeypatch.setattr(sheet_utils, "render_contact_sheet", render)
    output, _ = await sheet_utils.generate_contact_sheet(
        str(src), str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=2, cols=2, as_doc=True),
        prefetched_meta=profile,
    )
    assert os.path.isfile(output)
    assert all(4 < stamp < 6 for stamp, _ in render.call_args.args[0])
    assert render.call_args.kwargs["duration"] == pytest.approx(2)


@pytest.mark.parametrize("smart", [False, True])
async def test_delayed_picture_fallback_produces_correct_thumbnail_timestamps(tmp_path, monkeypatch, smart):
    from unittest.mock import AsyncMock
    from bot.config import _bot
    from bot.utils import media_profile, os_utils

    src, profile = delayed_clip(tmp_path)
    monkeypatch.setattr(media_profile, "cached_media_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    kwargs = dict(output=str(tmp_path / "thumb.jpg"), duration=2, with_dur=True, with_timestamp=True)
    if smart:
        result = await os_utils.select_best_video_thumbnail(str(src), **kwargs)
    else:
        result = await os_utils.get_video_thumbnail(str(src), force_legacy=True, **kwargs)
    assert result is not None
    path, _, stamp = result
    assert os.path.isfile(path)
    assert 4 <= stamp < 6


async def test_deinterlace_and_crf_tuner_use_delayed_picture_interval(monkeypatch):
    from unittest.mock import AsyncMock
    from bot.utils import intel_settings, media_sampling, video_intel

    profile = partial_profile()
    monkeypatch.setattr(video_intel, "probe_media_profile", AsyncMock(return_value=profile))
    idet = AsyncMock(return_value=True)
    crf_delta = AsyncMock(return_value=0)
    monkeypatch.setattr(media_sampling, "idet", idet)
    monkeypatch.setattr(media_sampling, "crf_delta", crf_delta)
    settings = dict(intel_settings.DEFAULTS, auto_deinterlace=True, sample_crf_tuner=True)
    await video_intel.prepare(["ffmpeg", "-i", "input.mp4", "-c:v", "libx264", "-crf", "24", "out.mp4"],
                              "input.mp4", "out.mp4", "clip", settings, {})
    idet.assert_awaited_once_with("input.mp4", 4.0, start_time=10.0)
    assert crf_delta.await_args.args[2] == 4.0
    assert crf_delta.await_args.kwargs["start_time"] == 10.0

async def test_remote_probe_fallback_keeps_delayed_stream_endpoint(monkeypatch):
    from unittest.mock import AsyncMock
    from bot.utils import sample_utils

    profile = partial_profile()
    monkeypatch.setattr(sample_utils, "run_ffprobe_json", AsyncMock(return_value=profile["raw"]))
    # The URL is only a fixture; FFprobe is replaced and no network is used.
    meta = await sample_utils.probe_media_details("https://example.invalid/delayed.mp4")
    assert meta["duration"] == 14
    assert sample_utils._visual_sampling_interval(meta) == (10.0, 4.0)
