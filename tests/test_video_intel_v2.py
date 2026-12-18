"""Stage 1 tests: Quality Guard (min_ssim_guard), Visual Restore, Smart Audio Optimizer, and Settings."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import audio_utils, intel_settings, quality_utils, video_filters
from bot.workers.encoders import encode
from bot.workers.handlers import settings as settings_mod


def test_stage1_settings_validation_video_tab_and_profile_preservation(monkeypatch):
    # Defaults
    assert intel_settings.DEFAULTS["quality_guard_enabled"] is False
    assert intel_settings.DEFAULTS["min_ssim_threshold"] == pytest.approx(0.93)
    assert intel_settings.DEFAULTS["visual_restore"] == "off"
    assert intel_settings.DEFAULTS["smart_audio_mode"] == "off"
    assert intel_settings.DEFAULTS["chapter_skip_frames"] is True
    assert intel_settings.DEFAULTS["anilist_video_cover"] is False

    # Validation checks
    assert intel_settings.validate("quality_guard_enabled", "on") is True
    assert intel_settings.validate("min_ssim_threshold", "0.85") == pytest.approx(0.85)
    assert intel_settings.validate("min_ssim_threshold", "0.98") == pytest.approx(0.98)
    with pytest.raises(ValueError):
        intel_settings.validate("min_ssim_threshold", "0.84")
    with pytest.raises(ValueError):
        intel_settings.validate("min_ssim_threshold", "0.99")

    for mode in ("off", "auto", "anime_deband", "denoise"):
        assert intel_settings.validate("visual_restore", mode) == mode
    with pytest.raises(ValueError):
        intel_settings.validate("visual_restore", "sharpen")

    for mode in ("off", "auto", "opus", "aac"):
        assert intel_settings.validate("smart_audio_mode", mode) == mode
    with pytest.raises(ValueError):
        intel_settings.validate("smart_audio_mode", "mp3")

    # All 6 appear in the Telegram /settings Video tab
    for key in (
        "quality_guard_enabled",
        "min_ssim_threshold",
        "visual_restore",
        "smart_audio_mode",
        "chapter_skip_frames",
        "anilist_video_cover",
    ):
        assert settings_mod.intel_group(key) == "video"

    # chapter_skip_frames & anilist_video_cover are preserved across profile switches
    monkeypatch.setattr(settings_mod, "save_settings_store", lambda *a, **kw: None)
    monkeypatch.setattr(_bot, "chapter_skip_frames", False)
    monkeypatch.setattr(_bot, "anilist_video_cover", True)
    settings_mod.apply_profile("railway_balanced")
    assert _bot.chapter_skip_frames is False
    assert _bot.anilist_video_cover is True


async def test_min_ssim_guard_retry_picks_higher_ssim_and_caps_at_one(
    monkeypatch, tmp_path
):
    src = tmp_path / "source.mkv"
    out = tmp_path / "encoded.mkv"
    src.write_bytes(b"source-data")
    out.write_bytes(b"original-output")

    executed_cmds: list[list[str]] = []

    async def fake_execute(args, candidate):
        executed_cmds.append(list(args))
        Path(candidate).write_bytes(b"retried-better-output")

    # Initial SSIM 0.89 (< 0.93), retry improves to 0.95 (>= 0.93)
    ssim_seq = iter([{"ssim": 0.89, "psnr": 34.0}, {"ssim": 0.95, "psnr": 40.0}])
    monkeypatch.setattr(quality_utils, "metrics", AsyncMock(side_effect=lambda *a, **kw: next(ssim_seq)))
    monkeypatch.setattr(quality_utils, "sanity", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(quality_utils, "invalidate_media_profile", lambda _p: None)

    cmd = ["ffmpeg", "-i", str(src), "-c:v", "libx265", "-crf", "26", str(out)]
    policies = {
        "quality_guard_enabled": True,
        "min_ssim_threshold": 0.93,
        "prefetch_max_ram_pct": 80,
    }
    info: dict = {}

    res = await quality_utils.min_ssim_guard(
        str(src), str(out), 60.0, info, policies, cmd, fake_execute, ram_pct=45.0
    )
    assert res["triggered"] is True
    assert res["retried"] is True
    assert res["kept_retry"] is True
    assert info["quality_retry"] is True
    assert info["quality_below_threshold"] is False
    assert info["ssim"] == pytest.approx(0.95)
    assert out.read_bytes() == b"retried-better-output"
    assert len(executed_cmds) == 1
    assert executed_cmds[0][executed_cmds[0].index("-crf") + 1] == "24"

    # Calling again on the same job must NOT retry a second time
    info["ssim"] = 0.88
    res2 = await quality_utils.min_ssim_guard(
        str(src), str(out), 60.0, info, policies, cmd, fake_execute, ram_pct=45.0
    )
    assert res2["retried"] is False
    assert res2["reason"] == "already_retried"
    assert len(executed_cmds) == 1


async def test_min_ssim_guard_keeps_original_when_retry_worse_and_clamps_crf_16(
    monkeypatch, tmp_path
):
    src = tmp_path / "src.mkv"
    out = tmp_path / "out.mkv"
    src.write_bytes(b"src")
    out.write_bytes(b"original-bytes")

    seen_crfs: list[str] = []

    async def fake_execute(args, candidate):
        seen_crfs.append(args[args.index("-crf") + 1])
        Path(candidate).write_bytes(b"worse-retry-bytes")

    # Initial SSIM 0.90, retry drops to 0.88 -> must keep original and flag below_threshold
    ssim_seq = iter([{"ssim": 0.90, "psnr": 35.0}, {"ssim": 0.88, "psnr": 33.0}])
    monkeypatch.setattr(quality_utils, "metrics", AsyncMock(side_effect=lambda *a, **kw: next(ssim_seq)))
    monkeypatch.setattr(quality_utils, "sanity", AsyncMock(return_value=(True, None)))

    cmd = ["ffmpeg", "-i", str(src), "-c:v", "libx265", "-crf", "17", str(out)]
    policies = {"quality_guard_enabled": True, "min_ssim_threshold": 0.93, "prefetch_max_ram_pct": 85}
    info: dict = {}

    res = await quality_utils.min_ssim_guard(
        str(src), str(out), 60.0, info, policies, cmd, fake_execute, ram_pct=30.0
    )
    assert res["retried"] is True
    assert res["kept_retry"] is False
    assert seen_crfs == ["16"]  # clamped to floor 16
    assert out.read_bytes() == b"original-bytes"
    assert info["quality_retry"] is True
    assert info["quality_below_threshold"] is True


async def test_min_ssim_guard_skips_remux_cancelled_and_high_ram(monkeypatch, tmp_path):
    src = tmp_path / "src.mkv"
    out = tmp_path / "out.mkv"
    src.write_bytes(b"src")
    out.write_bytes(b"out")

    exec_mock = AsyncMock()
    monkeypatch.setattr(
        quality_utils, "metrics", AsyncMock(return_value={"ssim": 0.86, "psnr": 30.0})
    )
    cmd = ["ffmpeg", "-i", str(src), "-c:v", "libx265", "-crf", "26", str(out)]
    policies = {"quality_guard_enabled": True, "min_ssim_threshold": 0.93, "prefetch_max_ram_pct": 80}

    # Remuxed -> never triggers
    r_remux = await quality_utils.min_ssim_guard(
        str(src), str(out), 60.0, {}, policies, cmd, exec_mock, remuxed=True, ram_pct=20.0
    )
    assert r_remux["triggered"] is False

    # Cancelled -> never triggers
    r_cancel = await quality_utils.min_ssim_guard(
        str(src), str(out), 60.0, {}, policies, cmd, exec_mock, cancelled=True, ram_pct=20.0
    )
    assert r_cancel["triggered"] is False

    # High container RAM -> skips retry cleanly
    info_ram: dict = {}
    r_ram = await quality_utils.min_ssim_guard(
        str(src), str(out), 60.0, info_ram, policies, cmd, exec_mock, ram_pct=84.5
    )
    assert r_ram["retried"] is False
    assert r_ram["reason"] == "high_ram"
    assert info_ram["quality_below_threshold"] is True
    exec_mock.assert_not_awaited()


def test_visual_restore_filter_and_command_injection():
    assert video_filters.build_visual_restore_filter("off", "anime") is None
    assert video_filters.build_visual_restore_filter("anime_deband") == "gradfun=strength=1.2:radius=8"
    assert video_filters.build_visual_restore_filter("denoise") == "hqdn3d=1.5:1.5:6:6"
    assert video_filters.build_visual_restore_filter("auto", "anime") == "gradfun=strength=1.2:radius=8"
    assert video_filters.build_visual_restore_filter("auto", "live_action") == "hqdn3d=1.5:1.5:6:6"
    assert video_filters.build_visual_restore_filter("auto", "film") == "hqdn3d=1.5:1.5:6:6"
    assert video_filters.build_visual_restore_filter("auto", "screencast") is None

    # Injects cleanly alongside existing crop/scale chain without breaking ordering
    base_cmd = [
        "ffmpeg", "-i", "in.mkv", "-vf", "crop=1920:800:0:140,scale=-2:720",
        "-c:v", "libx265", "-crf", "26", "out.mkv",
    ]
    out_cmd, note = encode.apply_visual_restore(base_cmd, mode="auto", category="anime")
    assert note is not None and "deband" in note
    vf = out_cmd[out_cmd.index("-vf") + 1]
    assert vf == "crop=1920:800:0:140,scale=-2:720,gradfun=strength=1.2:radius=8"

    # Never duplicates when user already passed gradfun/deband/hqdn3d
    dup_cmd, dup_note = encode.apply_visual_restore(out_cmd, mode="anime_deband")
    assert dup_note is None and dup_cmd == out_cmd

    # Skips stream copy
    copy_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "out.mkv"]
    same_cmd, copy_note = encode.apply_visual_restore(copy_cmd, mode="denoise")
    assert copy_note is None and same_cmd == copy_cmd


def test_optimize_audio_args_auto_opus_aac_and_override():
    base = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "aac", "-b:a", "192k", "out.mkv"]

    # Efficient Opus stereo (<=128k) in auto mode -> stream copy
    res_copy, note = audio_utils.optimize_audio_args(
        base, [{"codec_name": "opus", "channels": 2, "bit_rate": "96000"}], mode="auto"
    )
    assert note is not None and "copy" in note
    assert res_copy[res_copy.index("-c:a") + 1] == "copy"
    assert "-b:a" not in res_copy
    assert res_copy[-1] == "out.mkv"

    # Efficient AAC 5.1 (<=256k) in auto mode -> stream copy
    res_aac_copy, note2 = audio_utils.optimize_audio_args(
        base, [{"codec_name": "aac", "channels": 6, "bit_rate": "224000"}], mode="auto"
    )
    assert note2 is not None and "copy" in note2
    assert res_aac_copy[res_aac_copy.index("-c:a") + 1] == "copy"

    # Bloated FLAC 5.1 in auto mode -> libopus 192k + mapping_family 1
    res_opus51, note3 = audio_utils.optimize_audio_args(
        base, [{"codec_name": "flac", "channels": 6, "bit_rate": "1800000"}], mode="auto"
    )
    assert note3 is not None and "libopus 192k" in note3
    assert res_opus51[res_opus51.index("-c:a") + 1] == "libopus"
    assert res_opus51[res_opus51.index("-b:a") + 1] == "192k"
    assert res_opus51[res_opus51.index("-mapping_family") + 1] == "1"

    # TrueHD stereo in aac mode -> aac 128k
    res_aac, note4 = audio_utils.optimize_audio_args(
        base, [{"codec_name": "truehd", "channels": 2, "bit_rate": "2400000"}], mode="aac"
    )
    assert note4 is not None and "aac 128k" in note4
    assert res_aac[res_aac.index("-c:a") + 1] == "aac"
    assert res_aac[res_aac.index("-b:a") + 1] == "128k"

    # AC3 > 384k stereo in opus mode -> libopus 96k
    res_ac3, note5 = audio_utils.optimize_audio_args(
        base, [{"codec_name": "ac3", "channels": 2, "bit_rate": "640000"}], mode="opus"
    )
    assert note5 is not None and "libopus 96k" in note5
    assert res_ac3[res_ac3.index("-b:a") + 1] == "96k"

    # Explicit user override or mode=off leaves command untouched
    same, n_ovr = audio_utils.optimize_audio_args(
        base,
        [{"codec_name": "dts", "channels": 6, "bit_rate": "1536000"}],
        mode="auto",
        explicit_audio_override=True,
    )
    assert n_ovr is None and same == base
    same2, n_off = audio_utils.optimize_audio_args(
        base, [{"codec_name": "flac", "channels": 2, "bit_rate": "900000"}], mode="off"
    )
    assert n_off is None and same2 == base
