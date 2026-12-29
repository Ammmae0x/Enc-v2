"""Measured AV1 advice is optional and never alters active or custom presets."""
import shutil
import subprocess

import pytest

from bot.utils import analytics_utils, media_profile, preset_utils

BUILTINS = preset_utils.BUILTIN_PRESETS


def profile(width=1920, height=1080, codec="h264", pix="yuv420p", depth=8, fps=30):
    return {
        "width": width, "height": height, "vcodec": codec, "pix_fmt": pix,
        "bit_depth": depth, "fps": fps, "rotation": 0,
        "video_streams": [{"field_order": "progressive", "sample_aspect_ratio": "1:1"}],
    }


@pytest.mark.parametrize("meta,name", [
    (profile(), "av1_railway720_fast"),
    (profile(3840, 2160, "hevc"), "av1_railway720_uhd8"),
    (profile(3840, 2160, "hevc", "yuv420p10le", 10), "av1_railway720_fast"),
    (profile(2160, 3840), "av1_railway720"),
])
def test_measured_sdr_alternative_matches_only_opt_in_builtin(meta, name):
    info = media_profile._measured_av1_alternative(meta, "general", BUILTINS, BUILTINS)
    assert info["preset"] == name
    assert info["crf"] == (40 if name == "av1_railway720" else 38)
    assert "synthetic" in info["caveat"] and "x265 fast CRF26" in info["caveat"]


@pytest.mark.parametrize("meta,category", [
    (profile(fps=60), "general"),
    (profile(codec="av1"), "general"),
    (profile(1280, 720), "general"),
    (profile(codec="hevc"), "general"),
    ({**profile(), "rotation": 90}, "general"),
    ({**profile(), "is_hdr": True}, "general"),
    ({**profile(), "video_streams": []}, "general"),
    ({**profile(), "video_streams": [{"field_order": "tt"}]}, "general"),
    ({**profile(), "video_streams": [{"sample_aspect_ratio": "4:3"}]}, "general"),
    (profile(), "anime"),
    (profile(), "screencast"),
])
def test_unmeasured_sources_do_not_get_overconfident_recommendation(meta, category):
    assert media_profile._measured_av1_alternative(meta, category, BUILTINS, BUILTINS) is None


@pytest.mark.parametrize("override", [
    {"command": "ffmpeg -i {} -c:v libx265 {}"},
    {**BUILTINS["av1_railway720_fast"], "custom": True},
    None,
])
def test_custom_or_absent_preset_does_not_receive_measured_advice(override):
    loaded = dict(BUILTINS)
    if override is None:
        loaded.pop("av1_railway720_fast")
    else:
        loaded["av1_railway720_fast"] = override
    assert media_profile._measured_av1_alternative(profile(), "general", loaded, BUILTINS) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fps", [30, 24])
async def test_actual_local_inspector_keeps_historical_recommendation_and_shows_av1(tmp_path, monkeypatch, fps):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    src = tmp_path / "neutral.mkv"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", f"color=c=gray:s=1920x1080:r={fps}", "-frames:v", "2",
         "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(src)],
        check=True, capture_output=True, timeout=20,
    )
    monkeypatch.setattr(preset_utils, "load_presets", lambda: BUILTINS)
    monkeypatch.setattr(analytics_utils, "recommend", lambda *args: None)
    report = await media_profile.build_media_inspection(str(src), filename="neutral.mkv")
    assert report["recommendation"]["preset"] == "hevc720_10bit"
    if fps == 24:
        assert "av1_alternative" not in report["recommendation"]
        assert "AV1 alternative (optional)" not in report["html"]
        return
    assert report["recommendation"]["av1_alternative"]["preset"] == "av1_railway720_fast"
    assert "AV1 alternative (optional)" in report["html"]
    assert "not a production prediction" in report["html"]
    assert "AV1 compression option" in report["html"]
    assert "AV1 fidelity option" in report["html"]


def test_unprobed_queue_metadata_does_not_offer_av1_or_change_assigned(monkeypatch):
    monkeypatch.setattr(preset_utils, "load_presets", lambda: BUILTINS)
    monkeypatch.setattr(analytics_utils, "recommend", lambda *args: None)
    report = media_profile.build_queue_meta_inspection(
        "neutral.mkv", profile(), preset_name="user_custom", preset_summary="unchanged",
    )
    assert report["recommendation"]["assigned_preset"] == "user_custom"
    assert "av1_alternative" not in report["recommendation"]
    assert "AV1 alternative (optional)" not in report["html"]


def test_uhd_alternative_reports_longer_measured_speed_without_extrapolation():
    info = media_profile._measured_av1_alternative(
        profile(3840, 2160, "hevc"), "general", BUILTINS, BUILTINS,
    )
    assert info["preset"] == "av1_railway720_uhd8"
    assert "105s vs 131s" in info["comparison"] and "36.5s vs 36.8s" in info["comparison"]
    fast = info["other_presets"][0]
    assert fast["preset"] == "av1_railway720_fast"
    assert "60s neutral test: 4%" in fast["comparison"]
    assert "LP2 was slower" in fast["comparison"]



def test_hd_advice_separates_measured_speed_compression_and_fidelity_choices():
    info = media_profile._measured_av1_alternative(profile(), "general", BUILTINS, BUILTINS)
    assert info["preset"] == "av1_railway720_fast"
    assert "180s" in info["comparison"] and "36s" in info["comparison"]
    assert "LP2" in info["reason"]
    choices = {option["preset"]: option for option in info["other_presets"]}
    assert set(choices) == {"av1_railway720", "av1_railway720_hq", "av1_railway720_hq_lowmem"}
    assert choices["av1_railway720"]["crf"] == 40
    assert "25%" in choices["av1_railway720"]["comparison"]
    assert choices["av1_railway720_hq"]["crf"] == 38
    assert "no sampled frame" in choices["av1_railway720_hq"]["comparison"]
    assert choices["av1_railway720_hq_lowmem"]["crf"] == 38
    assert "versus ordinary HQ" in choices["av1_railway720_hq_lowmem"]["comparison"]
    assert "not a guarantee versus x265" in choices["av1_railway720_hq_lowmem"]["comparison"]
    lowmem = choices["av1_railway720_hq_lowmem"]["comparison"]
    assert "180s mixed" in lowmem and "46% less time" in lowmem and "7% smaller" in lowmem
    assert "158 MiB" in lowmem and "LP2" in lowmem and "5% less time" in lowmem
    assert "one of 900" in lowmem and "lost >2 VMAF points" in lowmem
    assert "not a production prediction" in info["caveat"]


@pytest.mark.parametrize("name", ["av1_railway720", "av1_railway720_hq", "av1_railway720_hq_lowmem"])
def test_secondary_advice_respects_modified_or_deleted_stock_profiles(name):
    for entry in (None, {"custom": True, **BUILTINS[name]}, {"command": "ffmpeg altered"}):
        loaded = dict(BUILTINS)
        if entry is None:
            del loaded[name]
        else:
            loaded[name] = entry
        info = media_profile._measured_av1_alternative(profile(), "general", loaded, BUILTINS)
        assert info["preset"] == "av1_railway720_fast"
        assert name not in {item["preset"] for item in info["other_presets"]}


def test_uhd_does_not_get_1080p_specific_secondary_advice():
    info = media_profile._measured_av1_alternative(
        profile(3840, 2160, "hevc"), "general", BUILTINS, BUILTINS,
    )
    assert [p["preset"] for p in info["other_presets"]] == ["av1_railway720_fast"]
    deep = media_profile._measured_av1_alternative(
        profile(3840, 2160, "hevc", "yuv420p10le", 10), "general", BUILTINS, BUILTINS,
    )
    assert deep["preset"] == "av1_railway720_fast"
    assert not deep.get("other_presets")


def test_uhd8_deleted_or_modified_stock_reverts_to_existing_optional_fast_advice():
    for entry in (None, {"custom": True, **BUILTINS["av1_railway720_uhd8"]}):
        loaded = dict(BUILTINS)
        if entry is None:
            del loaded["av1_railway720_uhd8"]
        else:
            loaded["av1_railway720_uhd8"] = entry
        info = media_profile._measured_av1_alternative(profile(3840, 2160, "hevc"), "general", loaded, BUILTINS)
        assert info["preset"] == "av1_railway720_fast"
        assert not info.get("other_presets")



def test_portrait_advice_reports_longer_30fps_benchmark():
    info = media_profile._measured_av1_alternative(profile(2160, 3840), "general", BUILTINS, BUILTINS)
    assert info["preset"] == "av1_railway720"
    assert "60s" in info["comparison"] and "45% smaller" in info["comparison"]
    assert "no sampled frame lost >1" in info["comparison"]


@pytest.mark.parametrize("fps", [23.976, 24, 25, 29])
def test_1080p_advice_does_not_extrapolate_favorable_30fps_quality(fps):
    assert media_profile._measured_av1_alternative(
        profile(fps=fps), "general", BUILTINS, BUILTINS,
    ) is None
    # The caution is about this quality evidence, not generic UHD admission
    # or the operator's ability to explicitly choose a stock preset.
    assert all(name in BUILTINS for name in ("av1_railway720", "av1_railway720_fast", "av1_railway720_hq"))


def test_30fps_av1_advice_explicitly_reports_unfavorable_independent_fixture():
    info = media_profile._measured_av1_alternative(profile(fps=29.97), "general", BUILTINS, BUILTINS)
    assert info["preset"] == "av1_railway720_fast"
    assert "independent 24fps" in info["caveat"] and "lower mean and per-frame VMAF" in info["caveat"]
    assert "before switching" in info["caveat"]
    assert media_profile._measured_av1_alternative(
        profile(3840, 2160, "hevc", fps=24), "general", BUILTINS, BUILTINS,
    )["preset"] == "av1_railway720_uhd8"


def test_measured_30fps_advice_reports_source_dependent_quality_losses():
    info = media_profile._measured_av1_alternative(profile(), "general", BUILTINS, BUILTINS)
    assert info["preset"] == "av1_railway720_fast"
    assert "independent 30fps" in info["comparison"]
    assert "17/120" in info["comparison"] and "lower mean VMAF" in info["comparison"]
    hq = next(item for item in info["other_presets"] if item["preset"] == "av1_railway720_hq")
    assert "10/120" in hq["comparison"]
    assert "not a production prediction" in info["caveat"]


def hd_hevc10_profile(**changes):
    return dict(profile(codec="hevc", pix="yuv420p10le", depth=10),
                color_space="bt709", color_primaries="bt709", color_transfer="bt709") | changes


def test_hd_hevc10_advice_reports_quality_and_speed_tradeoffs():
    info = media_profile._measured_av1_alternative(hd_hevc10_profile(), "general", BUILTINS, BUILTINS)
    assert info["preset"] == "av1_railway720_hq_lowmem" and info["crf"] == 38
    assert "60s" in info["comparison"] and "42% less time" in info["comparison"]
    assert "2.8% smaller" in info["comparison"] and "5.6% larger" in info["comparison"]
    assert "2/150" in info["comparison"] and "no sampled frame lost >2" in info["comparison"]
    fast = next(item for item in info["other_presets"] if item["preset"] == "av1_railway720_fast")
    assert "15/300" in fast["comparison"] and "9/150" in fast["comparison"]
    assert "9.6% smaller" in fast["comparison"]
    assert "not a production prediction" in info["caveat"]
    assert "independent 24fps" not in info["caveat"]


@pytest.mark.parametrize("changes", [
    {"fps": 24}, {"fps": 60}, {"color_space": None}, {"color_space": "bt2020nc"},
    {"color_transfer": "smpte2084"}, {"color_primaries": "bt2020"}, {"is_hdr": True},
    {"rotation": 90}, {"video_streams": []}, {"vcodec": "h264"},
])
def test_hd_hevc10_advice_does_not_extrapolate_source(changes):
    assert media_profile._measured_av1_alternative(
        hd_hevc10_profile(**changes), "general", BUILTINS, BUILTINS,
    ) is None


def test_hd_hevc10_advice_respects_custom_or_deleted_stock():
    loaded = dict(BUILTINS)
    loaded["av1_railway720_hq_lowmem"] = {**BUILTINS["av1_railway720_hq_lowmem"], "custom": True}
    assert media_profile._measured_av1_alternative(
        hd_hevc10_profile(), "general", loaded, BUILTINS,
    ) is None
    loaded = dict(BUILTINS)
    del loaded["av1_railway720_fast"]
    info = media_profile._measured_av1_alternative(hd_hevc10_profile(), "general", loaded, BUILTINS)
    assert info["preset"] == "av1_railway720_hq_lowmem" and not info.get("other_presets")


@pytest.mark.asyncio
async def test_real_hd_hevc10_inspector_advice_is_optional(monkeypatch, tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "neutral.mkv"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=c=gray:s=1920x1080:r=30", "-frames:v", "4",
                    "-c:v", "libx265", "-preset", "ultrafast", "-threads", "1",
                    "-x265-params", "pools=1:frame-threads=1:colorprim=bt709:transfer=bt709:colormatrix=bt709",
                    "-pix_fmt", "yuv420p10le", str(source)], check=True,
                   capture_output=True, timeout=25)
    monkeypatch.setattr(preset_utils, "load_presets", lambda: BUILTINS)
    monkeypatch.setattr(analytics_utils, "recommend", lambda *args: None)
    report = await media_profile.build_media_inspection(str(source), filename="neutral.mkv")
    assert report["recommendation"]["preset"] == "hevc720_10bit"
    assert report["recommendation"]["av1_alternative"]["preset"] == "av1_railway720_hq_lowmem"
    assert "AV1 alternative (optional)" in report["html"]
    assert "not a production prediction" in report["html"]
    assert "15/300" in report["html"]
