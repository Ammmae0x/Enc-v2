"""Unit tests for Stage 3 standalone modules:
- P10: EBU R128 2-pass audio loudness normalization (`bot/utils/audio_utils.py`)
- P12: Subtitle burn-in text & bitmap overlay (`bot/utils/sub_utils.py`)
- P12: Objective (SSIM/PSNR/VMAF) + Pillow 2x2 visual comparison (`bot/utils/compare_utils.py`)
- P18: Portable UTF-8 JSON queue & config backup/restore (`bot/utils/backup_utils.py`)
"""

from __future__ import annotations

import json
import math
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from bot.config import _bot
from bot.utils import audio_utils, backup_utils, compare_utils, preset_utils, sub_utils
from bot.workers.auto import transcode
from bot.workers.handlers import queue as queue_handler

# ======================================================================
# P10: EBU R128 2-Pass Audio Loudness Normalization
# ======================================================================


_SAMPLE_LOUDNORM_STDERR = """
[Parsed_loudnorm_0 @ 0x55a]
{
\t"input_i" : "-23.40",
\t"input_tp" : "-4.12",
\t"input_lra" : "8.50",
\t"input_thresh" : "-34.20",
\t"output_i" : "-16.01",
\t"output_tp" : "-1.50",
\t"output_lra" : "7.80",
\t"output_thresh" : "-26.90",
\t"normalization_type" : "dynamic",
\t"target_offset" : "0.15"
}
"""


def test_parse_loudness_json_valid_and_silent():
    parsed = audio_utils.parse_loudness_json(_SAMPLE_LOUDNORM_STDERR)
    assert parsed is not None
    assert parsed["input_i"] == pytest.approx(-23.40)
    assert parsed["input_tp"] == pytest.approx(-4.12)
    assert parsed["input_lra"] == pytest.approx(8.50)
    assert parsed["input_thresh"] == pytest.approx(-34.20)
    assert parsed["target_offset"] == pytest.approx(0.15)
    assert parsed["target_i"] == pytest.approx(-16.0)

    silent_stderr = """
    {
        "input_i" : "-inf",
        "input_tp" : "-inf",
        "input_lra" : "0.00",
        "input_thresh" : "-inf",
        "target_offset" : "inf"
    }
    """
    assert audio_utils.parse_loudness_json(silent_stderr) is None
    assert audio_utils.parse_loudness_json("no json here") is None


def test_build_loudnorm_filter_linear_pass2():
    stats = audio_utils.parse_loudness_json(_SAMPLE_LOUDNORM_STDERR)
    assert stats is not None
    flt = audio_utils.build_loudnorm_filter(stats, linear=True)
    assert flt.startswith("loudnorm=I=-16:TP=-1.5:LRA=11:")
    assert "measured_I=-23.40" in flt
    assert "measured_TP=-4.12" in flt
    assert "measured_LRA=8.50" in flt
    assert "measured_thresh=-34.20" in flt
    assert "offset=0.15" in flt
    assert "linear=true" in flt

    with pytest.raises(ValueError):
        audio_utils.build_loudnorm_filter({"input_i": float("nan")})


async def test_analyze_loudness_invokes_pass1_json(tmp_path, monkeypatch):
    fake_vid = tmp_path / "clip.mkv"
    fake_vid.write_bytes(b"fake")
    captured = {}

    async def _fake_exec(argv, **kwargs):
        captured["argv"] = list(argv)
        return 0, "", _SAMPLE_LOUDNORM_STDERR

    monkeypatch.setattr(audio_utils, "run_subprocess_exec", _fake_exec)
    stats = await audio_utils.analyze_loudness(str(fake_vid))
    assert stats is not None
    assert stats["input_i"] == pytest.approx(-23.40)
    argv = captured["argv"]
    assert "-af" in argv
    af_val = argv[argv.index("-af") + 1]
    assert "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json" == af_val
    assert "-f" in argv and "null" in argv


def test_apply_loudnorm_injects_and_handles_audio_copy():
    stats = audio_utils.parse_loudness_json(_SAMPLE_LOUDNORM_STDERR)
    assert stats is not None

    # 1. Normal AAC encode -> injects linear loudnorm
    cmd_aac = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "aac", "-b:a", "128k", "out.mkv", "-y"]
    out_cmd, note = audio_utils.apply_loudnorm_to_ffmpeg_cmd(cmd_aac, stats)
    assert note is not None and "R128" in note
    assert "-af" in out_cmd
    af_val = out_cmd[out_cmd.index("-af") + 1]
    assert "loudnorm=" in af_val and "linear=true" in af_val
    assert out_cmd.index("-af") < out_cmd.index("out.mkv")

    # 2. Existing -af -> appends cleanly
    cmd_af = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-c:a", "aac", "-af", "aresample=48000", "out.mp4"]
    out_af, note_af = audio_utils.apply_loudnorm_to_ffmpeg_cmd(cmd_af, stats)
    assert note_af is not None
    assert out_af[out_af.index("-af") + 1].startswith("aresample=48000,loudnorm=")

    # 3. -c:a copy skipped by default
    cmd_copy = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "copy", "out.mkv"]
    skipped, note_skip = audio_utils.apply_loudnorm_to_ffmpeg_cmd(cmd_copy, stats, force_reencode_audio=False)
    assert note_skip is None
    assert skipped == cmd_copy

    # 4. -c:a copy rewritten to stereo AAC or Opus when forced
    forced_aac, note_fa = audio_utils.apply_loudnorm_to_ffmpeg_cmd(
        cmd_copy, stats, force_reencode_audio=True, fallback_codec="aac", fallback_bitrate="192k"
    )
    assert note_fa is not None and "aac 2ch" in note_fa
    assert forced_aac[forced_aac.index("-c:a") + 1] == "aac"
    assert forced_aac[forced_aac.index("-ac") + 1] == "2"
    assert forced_aac[forced_aac.index("-b:a") + 1] == "192k"
    assert "-af" in forced_aac

    forced_opus, note_fo = audio_utils.apply_loudnorm_to_ffmpeg_cmd(
        cmd_copy, stats, force_reencode_audio=True, fallback_codec="opus", fallback_bitrate="128k"
    )
    assert note_fo is not None and "libopus 2ch" in note_fo
    assert forced_opus[forced_opus.index("-c:a") + 1] == "libopus"
    assert forced_opus[forced_opus.index("-ac") + 1] == "2"

    # 5. -an skipped
    cmd_an = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-an", "out.mp4"]
    out_an, note_an = audio_utils.apply_loudnorm_to_ffmpeg_cmd(cmd_an, stats, force_reencode_audio=True)
    assert note_an is None and out_an == cmd_an


def test_parse_norm_flag_and_args():
    assert audio_utils.parse_norm_flag(None) is None
    assert audio_utils.parse_norm_flag("off") is None
    cfg_auto = audio_utils.parse_norm_flag(True)
    assert cfg_auto["enabled"] is True and cfg_auto["force_reencode_audio"] is False
    cfg_opus = audio_utils.parse_norm_flag("opus")
    assert cfg_opus["force_reencode_audio"] is True and cfg_opus["codec"] == "libopus"

    opts, pos = audio_utils.parse_norm_args("-i -14 -tp -1.0 -lra 9 -c opus -stereo https://example.com/v.mkv")
    assert opts.target_i == pytest.approx(-14.0)
    assert opts.target_tp == pytest.approx(-1.0)
    assert opts.target_lra == pytest.approx(9.0)
    assert opts.codec == "libopus"
    assert opts.bitrate == "128k"
    assert opts.channels == 2
    assert pos == ["https://example.com/v.mkv"]

    with pytest.raises(ValueError):
        audio_utils.parse_norm_args("-i -99")


async def test_normalize_audio_remux_end_to_end(tmp_path, monkeypatch):
    src = tmp_path / "movie.mkv"
    src.write_bytes(b"video-data")
    work_dir = tmp_path / "work"
    calls = []

    monkeypatch.setattr(
        audio_utils,
        "probe_media_details",
        AsyncMock(return_value={"duration": 120.0, "has_audio": True}),
    )

    async def _fake_exec(argv, **kwargs):
        calls.append(list(argv))
        if len(calls) == 1:
            return 0, "", _SAMPLE_LOUDNORM_STDERR
        out_p = argv[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"normalized-video-bytes")
        return 0, "", ""

    monkeypatch.setattr(audio_utils, "run_subprocess_exec", _fake_exec)
    out_path, stats = await audio_utils.normalize_audio_remux(
        str(src), str(work_dir), audio_utils.NormOptions(codec="aac", bitrate="192k")
    )
    assert os.path.isfile(out_path)
    assert out_path.endswith("_[norm].mkv")
    assert stats["input_i"] == pytest.approx(-23.40)
    assert len(calls) == 2
    pass2 = calls[1]
    assert "-c:v" in pass2 and pass2[pass2.index("-c:v") + 1] == "copy"
    assert "-af" in pass2 and "linear=true" in pass2[pass2.index("-af") + 1]


# ======================================================================
# P12: Subtitle Burn-In (/hardsub & -hardsub)
# ======================================================================


def test_escape_ffmpeg_sub_path():
    raw = r"C:\temp\[SubGroup] Re:Zero's, part;final.ass"
    escaped = sub_utils.escape_ffmpeg_sub_path(raw)
    assert escaped.startswith("C\\\\:/temp/\\[SubGroup\\]")
    assert "Re\\\\:Zero" in escaped
    assert "\\\\\\'" in escaped
    assert "\\," in escaped
    assert "\\;" in escaped


def test_select_subtitle_stream_variants():
    streams = [
        {"index": 2, "codec_name": "subrip", "tags": {"language": "eng", "title": "English"}, "disposition": {"default": 0}},
        {"index": 3, "codec_name": "ass", "tags": {"language": "ara", "title": "Arabic Full"}, "disposition": {"default": 1}},
        {"index": 4, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "jpn", "title": "JP BluRay"}, "disposition": {"default": 0}},
    ]
    # Auto prefers default track
    s_auto = sub_utils.select_subtitle_stream(streams, None)
    assert s_auto is not None and s_auto["sub_rel_index"] == 1 and s_auto["language"] == "ara"

    # Relative index
    s_idx0 = sub_utils.select_subtitle_stream(streams, "0")
    assert s_idx0 is not None and s_idx0["codec_name"] == "subrip"

    # Absolute stream index fallback (stream index 4 -> PGS)
    s_abs = sub_utils.select_subtitle_stream(streams, "4")
    assert s_abs is not None and s_abs["is_bitmap"] is True and s_abs["sub_rel_index"] == 2

    # ISO-639-1 language alias (`ar` -> `ara`, `en` -> `eng`, `ja` -> `jpn`)
    s_ar = sub_utils.select_subtitle_stream(streams, "ar")
    assert s_ar is not None and s_ar["sub_rel_index"] == 1
    s_en = sub_utils.select_subtitle_stream(streams, "en")
    assert s_en is not None and s_en["sub_rel_index"] == 0
    s_ja = sub_utils.select_subtitle_stream(streams, "ja")
    assert s_ja is not None and s_ja["is_bitmap"] is True

    # Title match & miss
    s_title = sub_utils.select_subtitle_stream(streams, "bluray")
    assert s_title is not None and s_title["sub_rel_index"] == 2
    assert sub_utils.select_subtitle_stream(streams, "spa") is None


def test_inject_hardsub_text_and_bitmap_strips_soft_sub_maps():
    base_cmd = [
        "ffmpeg", "-i", "in.mkv",
        "-c:v", "libx265", "-crf", "24",
        "-map", "0:v", "-map", "0:a", "-map", "0:s?",
        "-c:a", "aac", "-c:s", "copy",
        "-disposition:s", "0",
        "out.mkv", "-y",
    ]

    # 1. Text subtitle injection
    txt_cmd, txt_note = sub_utils.inject_hardsub_into_ffmpeg_cmd(
        base_cmd, sub_path="/tmp/work/ep.ass", fonts_dir="/tmp/work/fonts"
    )
    assert txt_note is not None
    assert "-vf" in txt_cmd
    vf_val = txt_cmd[txt_cmd.index("-vf") + 1]
    assert "subtitles=filename=/tmp/work/ep.ass:fontsdir=/tmp/work/fonts" == vf_val
    assert "0:s?" not in txt_cmd
    assert "-c:s" not in txt_cmd
    assert "-disposition:s" not in txt_cmd
    assert "-map" in txt_cmd and "0:v" in txt_cmd and "0:a" in txt_cmd

    # 2. Bitmap PGS/DVD subtitle overlay injection
    bmp_cmd, bmp_note = sub_utils.inject_hardsub_into_ffmpeg_cmd(
        base_cmd, bitmap_sub_rel_idx=1
    )
    assert bmp_note is not None and "bitmap" in bmp_note.lower()
    assert "-filter_complex" in bmp_cmd
    fc_val = bmp_cmd[bmp_cmd.index("-filter_complex") + 1]
    assert "[0:s:1]" in fc_val and "overlay=" in fc_val and "[vsub]" in fc_val
    assert "[vsub]" in bmp_cmd  # -map 0:v rewired to [vsub]
    assert "0:s?" not in bmp_cmd
    assert "-c:s" not in bmp_cmd

    # 3. Bitmap sub when no -map existed preserves audio (-map 0:a?)
    nomap_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "out.mp4"]
    bmp_nomap, _ = sub_utils.inject_hardsub_into_ffmpeg_cmd(nomap_cmd, bitmap_sub_rel_idx=0)
    assert "[vsub]" in bmp_nomap
    assert "0:a?" in bmp_nomap

    # 4. -c:v copy refuses burn-in cleanly
    copy_cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "out.mkv"]
    out_copy, note_copy = sub_utils.inject_hardsub_into_ffmpeg_cmd(copy_cmd, sub_path="/tmp/a.srt")
    assert note_copy is None and out_copy == copy_cmd


async def test_run_standalone_hardsub_cleans_temp_dir_on_success_and_failure(tmp_path, monkeypatch):
    video = tmp_path / "anime.mkv"
    video.write_bytes(b"mkv")
    work_dir = tmp_path / "work"
    dumped_cwds = []

    async def _fake_cwd_exec(argv, *, cwd, timeout=60.0):
        dumped_cwds.append(cwd)
        assert "-dump_attachment:t" in argv
        # Simulate an extracted font attachment
        with open(os.path.join(cwd, "ArabicFont.ttf"), "wb") as fh:
            fh.write(b"TTF")
        return 1, "", "At least one output file must be specified"

    async def _fake_exec(argv, **kwargs):
        out_p = argv[-1]
        with open(out_p, "wb") as fh:
            fh.write(b"hardsub-data")
        return 0, "", ""

    monkeypatch.setattr(sub_utils, "_run_subprocess_in_cwd", _fake_cwd_exec)
    monkeypatch.setattr(sub_utils, "run_subprocess_exec", _fake_exec)
    monkeypatch.setattr(
        sub_utils,
        "probe_media_details",
        AsyncMock(
            return_value={
                "duration": 60.0,
                "subtitle_streams": [
                    {"index": 2, "codec_name": "ass", "tags": {"language": "ara", "title": "Arabic"}, "disposition": {"default": 1}}
                ],
            }
        ),
    )

    out_path, meta = await sub_utils.run_standalone_hardsub(
        str(video), str(work_dir), sub_utils.HardsubOptions(selector="ar")
    )
    assert os.path.isfile(out_path)
    assert meta["language"] == "ara"
    assert dumped_cwds
    # Font extraction temp directory MUST be cleaned in finally:
    assert not os.path.exists(os.path.dirname(dumped_cwds[0]))

    # Now verify cleanup even when FFmpeg fails
    async def _failing_exec(argv, **kwargs):
        if argv[-1].endswith(".ass"):
            with open(argv[-1], "wb") as fh:
                fh.write(b"[Script Info]\n")
            return 0, "", ""
        return 1, "", "simulated filter error"

    monkeypatch.setattr(sub_utils, "run_subprocess_exec", _failing_exec)
    with pytest.raises(RuntimeError, match="hardsub failed"):
        await sub_utils.run_standalone_hardsub(str(video), str(work_dir))

    leftover_extracts = [p for p in os.listdir(work_dir) if p.startswith("sub_extract_")]
    assert leftover_extracts == []


# ======================================================================
# P12: Objective + Visual Quality Comparison (/compare)
# ======================================================================


def test_compare_metric_parsers_and_timestamps():
    stderr_all = (
        "[Parsed_ssim_4 @ 0x1] SSIM Y:0.985123 (18.27) U:0.991234 (20.57) V:0.992345 (21.16) All:0.987321 (18.97)\n"
        "[Parsed_psnr_5 @ 0x2] PSNR y:42.15 u:45.87 v:46.12 average:43.21 min:38.50 max:49.10\n"
        "[Parsed_libvmaf_6 @ 0x3] VMAF score: 94.521301\n"
    )
    assert compare_utils.parse_ssim_stderr(stderr_all) == pytest.approx(0.987321)
    assert compare_utils.parse_psnr_stderr(stderr_all) == pytest.approx(43.21)
    assert compare_utils.parse_vmaf_stderr(stderr_all) == pytest.approx(94.521301)

    assert math.isinf(compare_utils.parse_psnr_stderr("PSNR y:inf u:inf v:inf average:inf min:inf max:inf"))

    # 3x 4s windows at 20%, 50%, 80%
    wins = compare_utils.compute_compare_timestamps(100.0, clip_seconds=4.0)
    assert len(wins) == 3
    assert [w[2] for w in wins] == [20, 50, 80]
    assert all(w[1] == pytest.approx(4.0) for w in wins)
    assert wins[0][0] == pytest.approx(18.0)
    assert wins[1][0] == pytest.approx(48.0)
    assert wins[2][0] == pytest.approx(78.0)

    # Very short clip clamps cleanly
    short_wins = compare_utils.compute_compare_timestamps(3.0, clip_seconds=4.0)
    assert len(short_wins) == 1
    assert short_wins[0][0] == 0.0 and short_wins[0][1] == pytest.approx(3.0)


async def test_check_libvmaf_detection(monkeypatch):
    compare_utils.reset_compare_state()
    monkeypatch.setattr(
        compare_utils,
        "run_subprocess_exec",
        AsyncMock(return_value=(0, " ... libvmaf   VV->V  Calculate VMAF score ...", "")),
    )
    assert await compare_utils.check_libvmaf_available() is True

    compare_utils.reset_compare_state()
    monkeypatch.setattr(
        compare_utils,
        "run_subprocess_exec",
        AsyncMock(return_value=(0, " ... ssim   VV->V\n ... psnr   VV->V\n", "")),
    )
    assert await compare_utils.check_libvmaf_available() is False


def test_render_compare_png_closes_all_pillow_images(tmp_path, monkeypatch):
    # Create synthetic Source (1280x720) and Encoded (640x360) frame pairs
    pairs = []
    for idx, (ts, pct) in enumerate([(20.0, 20), (80.0, 80)], start=1):
        sp = tmp_path / f"src_{idx}.png"
        ep = tmp_path / f"enc_{idx}.png"
        im_s = Image.new("RGB", (640, 360), (40 * idx, 120, 200))
        im_e = Image.new("RGB", (320, 180), (40 * idx + 5, 118, 195))
        try:
            im_s.save(sp, "PNG")
            im_e.save(ep, "PNG")
        finally:
            im_s.close()
            im_e.close()
        pairs.append((ts, pct, str(sp), str(ep)))

    # Track every Image created/opened inside render_compare_png and verify .close() is called on all
    tracked: list[tuple[int, bool]] = []
    closed_ids: set[int] = set()
    orig_close = Image.Image.close
    orig_open = Image.open
    orig_new = Image.new
    orig_alpha = Image.alpha_composite

    def _spy_close(self):
        closed_ids.add(id(self))
        return orig_close(self)

    def _spy_open(*a, **kw):
        im = orig_open(*a, **kw)
        tracked.append((id(im), True))
        return im

    def _spy_new(*a, **kw):
        im = orig_new(*a, **kw)
        tracked.append((id(im), True))
        return im

    def _spy_alpha(*a, **kw):
        im = orig_alpha(*a, **kw)
        tracked.append((id(im), True))
        return im

    monkeypatch.setattr(Image.Image, "close", _spy_close)
    monkeypatch.setattr(Image, "open", _spy_open)
    monkeypatch.setattr(Image, "new", _spy_new)
    monkeypatch.setattr(Image, "alpha_composite", _spy_alpha)

    out_png = tmp_path / "compare_out.png"
    res = compare_utils.render_compare_png(
        pairs,
        str(out_png),
        metrics={"ssim": 0.9881, "psnr": 43.4, "vmaf": 95.1, "verdict": "Transparent"},
        src_name="Source_1080p.mkv",
        enc_name="Encoded_720p.mkv",
        src_meta={"width": 640, "height": 360, "size_bytes": 500_000_000},
        enc_meta={"width": 320, "height": 180, "size_bytes": 180_000_000},
        crop_size=(160, 90),
        zoom_factor=2,
    )
    assert res == str(out_png)
    assert out_png.is_file() and out_png.stat().st_size > 0
    assert tracked, "Expected Pillow Image objects to be created"
    unclosed = [img_id for img_id, _ in tracked if img_id not in closed_ids]
    assert unclosed == [], f"Leaked unclosed Pillow images: {len(unclosed)}"

    # Restore orig_open to verify output PNG dimensions
    monkeypatch.setattr(Image, "open", orig_open)
    with Image.open(out_png) as check_im:
        assert check_im.format == "PNG"
        assert check_im.width == 2 * (160 * 2) + 3 * 14
        assert check_im.height == 112 + 2 * (90 * 2) + 3 * 14


async def test_run_quality_comparison_cleans_temp_clips(tmp_path, monkeypatch):
    compare_utils.reset_compare_state()
    src = tmp_path / "src.mkv"
    enc = tmp_path / "enc.mkv"
    src.write_bytes(b"src")
    enc.write_bytes(b"enc")
    work_dir = tmp_path / "cmp_work"

    monkeypatch.setattr(
        compare_utils,
        "probe_media_details",
        AsyncMock(
            side_effect=[
                {"duration": 100.0, "width": 640, "height": 360, "size_bytes": 10_000_000},
                {"duration": 100.0, "width": 640, "height": 360, "size_bytes": 4_000_000},
            ]
        ),
    )

    async def _fake_exec(argv, **kwargs):
        if "-filters" in argv:
            return 0, "libvmaf VV->V", ""
        if "-frames:v" in argv:
            out_p = argv[-1]
            im = Image.new("RGB", (640, 360), (80, 90, 100))
            try:
                im.save(out_p, "PNG")
            finally:
                im.close()
            return 0, "", ""
        return (
            0,
            "",
            "SSIM Y:0.9900 U:0.9910 V:0.9920 All:0.9905 (20.22)\n"
            "PSNR y:44.0 u:45.0 v:46.0 average:44.50 min:40.0 max:48.0\n"
            "VMAF score: 95.40\n",
        )

    monkeypatch.setattr(compare_utils, "run_subprocess_exec", _fake_exec)

    res = await compare_utils.run_quality_comparison(str(src), str(enc), str(work_dir))
    assert res["png_path"] and os.path.isfile(res["png_path"])
    assert res["metrics"]["ssim"] == pytest.approx(0.9905)
    assert res["metrics"]["psnr"] == pytest.approx(44.50)
    assert res["metrics"]["vmaf"] == pytest.approx(95.40)
    assert res["metrics"]["verdict"] == "Transparent"
    assert len(res["metrics"]["clips"]) == 3
    # Temp cmp_clips_* directory MUST be cleaned in finally:
    assert [p for p in os.listdir(work_dir) if p.startswith("cmp_clips_")] == []


def test_compare_pair_and_pending_source_registries():
    compare_utils.reset_compare_state()
    compare_utils.record_compare_pair(-1001, 55, src_chat_id=-1001, src_msg_id=10, src_name="orig.mkv")
    found = compare_utils.lookup_compare_source(-1001, 55)
    assert found is not None and found["src_msg_id"] == 10 and found["src_name"] == "orig.mkv"

    compare_utils.set_pending_compare_source(999, -1001, 10, display_name="orig.mkv")
    popped = compare_utils.pop_pending_compare_source(999, -1001)
    assert popped is not None and popped["msg_id"] == 10
    assert compare_utils.pop_pending_compare_source(999, -1001) is None


# ======================================================================
# P18: Portable UTF-8 JSON Queue & Config Backup (/qexport & /qimport)
# ======================================================================


def test_backup_export_sanitizes_live_handles_and_utf8(tmp_path):
    live_msg_mock = MagicMock(name="LivePyrogramMessage")
    q = {
        (-100123, 101): [
            "فيلم_عربي_1080p.mkv",
            (123456789, live_msg_mock),
            ("v2", "", ("tg", "None"), None, (True, None)),
        ],
    }
    qm = {
        (-100123, 101): {
            "size_bytes": 512_000_000,
            "file_unique_id": "AgAD_unique_1",
            "preset": "anime10",
        }
    }
    fj = [
        {
            "queue_id": (-100123, 99),
            "name": "failed_ep.mkv",
            "reason": "timeout",
            "err_type": "DOWNLOAD",
            "category": "TRANSIENT_NET",
            "is_transient": True,
            "timestamp": 1700000000.0,
            "job_entry": ["failed_ep.mkv", (123456789, live_msg_mock), ("", "", ("tg", "None"), None, (True, None))],
            "queue_meta": {"size_bytes": 100},
        }
    ]
    from bot.utils import autorule_utils

    ar_file = tmp_path / ".autorules.json"
    autorule_utils.add_autorule("re:1080p -> preset=anime10", path=str(ar_file))

    payload = backup_utils.build_backup_payload(
        queue=q,
        queue_meta=qm,
        failed_jobs=fj,
        autorules_path=str(ar_file),
    )
    assert payload["schema"] == backup_utils.BACKUP_SCHEMA_NAME
    assert payload["version"] == 1
    assert len(payload["queue"]) == 1
    # Live Message handle MUST be sanitized to None
    assert payload["queue"][0]["entry"][1] == [123456789, None]
    assert payload["failed_jobs"][0]["job_entry"][1] == [123456789, None]
    assert len(payload["autorules"]) == 1
    assert payload["autorules"][0]["matchers"] == {"re": ["1080p"]}
    assert payload["autorules"][0]["actions"] == {"preset": "anime10"}

    # UTF-8 roundtrip without ASCII escaping loss
    raw_json = backup_utils.serialize_backup_json(payload)
    assert "فيلم_عربي_1080p.mkv" in raw_json
    parsed = json.loads(raw_json)
    ok, err, bundle = backup_utils.validate_backup_payload(parsed)
    assert ok is True and err is None and bundle is not None
    qid, entry, meta = bundle["queue"][0]
    assert qid == (-100123, 101)
    assert entry[1] == (123456789, None)
    assert meta["file_unique_id"] == "AgAD_unique_1"


def test_backup_schema_validation_rejects_malformed():
    for bad in (
        "not a dict",
        {},
        {"version": "1", "queue": []},
        {"version": 99, "queue": []},
        {"schema": "other_bot", "version": 1, "queue": []},
        {"version": 1, "queue": "not-a-list"},
        {"version": 1, "queue": [{"queue_id": None, "entry": ["a", [1, None], []]}]},
        {"version": 1, "settings": ["not-a-dict"]},
        {"version": 1, "autorules": "not-a-list"},
    ):
        ok, err, bundle = backup_utils.validate_backup_payload(bad)
        assert ok is False and err and bundle is None


async def test_backup_restore_merge_dedup_and_single_save2db(tmp_path, monkeypatch):
    # Pre-populate live queue with 1 item
    _bot.queue[(-100, 1)] = ["existing.mkv", (111, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[(-100, 1)] = {"file_unique_id": "UID_DUP", "size_bytes": 100}
    queue_handler.sync_active_queue_uids()

    save2db_mock = AsyncMock()
    monkeypatch.setattr("bot.utils.db_utils.save2db", save2db_mock)

    ar_path = tmp_path / ".autorules.json"
    pre_path = tmp_path / ".presets.json"
    set_path = tmp_path / ".settings.json"

    incoming = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            # Duplicate by queue_id
            {"queue_id": [-100, 1], "queue_id_is_tuple": True, "entry": ["existing.mkv", [111, "live"], ["", "", ["tg", "None"], None, [True, None]]]},
            # Duplicate by file_unique_id (different queue_id!)
            {"queue_id": [-100, 2], "queue_id_is_tuple": True, "entry": ["reupload.mkv", [111, None], ["", "", ["tg", "None"], None, [True, None]]]},
            # Unique new item
            {"queue_id": [-100, 3], "queue_id_is_tuple": True, "entry": ["new_ep.mkv", [111, None], ["", "", ["tg", "None"], None, [True, None]]]},
            # Intra-backup duplicate by file_unique_id
            {"queue_id": [-100, 4], "queue_id_is_tuple": True, "entry": ["new_ep_copy.mkv", [111, None], ["", "", ["tg", "None"], None, [True, None]]]},
        ],
        "queue_meta": [
            {"queue_id": [-100, 2], "queue_id_is_tuple": True, "meta": {"file_unique_id": "UID_DUP"}},
            {"queue_id": [-100, 3], "queue_id_is_tuple": True, "meta": {"file_unique_id": "UID_NEW"}},
            {"queue_id": [-100, 4], "queue_id_is_tuple": True, "meta": {"file_unique_id": "UID_NEW"}},
        ],
        "failed_jobs": [
            {"queue_id": [-100, 50], "queue_id_is_tuple": True, "name": "bad.mkv", "reason": "oom", "err_type": "OOM"}
        ],
        "presets": {
            "presets": {"my_custom": {"command": 'ffmpeg -i "{}" -c:v libx265 "{}" -y', "description": "custom"}},
            "deleted_builtins": [],
        },
        "autorules": [{"matchers": {"size": [{"op": ">", "bytes": 2147483648, "raw": "2G"}]}, "actions": {"preset": "my_custom"}}],
        "settings": {"quiet_mode": True, "unknown_evil_key": 123},
    }

    orig_quiet = getattr(_bot, "quiet_mode", False)
    try:
        summary = await backup_utils.restore_backup_payload(
            incoming,
            mode="merge",
            presets_path=str(pre_path),
            autorules_path=str(ar_path),
            settings_path=str(set_path),
        )

        assert summary["mode"] == "merge"
        assert summary["queue_added"] == 1
        assert summary["queue_skipped_qid"] == 1
        assert summary["queue_skipped_uid"] == 2
        assert summary["queue_total"] == 2
        assert (-100, 1) in _bot.queue and (-100, 3) in _bot.queue
        assert (-100, 2) not in _bot.queue and (-100, 4) not in _bot.queue
        assert _bot.queue[(-100, 3)][1] == (111, None)
        assert summary["failed_jobs_restored"] == 1
        assert summary["presets_restored"] == 1
        assert preset_utils.get_preset("my_custom", path=str(pre_path)) is not None
        assert summary["autorules_restored"] == 1
        assert "quiet_mode" in summary["settings_applied"]
        assert "unknown_evil_key" in summary["settings_ignored"]
        assert _bot.quiet_mode is True
        # Single save2db() call per import
        assert save2db_mock.await_count == 1
    finally:
        _bot.quiet_mode = orig_quiet


async def test_backup_restore_replace_protects_active_job(tmp_path, monkeypatch):
    _bot.queue[(-200, 1)] = ["active_now.mkv", (111, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[(-200, 2)] = ["old_pending.mkv", (111, None), ("", "", ("tg", "None"), None, (True, None))]
    transcode.einfo.queue_id = (-200, 1)

    save2db_mock = AsyncMock()
    monkeypatch.setattr("bot.utils.db_utils.save2db", save2db_mock)

    incoming = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {"queue_id": [-200, 10], "queue_id_is_tuple": True, "entry": ["restored.mkv", [111, None], ["", "", ["tg", "None"], None, [True, None]]]},
        ],
    }
    summary = await backup_utils.restore_backup_payload(
        incoming,
        mode="replace",
        presets_path=str(tmp_path / "p.json"),
        autorules_path=str(tmp_path / "a.json"),
        settings_path=str(tmp_path / "s.json"),
    )
    assert summary["preserved_active"] is True
    assert list(_bot.queue.keys()) == [(-200, 1), (-200, 10)]
    assert (-200, 2) not in _bot.queue
    assert save2db_mock.await_count == 1


def test_save_pre_clear_backup_writes_and_rotates(tmp_path):
    bdir = tmp_path / "backups"
    paths = []
    for i in range(4):
        p, data = backup_utils.save_pre_clear_backup(backup_dir=str(bdir), max_keep=2)
        paths.append(p)
        assert os.path.isfile(p)
        assert data["version"] == 1
    remaining = sorted(os.listdir(bdir))
    assert len(remaining) == 2


# ======================================================================
# Pre-Audit Hardening Regressions (#18 Findings 1-7)
# ======================================================================


def test_hardsub_choose_output_ext_avoids_mp4_audio_copy_crash():
    # MKV source or non-MP4 audio (Opus/FLAC/DTS/Vorbis/TrueHD) MUST stay .mkv
    assert sub_utils.choose_hardsub_output_ext("anime.mkv", "libx264", [{"codec_name": "aac"}]) == ".mkv"
    assert sub_utils.choose_hardsub_output_ext("anime.mp4", "libx264", [{"codec_name": "opus"}]) == ".mkv"
    assert sub_utils.choose_hardsub_output_ext("anime.mp4", "libx264", [{"codec_name": "flac"}]) == ".mkv"
    assert sub_utils.choose_hardsub_output_ext("anime.mp4", "libx264", [{"codec_name": "dts"}]) == ".mkv"
    assert sub_utils.choose_hardsub_output_ext("anime.mp4", "libx265", [{"codec_name": "aac"}]) == ".mkv"
    # MP4 source + libx264 + AAC/AC3 audio can stay .mp4
    assert sub_utils.choose_hardsub_output_ext("clip.mp4", "libx264", [{"codec_name": "aac"}]) == ".mp4"
    assert sub_utils.choose_hardsub_output_ext("clip.mp4", "libx264", []) == ".mp4"


def test_bitmap_overlay_fallback_connects_vsub_pad():
    cmd = ["ffmpeg", "-i", "in.mkv", "-filter_complex", "scale=1280:-2", "-c:v", "libx264", "out.mkv"]
    out, note = sub_utils.inject_hardsub_into_ffmpeg_cmd(cmd, bitmap_sub_rel_idx=0)
    assert note is not None
    fc = out[out.index("-filter_complex") + 1]
    assert "[vsub1];[vsub1]scale=1280:-2" in fc


def test_apply_loudnorm_rewrites_multiple_audio_copy_streams():
    stats = audio_utils.parse_loudness_json(_SAMPLE_LOUDNORM_STDERR)
    assert stats is not None
    cmd = [
        "ffmpeg", "-i", "in.mkv", "-c:v", "libx265",
        "-c:a:0", "copy", "-c:a:1", "copy", "out.mkv",
    ]
    out, note = audio_utils.apply_loudnorm_to_ffmpeg_cmd(
        cmd, stats, force_reencode_audio=True, fallback_codec="aac", fallback_bitrate="192k"
    )
    assert note is not None
    assert "copy" not in out
    assert out[out.index("-c:a:0") + 1] == "aac"
    assert out[out.index("-c:a:1") + 1] == "aac"


def test_compare_caption_html_never_slices_mid_tag_or_entity():
    evil_name = ("A&B<C>D_" * 40) + ".mkv"
    res = {
        "src_name": evil_name,
        "enc_name": evil_name,
        "src_meta": {"size_bytes": 1_000_000_000},
        "enc_meta": {"size_bytes": 400_000_000},
        "metrics": {
            "ssim": 0.9901,
            "psnr": 44.1,
            "vmaf": 96.2,
            "verdict": "Transparent",
            "clips": [
                {"pct": 20, "ssim": 0.99, "psnr": 44.0, "vmaf": 96.0},
                {"pct": 50, "ssim": 0.99, "psnr": 44.1, "vmaf": 96.2},
                {"pct": 80, "ssim": 0.99, "psnr": 44.2, "vmaf": 96.4},
            ],
        },
    }
    cap = compare_utils.format_compare_caption_html(res)
    assert len(cap) <= 1020
    # Balanced tags (never cut mid-tag)
    assert cap.count("<code>") == cap.count("</code>")
    assert cap.count("<b>") == cap.count("</b>")
    assert not cap.endswith("&amp") and not cap.endswith("<")


async def test_backup_validation_no_bypass_and_unhashable_qid_and_autorule_dedup(tmp_path, monkeypatch):
    # Unhashable queue_id rejected cleanly (never raises TypeError)
    for bad_qid in ({"a": 1}, [1, 2, 3], [[1], 2], True):
        ok, err, bundle = backup_utils.validate_backup_payload(
            {"version": 1, "queue": [{"queue_id": bad_qid, "entry": ["x.mkv", [1, None], ["", "", ["tg", ""], None, [True, None]]]}]}
        )
        assert ok is False and err and bundle is None

    # Raw dict without "schema" and malformed "queue" MUST NOT bypass validation
    with pytest.raises(ValueError, match="must be a list"):
        await backup_utils.restore_backup_payload({"version": 1, "queue": "bad"}, mode="merge")

    # Raw settings-only dict without "schema" still validates & applies cleanly
    from bot.utils import autorule_utils

    save2db_mock = AsyncMock()
    monkeypatch.setattr("bot.utils.db_utils.save2db", save2db_mock)
    ar_file = tmp_path / ".autorules.json"
    rule1 = autorule_utils.parse_autorule_spec("re:1080p -> preset=anime10")
    rule1["created_at"] = 1000.0
    autorule_utils.save_autorules([rule1], path=str(ar_file))

    dup_rule = dict(rule1)
    dup_rule["created_at"] = 9999.0
    new_rule = autorule_utils.parse_autorule_spec("size>2G -> target=tg2g")
    new_rule["created_at"] = 9999.0

    summary = await backup_utils.restore_backup_payload(
        {
            "version": 1,
            "autorules": [dup_rule, new_rule],
        },
        mode="merge",
        autorules_path=str(ar_file),
    )
    assert summary["autorules_restored"] == 1
    saved_rules = autorule_utils.load_autorules(path=str(ar_file))
    assert len(saved_rules) == 2


# ======================================================================
# Phase B Wiring & End-to-End Integration Tests
# ======================================================================


def test_dockerfile_fonts_and_docs_and_icommands_sync():
    from bot.utils import video_filters
    from bot.workers.handlers.stuff import build_icommands_view

    # 1. Dockerfile includes Fedora Arabic & Liberation fonts + fc-cache -f and zero chmod 777
    with open("Dockerfile", "r", encoding="utf-8") as fh:
        df_text = fh.read()
    for token in ("dejavu-sans-fonts", "fontconfig", "liberation-sans-fonts", "google-noto-sans-arabic-fonts", "fc-cache -f"):
        assert token in df_text
    assert "chmod 777" not in df_text

    # 2. video_filters re-exports hardsub helpers cleanly (no circular import)
    for attr in ("escape_ffmpeg_sub_path", "select_subtitle_stream", "extract_subtitle_and_fonts", "inject_hardsub_into_ffmpeg_cmd"):
        assert hasattr(video_filters, attr)

    # 3. icommands() documents ALL new Stage 1-3 commands and respects Telegram's 4096-char limit
    combined_tabs = ""
    for tab in ("queue", "media", "config", "admin", "all"):
        text, buttons = build_icommands_view(tab=tab)
        assert len(text) <= 4096, f"Tab {tab} exceeded 4096 chars ({len(text)})"
        assert buttons
        combined_tabs += "\n" + text

    new_cmds = ("/autorule", "/capfmt", "/cleanname", "/norm", "/hardsub", "/compare", "/qexport", "/qimport")
    for cmd in new_cmds:
        assert cmd in combined_tabs, f"Missing {cmd} in icommands()"

    # 4. .env.sample and README.md document PIPELINE_OVERLAP and all new commands
    with open(".env.sample", "r", encoding="utf-8") as fh:
        env_text = fh.read()
    assert "PIPELINE_OVERLAP=" in env_text

    with open("README.md", "r", encoding="utf-8") as fh:
        readme_text = fh.read()
    assert "PIPELINE_OVERLAP" in readme_text
    for cmd in new_cmds:
        assert cmd in readme_text, f"Missing {cmd} in README.md"

    # 5. bot/__main__.py wires all Stage 3 commands
    with open(os.path.join("bot", "__main__.py"), "r", encoding="utf-8") as fh:
        main_text = fh.read()
    for handler_sym in ("norm_cmd", "hardsub_cmd", "compare_cmd", "qexport_cmd", "qimport_cmd"):
        assert handler_sym in main_text


def test_extract_studio_job_flags_variants():
    rem, norm, hs, err = queue_handler._extract_studio_job_flags("-norm -hardsub ar -pre anime10 https://example.com/v.mkv")
    assert err is None
    assert norm is True
    assert hs == "ar"
    assert "-pre" in rem and "anime10" in rem and "https://example.com/v.mkv" in rem

    rem2, norm2, hs2, err2 = queue_handler._extract_studio_job_flags("-norm opus -hardsub https://example.com/v.mkv")
    assert err2 is None
    assert norm2 == "opus"
    assert hs2 == "auto"
    assert "https://example.com/v.mkv" in rem2

    rem3, norm3, hs3, err3 = queue_handler._extract_studio_job_flags("-norm=aac -hardsub=1")
    assert err3 is None
    assert norm3 == "aac"
    assert hs3 == "1"
    assert rem3 == ""

    _, _, _, bad_err = queue_handler._extract_studio_job_flags("-norm=invalid_codec")
    assert bad_err is not None


async def test_pencode_persists_norm_and_hardsub_in_queue_meta(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(queue_handler, "save2db", AsyncMock())
    monkeypatch.setattr(queue_handler, "user_is_allowed", lambda uid: True)
    monkeypatch.setattr(queue_handler, "get_var", lambda k: True)
    monkeypatch.setattr(queue_handler, "add_multi", AsyncMock())

    msg = SimpleNamespace(
        id=777,
        chat=SimpleNamespace(id=123456789),
        from_user=SimpleNamespace(id=123456789),
        video=SimpleNamespace(
            file_name="Anime_Ep01.mkv",
            file_unique_id="UID_STUDIO_777",
            file_size=100_000_000,
            duration=1440,
            height=1080,
        ),
        document=None,
        reply=AsyncMock(),
    )
    ok = await queue_handler.pencode(msg, args="-norm opus -hardsub ar", sender_id=123456789)
    assert ok is True
    qid = (123456789, 777)
    assert qid in _bot.queue
    meta = _bot.queue_meta.get(qid) or {}
    assert meta.get("norm") == "opus"
    assert meta.get("hardsub") == "ar"


async def test_backup_replace_preserves_stage1_in_flight_qids_and_stage2_settings(tmp_path, monkeypatch):
    from bot.workers.auto.pipeline import upload_pipeline

    in_flight_qid = (-300, 1)
    active_qid = (-300, 2)
    pending_qid = (-300, 3)

    _bot.queue[in_flight_qid] = ["uploading_now.mkv", (111, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[active_qid] = ["encoding_now.mkv", (111, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[pending_qid] = ["old_pending.mkv", (111, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[in_flight_qid] = {"file_unique_id": "UID_IF"}
    _bot.queue_meta[active_qid] = {"file_unique_id": "UID_ACT"}

    transcode.einfo.queue_id = active_qid
    upload_pipeline._in_flight_qids.add(in_flight_qid)

    save2db_mock = AsyncMock()
    monkeypatch.setattr("bot.utils.db_utils.save2db", save2db_mock)

    incoming = {
        "schema": backup_utils.BACKUP_SCHEMA_NAME,
        "version": 1,
        "queue": [
            {"queue_id": [-300, 99], "queue_id_is_tuple": True, "entry": ["imported.mkv", [111, None], ["", "", ["tg", "None"], None, [True, None]]]},
        ],
        "settings": {
            "caption_template": "🎬 {title} [{res}]",
            "clean_filename_enabled": True,
        },
    }
    summary = await backup_utils.restore_backup_payload(
        incoming,
        mode="replace",
        presets_path=str(tmp_path / "p.json"),
        autorules_path=str(tmp_path / "a.json"),
        settings_path=str(tmp_path / "s.json"),
    )
    assert summary["preserved_active"] is True
    assert summary["preserved_in_flight"] == 1
    assert in_flight_qid in _bot.queue
    assert active_qid in _bot.queue
    assert (-300, 99) in _bot.queue
    assert pending_qid not in _bot.queue
    assert _bot.caption_template == "🎬 {title} [{res}]"
    assert _bot.clean_filename_enabled is True
    assert save2db_mock.await_count == 1


async def test_clear_all_auto_saves_pre_clear_backup(tmp_path, monkeypatch):
    from types import SimpleNamespace

    _bot.paused.append(0)
    _bot.queue[(-400, 1)] = ["ep1.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue[(-400, 2)] = ["ep2.mkv", (123456789, None), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[(-400, 1)] = {"size_bytes": 1234, "file_unique_id": "UID_CLR1"}

    monkeypatch.setattr(queue_handler, "save2db", AsyncMock())
    monkeypatch.setattr(queue_handler, "clean_batch", AsyncMock())
    monkeypatch.setattr(queue_handler, "reply_message", AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    monkeypatch.setattr(queue_handler, "try_delete", AsyncMock())
    monkeypatch.setattr(queue_handler.asyncio, "sleep", AsyncMock())

    ev = SimpleNamespace(sender_id=123456789, chat_id=-400, reply=AsyncMock())
    await queue_handler.clearqueue(ev, "all -y", None)

    assert len(_bot.queue) == 0
    bk_files = [f for f in os.listdir(backup_utils.PRE_CLEAR_BACKUP_DIR) if f.startswith("pre_clear_") and f.endswith(".json")]
    assert len(bk_files) == 1
    with open(os.path.join(backup_utils.PRE_CLEAR_BACKUP_DIR, bk_files[0]), "r", encoding="utf-8") as fh:
        saved = json.loads(fh.read())
    assert saved["version"] == 1
    assert len(saved["queue"]) == 2


async def test_qexport_and_qimport_commands_end_to_end(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    _bot.queue[(-500, 1)] = ["مسلسل_01.mkv", (123456789, MagicMock()), ("", "", ("tg", "None"), None, (True, None))]
    _bot.queue_meta[(-500, 1)] = {"file_unique_id": "UID_EXP1", "size_bytes": 5000}

    exported_bytes = {}

    class _FakePyro:
        async def send_document(self, chat_id, document, **kwargs):
            with open(document, "r", encoding="utf-8") as fh:
                exported_bytes["content"] = fh.read()
            exported_bytes["caption"] = kwargs.get("caption", "")
            return SimpleNamespace(id=501)

        async def get_messages(self, chat_id, msg_id):
            return SimpleNamespace(
                id=msg_id,
                document=SimpleNamespace(file_name="enc_backup.json", file_size=len(exported_bytes["content"])),
            )

        async def download_media(self, msg, file_name=None):
            with open(file_name, "w", encoding="utf-8") as fh:
                fh.write(exported_bytes["content"])
            return file_name

    fake_cli = _FakePyro()
    ev_exp = SimpleNamespace(sender_id=123456789, chat_id=-500, id=10)
    await queue_handler.qexport_cmd(ev_exp, "", fake_cli)

    assert "content" in exported_bytes
    assert "مسلسل_01.mkv" in exported_bytes["content"]
    assert "Portable Queue" in exported_bytes["caption"]

    # Clear live queue then restore via /qimport merge
    _bot.queue.clear()
    _bot.queue_meta.clear()
    save2db_mock = AsyncMock()
    monkeypatch.setattr("bot.utils.db_utils.save2db", save2db_mock)
    reply_mock = AsyncMock()
    monkeypatch.setattr(queue_handler, "reply_message", reply_mock)

    ev_imp = SimpleNamespace(
        sender_id=123456789,
        chat_id=-500,
        id=11,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=SimpleNamespace(id=501)),
    )
    await queue_handler.qimport_cmd(ev_imp, "merge", fake_cli)
    assert (-500, 1) in _bot.queue
    assert _bot.queue[(-500, 1)][0] == "مسلسل_01.mkv"
    assert _bot.queue[(-500, 1)][1] == (123456789, None)
    assert save2db_mock.await_count == 1
    assert "Backup Import Complete" in reply_mock.await_args.args[1]


async def test_media_tools_norm_hardsub_and_compare_handlers(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bot.workers.handlers import media_tools

    monkeypatch.chdir(tmp_path)
    fake_src = tmp_path / "src.mkv"
    fake_enc = tmp_path / "enc.mkv"
    fake_srt = tmp_path / "arabic.srt"
    fake_out = tmp_path / "out.mkv"
    fake_png = tmp_path / "cmp.png"
    for p in (fake_src, fake_enc, fake_out):
        p.write_bytes(b"video")
    fake_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nمرحبا\n", encoding="utf-8")
    im = Image.new("RGB", (64, 64), (10, 20, 30))
    try:
        im.save(fake_png, "PNG")
    finally:
        im.close()

    status_stub = SimpleNamespace(id=99, chat_id=-600, delete=AsyncMock())
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=status_stub))
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
    monkeypatch.setattr(media_tools, "try_delete", AsyncMock())

    # 1. /norm handler wiring
    up_inst = MagicMock(is_cancelled=False, upload_error=None, start=AsyncMock(return_value=SimpleNamespace(id=888)))
    monkeypatch.setattr(media_tools, "uploader", lambda *a, **kw: up_inst)
    monkeypatch.setattr(
        media_tools,
        "_acquire_media_source",
        AsyncMock(return_value=(str(fake_src), "src.mkv", None, None)),
    )
    monkeypatch.setattr(
        audio_utils,
        "normalize_audio_remux",
        AsyncMock(return_value=(str(fake_out), {"input_i": -24.0, "input_tp": -3.0, "input_lra": 9.0, "target_i": -16.0})),
    )
    ev_norm = SimpleNamespace(sender_id=123456789, chat_id=-600, id=20, is_reply=True)
    await media_tools.norm_cmd(ev_norm, "-c aac", None)
    up_inst.start.assert_awaited_once()

    # 2. /hardsub external .srt staging -> video burn-in
    stage_doc = SimpleNamespace(id=30, document=SimpleNamespace(file_name="arabic.srt"))
    monkeypatch.setattr(media_tools, "_resolve_pyro_message", AsyncMock(return_value=stage_doc))

    async def _fake_download_doc(cli, msg, dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
        return dst

    monkeypatch.setattr(
        media_tools,
        "_download_pyro_doc_to_path",
        AsyncMock(side_effect=_fake_download_doc),
    )
    ev_stage = SimpleNamespace(
        sender_id=123456789,
        chat_id=-600,
        id=31,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=SimpleNamespace(id=30)),
    )
    await media_tools.hardsub_cmd(ev_stage, "", None)

    # Now reply /hardsub to video -> consumes staged external subtitle!
    seen_ext = {}

    async def _fake_hs(src, wd, opts, *, external_sub_path=None, **kw):
        seen_ext["path"] = external_sub_path
        return str(fake_out), {"language": "ext", "codec_name": "srt", "is_bitmap": False, "title": "arabic.srt"}

    monkeypatch.setattr(sub_utils, "run_standalone_hardsub", _fake_hs)
    monkeypatch.setattr(media_tools, "_resolve_pyro_message", AsyncMock(return_value=SimpleNamespace(id=32, video=SimpleNamespace(file_name="src.mkv"))))
    up_inst2 = MagicMock(is_cancelled=False, upload_error=None, start=AsyncMock(return_value=SimpleNamespace(id=889)))
    monkeypatch.setattr(media_tools, "uploader", lambda *a, **kw: up_inst2)
    ev_burn = SimpleNamespace(
        sender_id=123456789,
        chat_id=-600,
        id=33,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=SimpleNamespace(id=32)),
    )
    await media_tools.hardsub_cmd(ev_burn, "", None)
    assert seen_ext.get("path") and seen_ext["path"].endswith("arabic.srt")
    up_inst2.start.assert_awaited_once()

    # 3. /compare auto-compare against cached source
    compare_utils.record_compare_pair(
        -600, 400, src_chat_id=-600, src_msg_id=399, src_path=str(fake_src), src_name="src.mkv", enc_name="enc.mkv"
    )
    enc_msg = SimpleNamespace(id=400, video=SimpleNamespace(file_name="enc.mkv"), document=None)
    monkeypatch.setattr(media_tools, "_resolve_pyro_message", AsyncMock(return_value=enc_msg))
    monkeypatch.setattr(
        media_tools,
        "_download_compare_media",
        AsyncMock(return_value=(str(fake_enc), "enc.mkv", None)),
    )
    monkeypatch.setattr(
        compare_utils,
        "run_quality_comparison",
        AsyncMock(
            return_value={
                "png_path": str(fake_png),
                "metrics": {"ssim": 0.99, "psnr": 44.0, "vmaf": 95.0, "verdict": "Transparent", "clips": []},
                "src_meta": {"size_bytes": 1000},
                "enc_meta": {"size_bytes": 500},
                "src_name": "src.mkv",
                "enc_name": "enc.mkv",
            }
        ),
    )
    send_doc_mock = AsyncMock(return_value=SimpleNamespace(id=401))
    monkeypatch.setattr(media_tools, "_send_studio_document", send_doc_mock)

    ev_cmp = SimpleNamespace(
        sender_id=123456789,
        chat_id=-600,
        id=402,
        is_reply=True,
        get_reply_message=AsyncMock(return_value=SimpleNamespace(id=400)),
    )
    from bot.utils import os_utils
    from bot.workers.handlers import media_visuals

    send_photo = AsyncMock()
    monkeypatch.setattr(os_utils, "get_hd_photo_mode", lambda: "hd")
    monkeypatch.setattr(media_visuals, "_send_chart_photo", send_photo)
    await media_tools.compare_cmd(ev_cmp, "", None)
    send_photo.assert_awaited_once()
    assert send_photo.await_args.args[1] == str(fake_png.with_name("cmp_hd.jpg"))
    send_doc_mock.assert_not_called()

    await media_tools.compare_cmd(ev_cmp, "--document", None)
    send_doc_mock.assert_awaited_once()
    assert send_doc_mock.await_args.args[2] == str(fake_png)


async def test_transcode_thing_wires_hardsub_norm_and_compare_pair(tmp_path, monkeypatch):
    import contextlib
    from types import SimpleNamespace
    from unittest.mock import patch

    from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

    q_key = (-700, 50)
    _bot.queue[q_key] = [
        "ep01.mkv",
        (123456789, MagicMock(id=50, chat=SimpleNamespace(id=-700), empty=False, media="video")),
        (None, None, ("tg", "None"), None, (False, None)),
    ]
    _bot.queue_meta[q_key] = {"norm": True, "hardsub": "ar"}

    dl_file = tmp_path / "ep01.mkv"
    out_file = tmp_path / "ep01_out.mkv"
    dl_file.write_bytes(b"src-bytes")
    out_file.write_bytes(b"out-bytes")

    dl_obj = MagicMock(
        is_cancelled=False,
        download_error=None,
        path=str(dl_file),
        start=AsyncMock(return_value=True),
        clean_download=AsyncMock(),
        un_register=MagicMock(),
    )
    captured_cmds = []

    async def _cap_start(cmd):
        captured_cmds.append(cmd)

    enc_obj = MagicMock(
        process=SimpleNamespace(returncode=0),
        is_cancelled=False,
        start=AsyncMock(side_effect=_cap_start),
        callback=AsyncMock(),
        await_completion=AsyncMock(return_value=(b"", b"")),
        get_stderr_text=lambda: "",
    )
    up_msg = SimpleNamespace(id=9001, chat=SimpleNamespace(id=-700), reply=AsyncMock(), copy=AsyncMock())
    stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, message=up_msg),
        turbo=None,
    )

    async def _fake_extract(src, sub_info, work_dir, **kw):
        os.makedirs(os.path.join(work_dir, "fonts"), exist_ok=True)
        sp = os.path.join(work_dir, "hardsub_s0.ass")
        with open(sp, "w", encoding="utf-8") as fh:
            fh.write("[Script Info]\n")
        return sp, os.path.join(work_dir, "fonts")

    def _fake_exists(p):
        if "mux" in str(p):
            return False
        return True

    ln_stats = audio_utils.parse_loudness_json(_SAMPLE_LOUDNORM_STDERR)
    with contextlib.ExitStack() as stack:
        for p in (
            patch("bot.workers.auto.transcode.get_var", return_value=False),
            # This fixture tests FFmpeg setup, not the runner's available disk space.
            patch("bot.workers.auto.transcode.get_disk_guard_status",
                  return_value={"ok": True, "free_gb": 50.0}),
            patch("bot.workers.auto.transcode.asyncio.sleep", AsyncMock()),
            patch("bot.workers.auto.transcode.tg_gate.send_status_message", AsyncMock(return_value=MagicMock(chat=SimpleNamespace(id=-700), id=60, delete=AsyncMock()))),
            patch("bot.workers.auto.transcode.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(id=123456789, first_name="Owner", mention=lambda **k: "@o"))),
            patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()),
            patch("bot.workers.auto.transcode.tg_gate.execute", AsyncMock()),
            patch("bot.workers.auto.transcode.downloader", return_value=dl_obj),
            patch("bot.workers.auto.transcode.encoder", return_value=enc_obj),
            patch("bot.workers.auto.transcode.parse", AsyncMock(return_value=(str(out_file), "ep01"))),
            patch("bot.workers.auto.transcode.safe_join_under", side_effect=lambda d, f: str(out_file) if d == "encode" else os.path.join(str(tmp_path), f)),
            patch("bot.workers.auto.transcode.dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
            patch("bot.workers.auto.transcode.pos_in_stm", AsyncMock(return_value=(None, None))),
            patch("bot.workers.auto.transcode.validate_input_file", AsyncMock(return_value=(True, None))),
            patch("bot.workers.auto.transcode.get_file_duration", AsyncMock(return_value=60.0)),
            patch("bot.workers.auto.transcode.validate_output_file", AsyncMock(return_value=(True, None))),
            patch("bot.workers.auto.transcode.custcap", AsyncMock(return_value="cap")),
            patch("bot.workers.auto.transcode.upload_to_all", AsyncMock(return_value=stage)),
            patch("bot.workers.auto.transcode.save2db", AsyncMock()),
            patch("bot.workers.auto.transcode.s_remove"),
            patch("bot.workers.auto.transcode.info", AsyncMock(return_value="http://mi")),
            patch("bot.workers.auto.transcode.forward_", AsyncMock()),
            patch("bot.workers.auto.transcode.size_of", return_value=1000),
            patch("bot.workers.auto.transcode.file_exists", side_effect=_fake_exists),
            patch("bot.workers.auto.transcode.probe_media_details", AsyncMock(return_value={
                "duration": 60.0,
                "width": 1280,
                "height": 720,
                "has_audio": True,
                "audio_streams": [{"codec_name": "aac"}],
                "subtitle_streams": [
                    {"index": 2, "codec_name": "ass", "tags": {"language": "ara", "title": "Arabic"}, "disposition": {"default": 1}}
                ],
                "size_bytes": 1000,
                "chapters": [],
            })),
            patch("bot.utils.sub_utils.extract_subtitle_and_fonts", AsyncMock(side_effect=_fake_extract)),
            patch("bot.utils.audio_utils.analyze_loudness", AsyncMock(return_value=ln_stats)),
            patch("bot.utils.screenshot_utils.generate_screenshots", AsyncMock(return_value=[])),
            patch("bot.workers.auto.transcode.ejob.get_template", return_value='ffmpeg -i "{}" -c:v libx265 -crf 25 -map 0:v -c:a aac -map 0:a -c:s copy -map 0:s? "{}" -y'),
        ):
            stack.enter_context(p)
        await transcode.thing()

    assert captured_cmds, "Expected FFmpeg encoder.start() to be invoked"
    cmd = captured_cmds[0]
    assert "-vf" in cmd and "subtitles=" in cmd[cmd.index("-vf") + 1] and "fontsdir=" in cmd[cmd.index("-vf") + 1]
    assert "0:s?" not in cmd and "-c:s" not in cmd
    assert "-af" in cmd and "loudnorm=" in cmd[cmd.index("-af") + 1] and "linear=true" in cmd[cmd.index("-af") + 1]
    # Temp hs_job_* directory MUST be cleaned in transcode.thing() finally:
    assert [p for p in os.listdir(tmp_path) if p.startswith("hs_job_")] == []
    # Auto-compare source pair recorded for /compare!
    pair = compare_utils.lookup_compare_source(-700, 9001)
    assert pair is not None and pair["src_msg_id"] == 50
