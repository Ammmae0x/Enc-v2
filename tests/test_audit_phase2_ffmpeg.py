"""Phase 2 regression tests for FFmpeg stream mapping, filters, smart remux, sanity gate, and media guards."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.utils import (
    audio_utils,
    compare_utils,
    media_profile,
    os_utils,
    quality_utils,
    sample_utils,
    sub_utils,
    target_size,
    video_filters,
    video_intel,
    watermark_utils,
    web_subs,
)
from bot.workers.auto import transcode_ladder, transcode_prep
from bot.workers.encoders import encode_cmd, encode_fallback


def test_f03_negative_map_never_drops_audio_and_dispositions_respect_neg_audio():
    profile = {
        "audio_streams": [
            {"index": 1, "codec_name": "aac", "channels": 2, "bit_rate": 128_000},
            {"index": 2, "codec_name": "eac3", "channels": 6, "bit_rate": 384_000},
        ]
    }
    # -map -0:s:0 must NOT drop audio stream at index 1 or position 0
    tokens = ["ffmpeg", "-i", "in.mkv", "-map", "0", "-map", "-0:s:0", "-c:v", "libx265", "out.mkv"]
    mapped = audio_utils._resolve_mapped_audio_streams(tokens, profile)
    assert [s["index"] for s in mapped] == [1, 2]

    # -map -0:v:0 / -0:d:0 / -0:t:0 also leave audio untouched
    tokens_vdt = ["ffmpeg", "-i", "in.mkv", "-map", "0", "-map", "-0:v:0", "-map", "-0:d:0", "-map", "-0:t:0", "out.mkv"]
    assert [s["index"] for s in audio_utils._resolve_mapped_audio_streams(tokens_vdt, profile)] == [1, 2]

    # -map -0:a:0 removes only audio stream 0
    tokens_drop_a0 = ["ffmpeg", "-i", "in.mkv", "-map", "0", "-map", "-0:a:0", "out.mkv"]
    assert [s["index"] for s in audio_utils._resolve_mapped_audio_streams(tokens_drop_a0, profile)] == [2]

    # -map= syntax works for output_needs_audio and _resolve_mapped_audio_streams
    assert audio_utils.output_needs_audio(["ffmpeg", "-i", "in.mkv", "-map=0:v", "out.mkv"], profile) is False
    assert audio_utils.output_needs_audio(["ffmpeg", "-i", "in.mkv", "-AN", "out.mkv"], profile) is False
    assert audio_utils.output_needs_audio(["ffmpeg", "-i", "in.mkv", "-map", "0:v", "-lavfi", "[0:1]loudnorm[aout]", "out.mkv"], profile) is True

    # transcode_prep._extract_map_kept_stream_indices respects -map -0:a:1
    src_meta = {
        "audio_streams": [{"index": 1}, {"index": 2}],
        "subtitle_streams": [{"index": 3}],
    }
    kept_a, kept_s = transcode_prep._extract_map_kept_stream_indices(
        ["-map", "0", "-map", "-0:a:1"], src_meta
    )
    assert kept_a == [1]
    assert kept_s == [3]


def test_f04_filter_complex_respects_probed_video_indices_and_skips_movie_chains():
    # [0:0] is audio (video is index 1)
    fc = "[0:0]aresample=48000[aout];[0:1]format=yuv420p[vout]"
    out_fc = video_filters._insert_into_filter_complex(
        fc, "zscale=t=linear", before_scale=True, video_stream_indices=[1]
    )
    assert "[0:0]zscale" not in out_fc
    assert "[0:1]zscale=t=linear" in out_fc

    # Ladder graph must skip movie= watermark chain and audio chains when scaling
    graph = "movie=logo.png,scale=100:-1[wm];[0:0]aresample=48000[aout];[0:1][wm]overlay=10:10[vout]"
    scaled = transcode_ladder._scale_video_graph(
        graph, "scale=-2:720", {"[vout]"}, video_stream_indices=[1]
    )
    assert "movie=logo.png,scale=100:-1[wm]" in scaled
    assert "[0:0]aresample=48000[aout]" in scaled
    assert "scale=-2:720" in scaled and "[vout]" in scaled

    # sub_utils bitmap overlay skips [0:0] when video_stream_indices=[1]
    cmd = ["ffmpeg", "-i", "in.mkv", "-filter_complex", "[0:0]aresample=48000[a];[0:1]scale=1280:-2[v]", "out.mkv"]
    rew = sub_utils._inject_bitmap_sub_overlay(cmd, 0, video_stream_indices=[1])
    assert rew is not None
    fc_idx = rew.index("-filter_complex")
    assert "[0:s:0][0:1]" in rew[fc_idx + 1]
    assert "[0:s:0][0:0]" not in rew[fc_idx + 1]


def test_f05_smart_remux_guards_pix_fmt_zero_bitrate_and_cv0():
    cmd_10_to_8 = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-pix_fmt", "yuv420p", "out.mkv"]
    meta_10 = {"vcodec": "hevc", "pix_fmt": "yuv420p10le", "width": 1920, "height": 1080, "vbitrate_bps": 1_500_000}
    _, ok, _ = encode_fallback.maybe_prepare_smart_remux(cmd_10_to_8, meta_10, max_kbps=2500, max_height=1080)
    assert ok is False

    # Same pix_fmt still remuxes cleanly
    meta_8 = {"vcodec": "hevc", "pix_fmt": "yuv420p", "width": 1920, "height": 1080, "vbitrate_bps": 1_500_000}
    rew_ok, ok_same, _ = encode_fallback.maybe_prepare_smart_remux(cmd_10_to_8, meta_8, max_kbps=2500, max_height=1080)
    assert ok_same is True and rew_ok[rew_ok.index("-c:v") + 1] == "copy"

    # Zero/missing bitrate fails closed when max_kbps > 0
    cmd_plain = ["ffmpeg", "-i", "in.mkv", "-c:v:0", "libx265", "out.mkv"]
    _, ok_zero, _ = encode_fallback.maybe_prepare_smart_remux(
        cmd_plain, {"vcodec": "hevc", "vbitrate_bps": 0}, max_kbps=2500, max_height=1080
    )
    assert ok_zero is False

    # -c:v:0 is matched and rewritten to copy when bitrate is valid
    rew_cv0, ok_cv0, _ = encode_fallback.maybe_prepare_smart_remux(
        cmd_plain, {"vcodec": "hevc", "vbitrate_bps": 1_200_000}, max_kbps=2500, max_height=1080
    )
    assert ok_cv0 is True
    assert rew_cv0[rew_cv0.index("-c:v:0") + 1] == "copy"


def test_f13_sanity_gate_does_not_delete_kept_original_and_retires_first():
    code = Path("bot/workers/auto/transcode_encode.py").read_text(encoding="utf-8")
    start = 0
    hits = 0
    while (gate_idx := code.find('err_type="OUTPUT_INVALID"', start)) != -1:
        hits += 1
        window = code[gate_idx : gate_idx + 600]
        assert window.index("retire_job") < window.index("s_remove")
        assert "not ctx.kept_original_path" in window
        start = gate_idx + 1
    assert hits == 2


def test_f19_stream_specifiers_opus_layouts_ladder_websubs_and_metadata_guards():
    # build_standalone_norm_argv adds _OPUS_LAYOUTS and -mapping_family 1 for libopus surround
    opts = audio_utils.NormOptions(codec="libopus", bitrate="192k", channels=None)
    stats = {"input_i": -18.0, "input_tp": -1.0, "input_lra": 8.0, "input_thresh": -28.0, "target_offset": 0.5}
    argv = audio_utils.build_standalone_norm_argv("in.mkv", "out.mkv", stats, opts)
    assert "-mapping_family" in argv and argv[argv.index("-mapping_family") + 1] == "1"
    assert "aformat=channel_layouts=" in argv[argv.index("-af") + 1]

    # apply_smart_audio_policy uses full _OPUS_LAYOUTS (includes 5.0/6.1/3.0/quad)
    surround_prof = {"audio_streams": [{"index": 1, "codec_name": "ac3", "channels": 5, "bit_rate": 448_000}]}
    sa_cmd, _ = audio_utils.apply_smart_audio_policy(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:a", "libopus", "out.mkv"],
        surround_prof,
        policy="copy_compact",
    )
    assert "-filter:a:0" in sa_cmd
    assert "5.0" in sa_cmd[sa_cmd.index("-filter:a:0") + 1]

    # filter_ladder_rungs never returns odd height 719
    assert transcode_ladder.filter_ladder_rungs([1080, 720], 719) == [718]
    assert transcode_ladder.filter_ladder_rungs([719, 481], 1080) == [718, 480]

    # apply_cgroup_tune ignores -c:v:1 copy (attached_pic)
    tuned, note = encode_cmd.apply_cgroup_tune(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-c:v:1", "copy", "out.mkv"],
        cgroup_vcpus=2,
        cgroup_mem_bytes=1024**3,
    )
    assert note is not None and "-threads" in tuned

    # ensure_compatible_output_container catches -c copy with subs and hevc_nvenc -> .m4v
    _, out_mp4, _ = video_filters.ensure_compatible_output_container(
        ["ffmpeg", "-i", "in.mkv", "-c", "copy", "out.mp4"],
        "out.mp4",
        src_meta={"subtitle_streams": [{"index": 2, "codec_name": "hdmv_pgs_subtitle"}]},
    )
    assert out_mp4 == "out.mkv"
    _, out_m4v, _ = video_filters.ensure_compatible_output_container(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "hevc_nvenc", "out.m4v"],
        "out.m4v",
    )
    assert out_m4v == "out.mkv"

    # video_intel drops ttml/eia_608 on MP4 and uses 0:V:0 in copy_streams
    vi_args = video_intel.tracks(
        ["ffmpeg", "-i", "in.mkv", "-map", "0:v:0", "-map", "0:s"],
        {
            "audio_streams": [],
            "subtitle_streams": [
                {"index": 1, "codec_name": "ttml"},
                {"index": 2, "codec_name": "eia_608"},
                {"index": 3, "codec_name": "subrip"},
            ],
        },
        {"audio_lang_filter": "", "subtitle_hygiene": True, "subtitle_lang_filter": ""},
        ".mp4",
    )
    assert "0:1" not in vi_args and "0:2" not in vi_args and "0:3" in vi_args
    assert "0:V:0" in video_intel.copy_streams(["ffmpeg", "-i", "in.mkv", "-c:v", "libx265"])

    # watermark_utils keeps format=auto on overlay
    wm_src = Path("bot/utils/watermark_utils.py").read_text(encoding="utf-8")
    assert wm_src.count("overlay={coords}:format=auto[vout]") == 2

    # media_profile handles "channels": "N/A"
    parsed = media_profile.parse_ffprobe_payload(
        {"streams": [{"index": 0, "codec_type": "audio", "codec_name": "aac", "channels": "N/A"}]},
        "clip.mkv",
    )
    assert parsed["audio_tracks"][0]["channels"] == 0

    # compare_utils factors SAR into AR and uses [0:V]/[1:V]
    fg = compare_utils.build_metrics_filtergraph(
        src_width=720, src_height=480, enc_width=640, enc_height=480,
        src_meta={"sample_aspect_ratio": "8:9"}, enc_meta={"sample_aspect_ratio": "1:1"},
    )
    assert "[0:V]" in fg and "[1:V]" in fg and "setsar=1" in fg

    # web_subs.inject preserves trailing -loglevel error and overrides -c:s:0 copy on MP4
    with patch("bot.utils.web_subs.checked", return_value="/tmp/fake.srt"):
        ws_cmd, _ = web_subs.inject(
            ["ffmpeg", "-i", "in.mkv", "-c:s:0", "copy", "out.mp4", "-loglevel", "error"],
            {"web_subtitle": "/tmp/fake.srt", "subtitle_mode": "softsub"},
            profile={"subtitle_streams": []},
        )
    assert ws_cmd[-2:] == ["-loglevel", "error"]
    assert "copy" not in ws_cmd
    assert "-c:s" in ws_cmd and ws_cmd[ws_cmd.index("-c:s") + 1] == "mov_text"

    # target_size handles N/A channels and codec token check
    assert target_size._extract_vcodec_token(["ffmpeg", "-i", "av1_clip.mkv", "-c:v", "libx265", "out.mkv"]) == "libx265"
    assert target_size._detect_crf_bounds(["ffmpeg", "-i", "av1_clip.mkv", "-c:v", "libx265", "out.mkv"]) == (22.0, 28.0, 14.0, 38.0)

    # build_crf_updated_template ignores codec name in filename
    updated_tpl = sample_utils.build_crf_updated_template("ffmpeg -i libx265.mkv -c:v libsvtav1 -crf 30 out.mkv", 31.4)
    assert "-crf 32" in updated_tpl


@pytest.mark.asyncio
async def test_f19_real_ffmpeg_51_side_opus_and_leading_dash_probe(tmp_path: Path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")

    # Synthesize 1s clip with 5.1(side) audio and leading-dash filename
    src = tmp_path / "-lead.mkv"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
            "-f", "lavfi", "-i", "sine=f=440:d=1",
            "-af", "pan=5.1(side)|FL=c0|FR=c0|FC=c0|LFE=c0|SL=c0|SR=c0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            str(src),
        ],
        check=True,
    )

    # Probe leading-dash filename via cwd + basename
    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        prof = await media_profile.probe_media_profile("-lead.mkv", raise_on_error=True)
        assert prof["width"] == 64 and prof["height"] == 64
        raw = await sample_utils.run_ffprobe_json("-lead.mkv")
        assert len(raw["streams"]) == 2
    finally:
        os.chdir(cwd)

    # Run real FFmpeg with build_standalone_norm_argv -> libopus on 5.1(side)
    out = tmp_path / "norm_out.mkv"
    stats = {"input_i": -20.0, "input_tp": -1.5, "input_lra": 5.0, "input_thresh": -30.0, "target_offset": 0.0}
    norm_argv = audio_utils.build_standalone_norm_argv(
        str(src), str(out), stats, audio_utils.NormOptions(codec="libopus", bitrate="192k", channels=None)
    )
    subprocess.run(norm_argv, check=True)
    assert out.is_file() and out.stat().st_size > 0

    # Verify os_utils rotation parsing handles float strings like "90.0"
    fake_json = '{"streams":[{"codec_type":"video","width":1920,"height":1080,"side_data_list":[{"rotation":"90.0"}]}],"format":{"duration":"1.0"}}'
    with patch("bot.utils.os_utils.enshell", AsyncMock(return_value=(0, fake_json, ""))):
        dur, w, h = await os_utils.get_video_metadata(str(src))
    assert (dur, w, h) == (1, 1080, 1920)
