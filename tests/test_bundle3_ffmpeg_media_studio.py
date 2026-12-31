"""Bundle 3 test suite (T7, T8): FFmpeg Command Engine & Media Studio fixes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import conf

# ======================================================================
# F6 + F37 + F38: FFmpeg Tokenization, Wrappers, Low-Mem & HW-to-SW
# ======================================================================


def test_find_ffmpeg_output_pos_and_wrapper_token_index():
    from bot.workers.encoders.encode import (
        _find_ffmpeg_output_pos,
        _find_ffmpeg_token_index,
    )

    # Output position with -map -0:s, -map_metadata -1, and trailing -shortest
    toks_neg_map = [
        "ffmpeg", "-hide_banner", "-i", "in.mkv",
        "-c:v", "libx265", "-map", "0:0", "-map", "-0:s",
        "-map_metadata", "-1", "-shortest", "out.mkv",
    ]
    assert _find_ffmpeg_output_pos(toks_neg_map) == len(toks_neg_map) - 1

    # Trailing -y after output path
    toks_trailing_y = ["ffmpeg", "-i", "in.mkv", "-shortest", "out.mkv", "-y"]
    assert _find_ffmpeg_output_pos(toks_trailing_y) == 4

    # Wrapper token index detection
    assert _find_ffmpeg_token_index(["nice", "-10", "ffmpeg", "-i", "a.mkv", "b.mkv"]) == 2
    assert _find_ffmpeg_token_index(["env", "-i", "PATH=/usr/bin", "ffmpeg", "-i", "a.mkv", "b.mkv"]) == 3
    assert _find_ffmpeg_token_index(["stdbuf", "-oL", "-eL", "ffmpeg", "-i", "a.mkv", "b.mkv"]) == 3
    assert _find_ffmpeg_token_index(["stdbuf", "-o", "L", "-e", "L", "ffmpeg", "-i", "a.mkv", "b.mkv"]) == 5
    assert _find_ffmpeg_token_index(["nice", "-n", "10", "ionice", "-c", "3", "ffmpeg", "-y"]) == 6
    assert _find_ffmpeg_token_index(["python3", "script.py", "ffmpeg"]) is None


def test_low_memory_command_idempotency_and_shell_ops():
    from bot.workers.encoders.encode import build_low_memory_command

    # Already low-mem -> changed=False
    already_list = [
        "ffmpeg", "-threads:v", "2", "-i", "in.mkv", "-c:v", "libx265",
        "-threads", "2", "-filter_threads", "1", "-filter_complex_threads", "1",
        "-x265-params", "aq-mode=3:pools=1:frame-threads=1:rc-lookahead=10",
        "out.mkv",
    ]
    res_cmd, changed, note = build_low_memory_command(already_list)
    assert changed is False
    assert note == ""
    assert res_cmd == already_list

    # Unquoted shell operators -> bail safely
    for shell_cmd in (
        "ffmpeg -i in.mkv out.mkv && echo done",
        "cat in.mkv | ffmpeg -i - out.mkv",
    ):
        res, chg, _ = build_low_memory_command(shell_cmd)
        assert chg is False
        assert res == shell_cmd

    # Quoted ';' inside -filter_complex must NOT trigger shell bail
    fc_cmd = 'ffmpeg -i in.mkv -filter_complex "[0:v]scale=1280:-2[v1];[v1]fps=24[vout]" -map "[vout]" out.mkv'
    res_fc, chg_fc, _ = build_low_memory_command(fc_cmd)
    assert chg_fc is True
    assert "-threads 2" in res_fc


def test_hw_to_sw_filter_complex_and_expr_comma_preservation():
    from bot.utils.sample_utils import _sanitize_crftest_vf
    from bot.workers.encoders.encode import (
        _clean_hw_vf_string,
        rewrite_hw_to_sw_command,
    )

    # Expression commas inside min(720,ih) and quoted commas in subtitles='a,b.ass'
    raw_vf = "hwupload,format=vaapi,scale_vaapi=w=1280:h='min(720,ih)',subtitles='a,b.ass'"
    cleaned = _clean_hw_vf_string(raw_vf)
    assert "hwupload" not in cleaned
    assert "format=vaapi" not in cleaned
    assert "scale=1280:'min(720,ih)'" in cleaned
    assert "subtitles='a,b.ass'" in cleaned

    # _sanitize_crftest_vf strips subtitles='a,b.ass' cleanly while keeping scale=1280:'min(720,ih)'
    crf_vf = _sanitize_crftest_vf(raw_vf)
    assert "subtitles=" not in crf_vf
    assert "scale=1280:'min(720,ih)'" in crf_vf

    # rewrite_hw_to_sw_command cleans hwupload / scale_vaapi inside -filter_complex
    hw_cmd = [
        "ffmpeg", "-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi",
        "-i", "in.mkv",
        "-filter_complex", "[0:v]hwupload,scale_vaapi=w=1280:h=min(720\\,ih)[vout]",
        "-map", "[vout]", "-c:v", "hevc_vaapi", "out.mkv",
    ]
    sw_cmd, swapped = rewrite_hw_to_sw_command(hw_cmd)
    assert swapped == ("hevc_vaapi", "libx265")
    fc_out = sw_cmd[sw_cmd.index("-filter_complex") + 1]
    assert "hwupload" not in fc_out
    assert "scale_vaapi" not in fc_out
    assert "[0:v]scale=1280:min(720\\,ih)[vout]" == fc_out


# ======================================================================
# F7: Smart Remux Decoder Preservation & Guards
# ======================================================================


def test_smart_remux_preserves_input_decoder_and_guards():
    from bot.workers.encoders.encode import maybe_prepare_smart_remux

    meta = {"vcodec": "hevc", "width": 1920, "height": 1080, "bitrate": 2_000_000}

    # Input decoder `-c:v hevc_cuvid` before `-i` is preserved; output `-c:v libx265` becomes `copy`
    cmd_cuvid = [
        "ffmpeg", "-hwaccel", "cuda", "-c:v", "hevc_cuvid",
        "-i", "in.mkv", "-c:v", "libx265", "-preset", "medium", "-crf", "24", "out.mkv",
    ]
    remuxed, ok, note = maybe_prepare_smart_remux(cmd_cuvid, meta)
    assert ok is True
    assert "hevc" in note.lower()
    in_idx = remuxed.index("-i")
    assert remuxed[remuxed.index("-c:v") + 1] == "hevc_cuvid"
    assert remuxed.index("-c:v") < in_idx
    out_cv_idx = remuxed.index("-c:v", in_idx)
    assert remuxed[out_cv_idx + 1] == "copy"
    assert "-crf" not in remuxed and "-preset" not in remuxed

    # Rejects -lavfi and -vf:0
    cmd_lavfi = ["ffmpeg", "-i", "in.mkv", "-lavfi", "scale=1280:-2", "-c:v", "libx265", "out.mkv"]
    assert maybe_prepare_smart_remux(cmd_lavfi, meta)[1] is False

    cmd_vf0 = ["ffmpeg", "-i", "in.mkv", "-vf:0", "scale=1280:-2", "-c:v", "libx265", "out.mkv"]
    assert maybe_prepare_smart_remux(cmd_vf0, meta)[1] is False

    # Bails on shell ops
    cmd_shell = "ffmpeg -i in.mkv -c:v libx265 out.mkv && rm -f in.mkv"
    res_sh, ok_sh, _ = maybe_prepare_smart_remux(cmd_shell, meta)
    assert ok_sh is False
    assert res_sh == cmd_shell


def test_transcode_skips_smart_remux_when_target_size_note_set():
    src = Path("bot/workers/auto/transcode.py").read_text(encoding="utf-8")
    idx = src.index("SMART_REMUX_IF_MATCH")
    guard_window = src[max(0, idx - 260) : idx + 80]
    assert "not target_size_note" in guard_window


# ======================================================================
# F23-F28: Watermark, HDR, Autocrop, Combined Pipeline, Tracks & Hardsub
# ======================================================================


def test_watermark_image_no_map_and_text_fc_apostrophe(tmp_path, monkeypatch):
    from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd

    monkeypatch.chdir(tmp_path)
    wm_png = tmp_path / "fonts" / "logo.png"
    wm_png.parent.mkdir(exist_ok=True)
    wm_png.write_bytes(b"\x89PNG\r\n\x1a\n")

    # Image watermark without existing -map must preserve 0:a? and 0:s?
    cmd_nomap = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mkv"]
    out_img, note_img = apply_watermark_to_ffmpeg_cmd(
        cmd_nomap,
        {"enabled": True, "mode": "image", "image_path": str(wm_png), "position": "top-right", "opacity": 0.5},
    )
    assert note_img is not None
    maps = [out_img[i + 1] for i in range(len(out_img) - 1) if out_img[i] == "-map"]
    assert maps == ["[vout]", "0:a?", "0:s?"]

    # Text watermark onto existing -filter_complex with apostrophe '
    cmd_fc = [
        "ffmpeg", "-i", "in.mkv", "-i", str(wm_png),
        "-filter_complex", "[0:v]scale=1280:-2[vout]",
        "-map", "[vout]", "-c:v", "libx265", "out.mkv",
    ]
    out_txt, note_txt = apply_watermark_to_ffmpeg_cmd(
        cmd_fc,
        {"enabled": True, "mode": "text", "text": "O'Neill's Clip", "position": "bottom-left", "opacity": 0.6},
    )
    assert note_txt is not None
    assert "-vf" not in out_txt
    fc_txt = out_txt[out_txt.index("-filter_complex") + 1]
    assert "drawtext=" in fc_txt
    assert "O\u2019Neill\u2019s Clip" in fc_txt
    assert "expansion=none" in fc_txt
    assert fc_txt.endswith("[vout]")


def test_hdr_unspecified_vui_and_autocrop_copy_skip():
    from bot.utils.video_filters import (
        _detect_cmd_video_target,
        maybe_apply_hdr_tonemap,
    )

    # HDR tonemap with unspecified color_space / color_primaries injects explicit zscale input overrides
    hdr_unspec = {
        "vcodec": "hevc",
        "color_transfer": "smpte2084",
        "color_primaries": "unspecified",
        "color_space": "unknown",
    }
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "out.mp4"]
    out_hdr, note_hdr = maybe_apply_hdr_tonemap(cmd, hdr_unspec, hdr_mode="auto")
    assert note_hdr is not None
    vf_hdr = out_hdr[out_hdr.index("-vf") + 1]
    assert "pin=bt2020:min=bt2020nc:tin=smpte2084:p=bt2020:m=bt2020nc" in vf_hdr

    # -autocrop stream-copy guard detects both `-c:v copy` and `-c copy`
    assert _detect_cmd_video_target(["ffmpeg", "-i", "in.mkv", "-c:v", "copy", "out.mkv"])[0] == "copy"
    assert _detect_cmd_video_target(["ffmpeg", "-i", "in.mkv", "-c", "copy", "out.mkv"])[0] == "copy"
    transcode_src = Path("bot/workers/auto/transcode.py").read_text(encoding="utf-8")
    assert '_detect_cmd_video_target(cmd)[0] == "copy"' in transcode_src


def test_combined_pipeline_autocrop_hdr_wm_hardsub_norm(tmp_path, monkeypatch):
    from bot.utils.audio_utils import apply_loudnorm_to_ffmpeg_cmd
    from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd
    from bot.utils.video_filters import inject_vf_filter, maybe_apply_hdr_tonemap
    from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd

    monkeypatch.chdir(tmp_path)
    wm_png = tmp_path / "fonts" / "wm.png"
    wm_png.parent.mkdir(exist_ok=True)
    wm_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    srt_file = tmp_path / "eng.srt"
    srt_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")

    hdr_prof = {
        "vcodec": "hevc",
        "color_transfer": "smpte2084",
        "color_primaries": "bt2020",
        "color_space": "bt2020nc",
    }
    ln_stats = {
        "input_i": -24.0, "input_tp": -2.0, "input_lra": 7.0,
        "input_thresh": -34.0, "target_offset": 0.5,
        "target_i": -16.0, "target_tp": -1.5, "target_lra": 11.0,
    }

    # Case A: -autocrop + HDR + text -hardsub + image /wm + bitmap overlay + -norm with -map 0:0 / -map 0:1
    cmd_a = [
        "ffmpeg", "-i", "in.mkv",
        "-map", "0:0", "-map", "0:1", "-map", "0:2",
        "-vf", "scale=1280:-2",
        "-c:v", "libx264", "-c:a", "aac", "-c:s", "copy",
        "out.mkv",
    ]
    cmd_a = inject_vf_filter(cmd_a, "crop=1920:800:0:140", before_scale=True)
    cmd_a, _ = maybe_apply_hdr_tonemap(cmd_a, hdr_prof, hdr_mode="auto")
    cmd_a, hs_note = inject_hardsub_into_ffmpeg_cmd(
        cmd_a, sub_path=str(srt_file), video_stream_indices=[0], subtitle_stream_indices=[2]
    )
    assert hs_note is not None
    cmd_a, wm_note = apply_watermark_to_ffmpeg_cmd(
        cmd_a, {"enabled": True, "mode": "image", "image_path": str(wm_png), "position": "bottom-right", "opacity": 0.5}
    )
    assert wm_note is not None
    cmd_a, ln_note = apply_loudnorm_to_ffmpeg_cmd(cmd_a, ln_stats, audio_stream_indices=[1])
    assert ln_note is not None

    fc_a = cmd_a[cmd_a.index("-filter_complex") + 1]
    assert fc_a.index("crop=1920:800:0:140") < fc_a.index("tonemap=hable") < fc_a.index("scale=1280:-2") < fc_a.index("subtitles=")
    maps_a = [cmd_a[i + 1] for i in range(len(cmd_a) - 1) if cmd_a[i] == "-map"]
    assert maps_a == ["[vout]", "0:1"]
    assert "loudnorm=" in cmd_a[cmd_a.index("-af") + 1]
    assert "aresample=48000" in cmd_a[cmd_a.index("-af") + 1]

    # Case B: Image /wm + Bitmap PGS -hardsub on [0:0] / [0:v:0]
    cmd_b = [
        "ffmpeg", "-i", "in.mkv",
        "-map", "0:0", "-map", "0:1", "-map", "0:2",
        "-c:v", "libx265", "-c:a", "aac", "-c:s", "copy",
        "out.mkv",
    ]
    cmd_b, _ = apply_watermark_to_ffmpeg_cmd(
        cmd_b, {"enabled": True, "mode": "image", "image_path": str(wm_png), "position": "top-left", "opacity": 0.4}
    )
    cmd_b, bmp_note = inject_hardsub_into_ffmpeg_cmd(
        cmd_b, bitmap_sub_rel_idx=0, video_stream_indices=[0], subtitle_stream_indices=[2]
    )
    assert bmp_note is not None
    fc_b = cmd_b[cmd_b.index("-filter_complex") + 1]
    assert "[0:s:0][vout]scale2ref=w=main_w:h=main_h:force_original_aspect_ratio=decrease" in fc_b
    assert "overlay=(W-w)/2:(H-h)/2:eof_action=pass:format=auto[vsub]" in fc_b
    maps_b = [cmd_b[i + 1] for i in range(len(cmd_b) - 1) if cmd_b[i] == "-map"]
    assert maps_b == ["[vsub]", "0:1"]

    # Case C: Custom -filter_complex with [0:v:0] + -autocrop + HDR + text /wm + -norm
    cmd_c = (
        'ffmpeg -i in.mkv -filter_complex "[0:v:0]scale=1280:-2[vout]" '
        '-map "[vout]" -map 0:1 -c:v libx264 -c:a aac out.mkv'
    )
    cmd_c = inject_vf_filter(cmd_c, "crop=1920:800:0:140", before_scale=True)
    cmd_c, _ = maybe_apply_hdr_tonemap(cmd_c, hdr_prof, hdr_mode="auto")
    cmd_c, _ = inject_hardsub_into_ffmpeg_cmd(cmd_c, sub_path=str(srt_file))
    assert "subtitles=" in cmd_c
    assert "crop=1920:800:0:140" in cmd_c


def test_track_utils_attached_pic_mp4_drop_and_hardsub_rewire(tmp_path):
    from bot.utils.sub_utils import (
        _stage_utf8_subtitle_file,
        inject_hardsub_into_ffmpeg_cmd,
    )
    from bot.utils.track_utils import (
        build_map_from_track_policy,
        extract_picker_streams,
    )

    prof = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "mjpeg", "height": 600, "tags": {}, "disposition": {"attached_pic": 1}},
            {"index": 1, "codec_type": "video", "codec_name": "hevc", "height": 1080, "tags": {}, "disposition": {}},
            {"index": 2, "codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "eng"}, "disposition": {}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "eng"}, "disposition": {}},
        ]
    }
    picked = extract_picker_streams(prof)
    assert [p["index"] for p in picked] == [1, 2, 3]

    pol = {"enabled": True, "audio_langs": ["eng"], "sub_langs": ["eng"], "drop_pgs_on_mp4": True}
    # MP4 drops incompatible ass subtitle unless mov_text/tx3g is configured, and maps video via 0:1
    args_mp4, _ = build_map_from_track_policy(prof, pol, out_ext=".mp4")
    maps_mp4 = [args_mp4[i + 1] for i in range(len(args_mp4) - 1) if args_mp4[i] == "-map"]
    assert maps_mp4 == ["0:1", "0:2"]

    args_mov, _ = build_map_from_track_policy(
        prof, pol, out_ext=".mp4", cmd=["ffmpeg", "-i", "in.mkv", "-c:s", "mov_text", "out.mp4"]
    )
    maps_mov = [args_mov[i + 1] for i in range(len(args_mov) - 1) if args_mov[i] == "-map"]
    assert maps_mov == ["0:1", "0:2", "0:3"]

    # -hardsub strips -map 0:<sub_idx> and rewires -map 0:1 when video is stream index 1
    cmd_v1 = [
        "ffmpeg", "-i", "in.mkv",
        "-map", "0:1", "-map", "0:2", "-map", "0:3",
        "-c:v", "libx265", "-c:a", "aac", "-c:s", "copy", "out.mkv",
    ]
    rewired_bmp, note_bmp = inject_hardsub_into_ffmpeg_cmd(
        cmd_v1, bitmap_sub_rel_idx=0, video_stream_indices=[1], subtitle_stream_indices=[3]
    )
    assert note_bmp is not None
    maps_bmp = [rewired_bmp[i + 1] for i in range(len(rewired_bmp) - 1) if rewired_bmp[i] == "-map"]
    assert maps_bmp == ["[vsub]", "0:2"]
    assert "-c:s" not in rewired_bmp

    # Non-UTF-8 (CP1256 Arabic) subtitle normalization -> UTF-8
    cp1256_src = tmp_path / "ar_cp1256.srt"
    utf8_dst = tmp_path / "ar_utf8.srt"
    arabic_text = "1\n00:00:01,000 --> 00:00:02,000\nمرحبا بكم في التجربة\n"
    cp1256_src.write_bytes(arabic_text.encode("cp1256"))
    _stage_utf8_subtitle_file(str(cp1256_src), str(utf8_dst))
    assert utf8_dst.read_text(encoding="utf-8") == arabic_text


# ======================================================================
# F39 + F40 + F59 + F60: Target-Size, Screenshot Cleanup, Loudnorm, Compare
# ======================================================================


@pytest.mark.asyncio
async def test_target_size_crf_update_nvenc_and_audio_budget(tmp_path):
    from bot.utils.sample_utils import build_crf_updated_template
    from bot.utils.target_size import (
        _estimate_audio_bytes,
        estimate_crf_for_target_size,
    )

    # Plain template inserts -crf BEFORE output placeholder `{}`
    updated = build_crf_updated_template("ffmpeg -i {} {} -y", 25)
    assert updated == 'ffmpeg -i "{}" -crf 25 "{}" -y'

    # NVENC CQ/VBR keeps `-b:v 0` while stripping non-zero `-b:v`
    nv_zero = build_crf_updated_template("ffmpeg -i {} -c:v hevc_nvenc -rc vbr -cq 28 -b:v 0 {} -y", 22)
    assert "-b:v 0" in nv_zero
    assert "-cq 22" in nv_zero

    nv_rate = build_crf_updated_template("ffmpeg -i {} -c:v hevc_nvenc -b:v 5M {} -y", 22)
    assert "-b:v 5M" not in nv_rate
    assert "-cq 22" in nv_rate

    # -map 0:1 audio budget uses stream index 1 bitrate instead of all streams
    meta = {
        "has_audio": True,
        "duration": 100.0,
        "bitrate": 2_000_000,
        "audio_streams": [
            {"index": 1, "codec_name": "aac", "bit_rate": 128_000, "channels": 2},
            {"index": 2, "codec_name": "flac", "bit_rate": 1_000_000, "channels": 6},
        ],
    }
    b_map1 = _estimate_audio_bytes('ffmpeg -i "{}" -map 0:0 -map 0:1 -c:v libx265 -c:a copy "{}"', 100.0, meta)
    assert b_map1 == pytest.approx(128_000 * 100.0 / 8.0)

    # Removing 35% video_budget floor: when audio exceeds target, clamp to max_crf with warning (no overshoot floor)
    with patch("bot.utils.target_size.probe_media_profile", new=AsyncMock(return_value=meta)), \
         patch("bot.utils.target_size._run_probe_slices", new=AsyncMock(side_effect=[500_000, 300_000])):
        chosen_crf, _, ts_note = await estimate_crf_for_target_size(
            "in.mkv",
            'ffmpeg -i "{}" -c:v libx265 -c:a aac -b:a 320k "{}"',
            target_bytes=500_000,  # 320kbps * 100s = 4MB >> 500KB target
            duration=100.0,
            work_dir=str(tmp_path),
            meta=meta,
        )
    assert chosen_crf == 38
    assert "audio exceeds target budget" in ts_note


@pytest.mark.asyncio
async def test_screenshot_extract_frame_cleanup_and_cancel_kill(tmp_path):
    from bot.utils.screenshot_utils import _extract_frame

    # Case 1: Non-zero exit code removes its partial 0-byte candidate.
    out_fail = tmp_path / "fail.jpg"
    proc_fail = MagicMock()
    proc_fail.returncode = 1
    proc_fail.stdout.read = AsyncMock(return_value=b"")
    proc_fail.stderr.read = AsyncMock(side_effect=[b"error", b""])
    proc_fail.wait = AsyncMock(return_value=1)
    failure_candidates = []

    async def _failed_process(*args, **kwargs):
        candidate = Path(args[-2])
        candidate.write_bytes(b"")
        failure_candidates.append(candidate)
        return proc_fail

    with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_failed_process)):
        ok = await _extract_frame("in.mkv", 5.0, str(out_fail))
    assert ok is False
    assert not out_fail.exists()
    assert len(failure_candidates) == 1 and not failure_candidates[0].exists()

    # Case 2: CancelledError kills the subprocess and removes its candidate.
    out_cancel = tmp_path / "cancel.jpg"
    proc_cancel = MagicMock()
    proc_cancel.returncode = None
    proc_cancel.pid = None
    cancel_candidates = []

    def _kill_side_effect():
        proc_cancel.returncode = -9

    async def _cancelled_process(*args, **kwargs):
        candidate = Path(args[-2])
        candidate.write_bytes(b"partial")
        cancel_candidates.append(candidate)
        return proc_cancel

    proc_cancel.kill = MagicMock(side_effect=_kill_side_effect)
    proc_cancel.wait = AsyncMock(return_value=-9)
    proc_cancel.stdout.read = AsyncMock(return_value=b"")
    proc_cancel.stderr.read = AsyncMock(side_effect=asyncio.CancelledError())
    with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=_cancelled_process)):
        with pytest.raises(asyncio.CancelledError):
            await _extract_frame("in.mkv", 5.0, str(out_cancel))
    proc_cancel.kill.assert_called_once()
    proc_cancel.wait.assert_awaited_once()
    assert not out_cancel.exists()
    assert len(cancel_candidates) == 1 and not cancel_candidates[0].exists()


@pytest.mark.asyncio
async def test_loudnorm_aresample_and_filter_complex_numeric_audio_pad(tmp_path):
    from bot.utils.audio_utils import analyze_loudness, apply_loudnorm_to_ffmpeg_cmd

    stats = {
        "input_i": -23.5, "input_tp": -1.5, "input_lra": 6.5,
        "input_thresh": -33.5, "target_offset": 0.4,
        "target_i": -16.0, "target_tp": -1.5, "target_lra": 11.0,
    }

    # Injects aresample=48000 by default and splices [0:1] inside -filter_complex
    cmd_fc = [
        "ffmpeg", "-i", "in.mkv",
        "-filter_complex", "[0:1]volume=1.2[aout]",
        "-map", "0:0", "-map", "[aout]", "-c:v", "libx265", "-c:a", "aac", "out.mkv",
    ]
    out_fc, note = apply_loudnorm_to_ffmpeg_cmd(cmd_fc, stats, audio_stream_indices=[1])
    assert note is not None
    fc_str = out_fc[out_fc.index("-filter_complex") + 1]
    assert "[0:1]loudnorm=" in fc_str
    assert "aresample=48000[apre1];[apre1]volume=1.2[aout]" in fc_str

    # Omits aresample=48000 when -ar is already explicitly set
    cmd_ar = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "aac", "-ar", "44100", "out.mkv"]
    out_ar, _ = apply_loudnorm_to_ffmpeg_cmd(cmd_ar, stats)
    assert "aresample=48000" not in out_ar[out_ar.index("-af") + 1]

    # analyze_loudness supports explicit stream_spec="0:1"
    src_file = tmp_path / "in.mkv"
    src_file.write_bytes(b"fake")
    sample_json = (
        '{"input_i":"-20.0","input_tp":"-1.0","input_lra":"6.0",'
        '"input_thresh":"-30.0","output_i":"-16.0","output_tp":"-1.5",'
        '"output_lra":"6.0","output_thresh":"-26.0","normalization_type":"linear","target_offset":"0.0"}'
    )
    with patch("bot.utils.audio_utils.run_subprocess_exec", new=AsyncMock(return_value=(0, "", sample_json))) as run_mock:
        parsed = await analyze_loudness(str(src_file), stream_spec="0:1")
    assert parsed is not None
    called_argv = run_mock.await_args.args[0]
    assert "-map" in called_argv
    assert called_argv[called_argv.index("-map") + 1] == "0:1"


@pytest.mark.asyncio
async def test_compare_vmaf_threads_src_uri_persistence_and_vmaf_cache(tmp_path):
    from bot.utils import compare_utils
    from bot.workers.handlers.media_tools import compare_cmd

    # 1. libvmaf includes capped n_threads
    fg = compare_utils.build_metrics_filtergraph(
        src_width=1920, src_height=1080, enc_width=1920, enc_height=1080,
        use_vmaf=True, vmaf_threads=3,
    )
    assert "libvmaf=n_threads=3:shortest=1,nullsink" in fg

    # 2. src_uri persistence in record_compare_pair + lookup_compare_source + compare_cmd
    orig_pairs = dict(compare_utils._COMPARE_PAIRS)
    try:
        compare_utils._COMPARE_PAIRS.clear()
        compare_utils.record_compare_pair(
            12345, 999,
            src_chat_id=12345,
            src_msg_id=None,
            src_name="ep01.mkv",
            enc_name="ep01_enc.mkv",
            src_uri="https://example.com/video/ep01.mkv?token=abc",
        )
        rec = compare_utils.lookup_compare_source(12345, 999)
        assert rec is not None
        assert rec["src_uri"] == "https://example.com/video/ep01.mkv?token=abc"

        owner = int(str(conf.OWNER).split()[0])
        ev = MagicMock()
        ev.sender_id = owner
        ev.chat_id = 12345
        ev.id = 1000
        ev.is_reply = True
        ev.reply_to_msg_id = 999
        ev.reply = AsyncMock(return_value=MagicMock(id=1001, chat_id=12345))
        ev.get_reply_message = AsyncMock(return_value=SimpleNamespace(id=999, document=True, video=None))

        pyro_rep = SimpleNamespace(id=999, video=None, document=SimpleNamespace(file_name="ep01_enc.mkv", file_size=1024))
        pyro_cli = MagicMock()
        pyro_cli.get_messages = AsyncMock(return_value=pyro_rep)
        enc_file = tmp_path / "ep01_enc.mkv"
        enc_file.write_bytes(b"enc")

        with patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=[(2, 1, 6, "", ("93.184.216.34", 443))])), \
             patch("bot.workers.handlers.media_tools._resolve_pyro_message", new=AsyncMock(return_value=pyro_rep)), \
             patch("bot.workers.handlers.media_tools._download_compare_media", new=AsyncMock(return_value=(str(enc_file), "ep01_enc.mkv", None))), \
             patch("bot.workers.handlers.media_tools.reply_message", new=AsyncMock(return_value=MagicMock(edit=AsyncMock()))) as rep_mock, \
             patch("bot.workers.handlers.media_tools.edit_message", new=AsyncMock()), \
             patch("bot.utils.compare_utils.run_quality_comparison", new=AsyncMock(side_effect=RuntimeError("stop-after-dispatch"))) as cmp_mock:
            await compare_cmd(ev, "", pyro_cli)
        assert cmp_mock.await_count == 1
        assert cmp_mock.await_args.args[0] == "https://example.com/video/ep01.mkv?token=abc"
        rep_mock.assert_awaited()
    finally:
        compare_utils._COMPARE_PAIRS.clear()
        compare_utils._COMPARE_PAIRS.update(orig_pairs)

    # 3. _LIBVMAF_AVAILABLE = False caching when libvmaf pass fails & SSIM+PSNR fallback succeeds
    orig_vmaf_avail = compare_utils._LIBVMAF_AVAILABLE
    try:
        compare_utils._LIBVMAF_AVAILABLE = True
        meta = {"duration": 60.0, "width": 1280, "height": 720}
        ssim_psnr_err = (
            "[Parsed_ssim_0 @ 0x1] SSIM Y:0.990000 U:0.995000 V:0.995000 All:0.991000 (20.457575)\n"
            "[Parsed_psnr_1 @ 0x2] PSNR y:42.00 u:44.00 v:45.00 average:42.50 min:38.00 max:48.00\n"
        )
        run_calls = [
            (1, "", "No such filter: 'libvmaf'"),
            (0, "", ssim_psnr_err),
            (0, "", ssim_psnr_err),
            (0, "", ssim_psnr_err),
        ]
        with patch("bot.utils.compare_utils.probe_media_details", new=AsyncMock(return_value=meta)), \
             patch("bot.utils.compare_utils.run_subprocess_exec", new=AsyncMock(side_effect=run_calls)), \
             patch("bot.utils.compare_utils._extract_single_frame_png", new=AsyncMock(return_value=False)):
            res = await compare_utils.run_quality_comparison(
                "src.mkv", "enc.mkv", work_dir=str(tmp_path)
            )
        assert compare_utils._LIBVMAF_AVAILABLE is False
        assert res["metrics"]["vmaf_available"] is False
        assert res["metrics"]["ssim"] == pytest.approx(0.991)
    finally:
        compare_utils._LIBVMAF_AVAILABLE = orig_vmaf_avail
