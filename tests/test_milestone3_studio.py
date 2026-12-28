"""Tests for Milestone 3: Smart pre-processing studio and audio/subtitle hygiene pipeline."""

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.utils import intel_settings, media_studio_pipeline, preprocess_studio
from bot.web.server import create_app
from tests.dashboard_client import dashboard_post

SECRET = "m3-test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def test_milestone3_defaults_safe_off():
    assert intel_settings.DEFAULTS["studio_hdr_tonemap_mode"] == "off"
    assert intel_settings.DEFAULTS["studio_denoise_preset"] == "off"
    assert intel_settings.DEFAULTS["studio_loudness_profile"] == "passthrough"
    assert intel_settings.DEFAULTS["studio_auto_chapters"] is False
    assert intel_settings.DEFAULTS["studio_dialogue_boost_downmix"] is False
    assert intel_settings.DEFAULTS["studio_track_hygiene"] is False


def test_preprocess_hdr_tonemap_denoise_deinterlace_and_chapters():
    hdr_profile = {
        "color_transfer": "smpte2084",
        "color_primaries": "bt2020",
        "color_space": "bt2020nc",
    }
    plan = preprocess_studio.plan_preprocessing(
        hdr_profile,
        hdr_mode="hable",
        denoise_preset="medium",
        auto_deinterlace=True,
        interlaced_detected=True,
        scale_filter="-2:1080",
        available_filters=frozenset({"bwdif", "zscale", "tonemap", "atadenoise", "hqdn3d"}),
    )
    assert plan.hdr_detected and plan.tonemapped and plan.deinterlaced
    vf = plan.vf_string()
    assert "bwdif=" in vf and "tonemap=hable" in vf and "atadenoise=" in vf and "scale=-2:1080" in vf

    # Safe fallbacks when filters are absent
    fb_plan = preprocess_studio.plan_preprocessing(
        hdr_profile,
        hdr_mode="hable",
        denoise_preset="medium",
        auto_deinterlace=True,
        interlaced_detected=True,
        available_filters=frozenset({"yadif", "tonemap", "hqdn3d"}),
    )
    assert "yadif=" in fb_plan.vf_string()
    assert len(fb_plan.warnings) == 3

    # Interlaced filter is NOT applied when interlaced_detected=False
    prog_plan = preprocess_studio.plan_preprocessing(
        None, auto_deinterlace=True, interlaced_detected=False, available_filters=frozenset({"bwdif"})
    )
    assert not prog_plan.deinterlaced and prog_plan.vf_string() == ""

    # Auto-chapters FFMETADATA1 output
    log = "pts_time:120.5\nsilence_start: 240.0\nsilence_end: 242.0\npts_time:500.0\n"
    chapters = preprocess_studio.detect_chapter_points(log, 600.0, min_gap_sec=45.0)
    assert len(chapters) == 4
    meta = preprocess_studio.render_ffmetadata_chapters(chapters)
    assert meta.startswith(";FFMETADATA1") and "START=120500" in meta


def test_audio_and_subtitle_hygiene_profiles():
    plan = media_studio_pipeline.build_studio_plan(
        container="mp4",
        loudness_profile="streaming",
        dialogue_boost_downmix=True,
        hygiene_tags=True,
        audio_streams=[
            {"channels": 6, "tags": {"language": "english"}, "disposition": {"default": 1}},
            {"channels": 2, "tags": {"language": "ja"}, "disposition": {"default": 1}},
        ],
        subtitle_streams=[
            {"codec_name": "subrip", "tags": {"language": "en"}, "disposition": {"default": 1, "forced": 1}},
        ],
        available_filters=frozenset(),
    )
    args = plan.to_ffmpeg_args()
    assert "-af" in args
    af_str = args[args.index("-af") + 1]
    assert "pan=stereo" in af_str and "loudnorm=I=-14.0" in af_str
    assert "-c:s" in args and "mov_text" in args
    assert "language=eng" in args and "language=jpn" in args

    # Bitmap subs on MP4 trigger safe warning and -sn
    bm_plan = media_studio_pipeline.build_studio_plan(
        container="mp4",
        hygiene_tags=True,
        subtitle_streams=[{"codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}}],
        available_filters=frozenset(),
    )
    assert "-sn" in bm_plan.subtitle_args
    assert bm_plan.warnings


@pytest.mark.asyncio
async def test_studio_plan_api_endpoint():
    async with TestClient(TestServer(create_app(SECRET))) as client:
        res = await dashboard_post(client,
            "/api/studio/plan",
            headers={**AUTH, "Content-Type": "application/json"},
            json={
                "container": "mkv",
                "denoise_preset": "light",
                "loudness_profile": "voice",
                "hygiene_tags": True,
                "audio_streams": [{"channels": 2, "tags": {"language": "en"}}],
            },
        )
        assert res.status == 200
        body = await res.json()
        assert body["ok"] is True
        assert any("loudnorm=I=-16.0" in a for a in body["ffmpeg_args"])
