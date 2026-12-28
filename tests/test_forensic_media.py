"""Small, deterministic FFmpeg mux, encode and inspection regressions."""

import asyncio
import json
import shutil
import struct
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from bot.config import _bot
from bot.utils import audio_utils as audio, intel_settings, media_profile, os_utils
from bot.utils import (
    quality_utils as quality,
    video_filters as filters,
    video_intel,
    web_subs,
)
from bot.utils.watermark_utils import apply_watermark_to_ffmpeg_cmd
from bot.workers.auto.transcode_encode import _finalize_media_policy
from bot.workers.auto.transcode_ladder import apply_ladder_height_to_cmd

FF = ["ffmpeg", "-v", "error", "-y"]
VIDEO = ["-f", "lavfi", "-i", "testsrc2=s=320x240:d=1"]
SINE = ["-f", "lavfi", "-i", "sine=d=1"]
SRT = "1\n00:00:00,000 --> 00:00:00,900\nHi\n"
STATS = dict(input_i=-24, input_tp=-2, input_lra=7, input_thresh=-34, target_offset=0.5)


def run(cmd):
    subprocess.run(cmd, check=True, timeout=20)
    data = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", cmd[-1]], timeout=10
    )
    return json.loads(data)["streams"]


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture(scope="module")
def bitmap_template(tmp_path_factory):
    # One 2x2 HDMV PGS object, then an empty presentation at 0.5s.
    root = tmp_path_factory.mktemp("bitmap_template")
    with (root / "sub.sup").open("wb") as f:

        def segment(kind, payload, timestamp=0):
            data = bytes.fromhex(payload)
            f.write(struct.pack(">2sIIBH", b"PG", timestamp, 0, kind, len(data)) + data)

        segment(22, "0140 00f0 10 0000 80 00 00 01 0000 00 00 0020 0020")
        segment(23, "01 00 0020 0020 0002 0002")
        segment(20, "00 00 01 eb 80 80 ff")
        segment(21, "0000 00 c0 00000c 0002 0002 01010000 01010000")
        segment(128, "")
        segment(22, "0140 00f0 10 0001 00 00 00 00", 45000)
        segment(128, "", 45000)
    streams = run(
        FF
        + VIDEO
        + SINE
        + [
            "-i",
            str(root / "sub.sup"),
            "-map",
            "0",
            "-map",
            "1",
            "-map",
            "2",
            "-c:s",
            "copy",
            str(root / "src.mkv"),
        ]
    )

    return root, streams


@pytest.fixture
def bitmap(bitmap_template, tmp_path):
    # The actual mux/encode assertions still run in each workspace; only
    # identical synthetic fixture creation is shared.
    root, streams = bitmap_template
    for name in ("sub.sup", "src.mkv"):
        shutil.copyfile(root / name, tmp_path / name)
    return deepcopy(streams)


@pytest.mark.parametrize("layout", ["5.1", "7.1"])
def test_auto_audio_copy_and_opus_layouts(layout):
    run(
        FF + ["-f", "lavfi", "-i", f"anullsrc=cl={layout}:d=1", "-c:a", "aac", "in.m4a"]
    )
    cmd, _ = audio.optimize_audio_args(
        FF + ["-i", "in.m4a", "out.mkv"],
        [dict(channels=6 if layout == "5.1" else 8, codec_name="aac", bit_rate=128000)],
        "auto",
    )
    assert "-af" not in cmd and run(cmd)[0]["codec_name"] == "aac"
    for layouts in (["3.0(back)"], ["stereo", "5.1(side)"]):
        args = FF.copy()
        for item in layouts:
            args += ["-f", "lavfi", "-i", f"anullsrc=cl={item}:d=1"]
        for i in range(len(layouts)):
            args += ["-map", str(i)]
        cmd, _ = audio.optimize_audio_args(
            args + ["opus.mkv"],
            [dict(codec_name="flac", channels=3 if len(layouts) == 1 else 2)],
            "auto",
        )
        tracks = run(cmd)
        assert all(st["codec_name"] == "opus" for st in tracks)
        if len(layouts) == 2:
            assert [st["channels"] for st in tracks] == [2, 6]


def test_mp4_m4v_container_compatibility():
    Path("s.srt").write_text(SRT)
    for ext in ("mp4", "m4v"):
        out = "out." + ext
        cmd, out, _ = filters.ensure_compatible_output_container(
            FF + VIDEO + ["-i", "s.srt", "-map", "0", "-map", "1", "-c:s", "copy", out],
            out,
        )
        assert out.endswith(".mkv") and run(cmd)[1]["codec_name"] == "subrip"
    p = dict(
        video_streams=[{}],
        audio_streams=[],
        subtitle_streams=[],
        fps=25,
        rotation=0,
        width=320,
        height=240,
        vbitrate_bps=100000,
        vcodec="hevc",
        pix_fmt="yuv420p",
    )
    cmd = video_intel.transform(
        FF + ["-i", "in.mkv", "-c:v", "libx264", "out.m4v"],
        "out.m4v",
        p,
        dict(intel_settings.DEFAULTS, smart_low_bitrate_bypass=True),
        {},
    )
    assert "libx264" in cmd


@pytest.mark.parametrize("mode", ["softsub", "hardsub"])
def test_web_subs_with_bitmap_sources(bitmap, mode):
    path = "temp/web_subs/" + "a" * 32 + ".srt"
    web_subs.store(path, SRT.encode())
    cmd, _ = web_subs.inject(
        FF
        + ["-i", "src.mkv", "-map", "0:0", "-map", "0:2", "-c:v", "libx264", "out.mp4"],
        dict(web_subtitle=path, subtitle_mode=mode),
    )
    assert [s["codec_name"] for s in run(cmd)] == (
        ["h264", "mov_text"] if mode == "softsub" else ["h264"]
    )


async def test_video_only_tracks_pass_sanity_gate(bitmap):
    cmd = FF + ["-i", "src.mkv", "-map", "0:0", "-c:v", "copy", "video.mkv"]
    await asyncio.to_thread(run, cmd)
    profile = await media_profile.probe_media_profile("src.mkv")
    assert profile["has_audio"]
    contract = {"need_audio": audio.output_needs_audio(cmd, profile)}
    assert (
        await os_utils.validate_output_file("video.mkv", "src.mkv", contract=contract)
    )[0]
    assert not (
        await os_utils.validate_output_file("video.mkv", "src.mkv", contract={})
    )[0]


def test_loudnorm_opus_surround_layout():
    cmd, _ = audio.apply_loudnorm_to_ffmpeg_cmd(
        FF
        + [
            "-f",
            "lavfi",
            "-i",
            "sine=d=1,aformat=channel_layouts=5.1(side)",
            "-c:a",
            "libopus",
            "out.mka",
        ],
        STATS,
    )
    st = run(cmd)[0]
    assert (st["channels"], st["codec_name"]) == (6, "opus")


def test_bitmap_hygiene_preserves_subtitle_codec(bitmap):
    cmd = video_intel.tracks(
        FF + ["-i", "src.mkv", "-map", "0"],
        {"subtitle_streams": [bitmap[2]]},
        dict(intel_settings.DEFAULTS, subtitle_hygiene=True),
        ".mkv",
    )
    assert run(cmd + ["out.mkv"])[2]["codec_name"] == "hdmv_pgs_subtitle"


def test_ladder_bitmap_and_escaped_filtergraph(bitmap):
    run(
        FF
        + [
            "-i",
            "src.mkv",
            "-map",
            "0:a",
            "-map",
            "0:v",
            "-map",
            "0:s",
            "-c",
            "copy",
            "reorder.mkv",
        ]
    )
    graph = "[0:s:0][0:1]scale2ref=w=main_w:h=main_h[hsub][vref];[vref][hsub]overlay=eof_action=pass[vsub]"
    cmd = apply_ladder_height_to_cmd(
        FF
        + ["-i", "reorder.mkv", "-filter_complex", graph, "-map", "[vsub]", "out.mkv"],
        144,
    )
    assert run(cmd)[0]["height"] == 144
    font = Path(__file__).resolve().parents[1] / "fonts" / "Imprima_Love.ttf"
    escaped = rf"[0:v]drawtext=fontfile='{font.as_posix()}':text=\[demo\][v]"
    cmd = apply_ladder_height_to_cmd(
        FF + ["-i", "src.mkv", "-filter_complex", escaped, "-map", "[v]", "out.mkv"],
        144,
    )
    assert escaped[:-3] + ",scale=-2:144[v]" in cmd
    assert run(cmd)[0]["height"] == 144


def test_watermark_audio_first_stream_order():
    tracks = run(FF + SINE + VIDEO + ["-map", "0", "-map", "1", "src.mkv"])
    Image.new("RGB", (32, 32), "red").save("logo.png")
    cmd, _ = apply_watermark_to_ffmpeg_cmd(
        FF + ["-i", "src.mkv", "-map", "0:0", "-map", "0:1", "out.mkv"],
        {"mode": "image", "image_path": "logo.png"},
        {"video_streams": [tracks[1]]},
    )
    assert [st["codec_type"] for st in run(cmd)] == ["audio", "video"]


@pytest.fixture(scope="module")
def hdr_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("hdr_template") / "hdr.mkv"
    run(
        FF
        + VIDEO
        + [
            "-pix_fmt",
            "yuv420p10le",
            "-c:v",
            "ffv1",
            "-color_trc",
            "smpte2084",
            str(path),
        ]
    )

    return path


@pytest.fixture
def hdr(hdr_template, tmp_path):
    shutil.copyfile(hdr_template, tmp_path / "hdr.mkv")


async def test_retry_metrics_crop_and_unknown_hdr(hdr, monkeypatch):
    cmd = FF + [
        "-i",
        "hdr.mkv",
        "-vf",
        "crop=288:208:0:0," + filters.build_hdr_tonemap_filter(src_profile={}),
        "-c:v",
        "libx264",
        "-crf",
        "42",
        "out.mkv",
    ]
    await asyncio.to_thread(run, cmd)
    original = quality.metrics
    calls = []

    async def measure(*args, **kwargs):
        calls.append(kwargs)
        return await original(*args, **kwargs, windows=(0.5,))

    monkeypatch.setattr(quality, "metrics", measure)

    async def execute(args, candidate):
        await asyncio.to_thread(run, args)

    info = {"autocrop_filter": "crop=288:208:0:0", "hdr_tonemap": "hable"}
    await quality.measure_and_retry(
        "hdr.mkv",
        "out.mkv",
        1,
        info,
        dict(
            auto_quality_retry=True, quality_ssim_threshold=1, quality_retry_crf_step=20
        ),
        cmd,
        execute,
    )
    assert len(calls) == 2 and calls[0] == calls[1]
    assert info["ssim"] > info["retry_old_ssim"]


async def policy(cmd, **settings):
    ctx = NS(
        decisions={},
        policies=dict(intel_settings.DEFAULTS, **settings),
        target_size_note=None,
        hdr_note=None,
        watermark_note=None,
        hardsub_note=None,
        dl=cmd[cmd.index("-i") + 1],
        out=cmd[-1],
        name="src.mkv",
        smart_remuxed=False,
        _src_meta=None,
    )
    return await _finalize_media_policy(ctx, cmd, False, False)


async def test_cgroup_tuning_preserves_smart_bypass(monkeypatch):
    await asyncio.to_thread(
        run, FF + VIDEO + ["-c:v", "libx264", "-crf", "36", "src.mp4"]
    )
    cmd = await policy(
        FF + ["-i", "src.mp4", "-c:v", "libx265", "-crf", "24", "out.mkv"],
        smart_low_bitrate_bypass=True,
        low_bitrate_codecs="any",
        low_bitrate_480p_kbps=5000,
    )
    assert "copy" in cmd and "-x265-params" not in cmd
    assert (await asyncio.to_thread(run, cmd))[0]["codec_name"] == "h264"


async def test_filtered_subtitle_language_metadata(monkeypatch):
    monkeypatch.setattr(_bot, "clean_metadata", True, raising=False)
    await asyncio.to_thread(Path("s.srt").write_text, SRT)
    await asyncio.to_thread(
        run,
        FF
        + VIDEO
        + [
            "-i",
            "s.srt",
            "-map",
            "0",
            "-map",
            "1",
            "-map",
            "1",
            "-metadata:s:s:0",
            "language=fra",
            "-metadata:s:s:1",
            "language=eng",
            "src.mkv",
        ],
    )
    cmd = await policy(
        FF + ["-i", "src.mkv", "-map", "0", "-c:v", "copy", "out.mkv"],
        subtitle_hygiene=True,
        subtitle_lang_filter="eng",
    )
    tracks = await asyncio.to_thread(run, cmd)
    assert len(tracks) == 2 and tracks[1]["tags"]["language"] == "eng"


async def test_visual_restore_preserves_hdr_10bit(hdr):
    profile = await media_profile.probe_media_profile("hdr.mkv")
    cmd = FF + ["-i", "hdr.mkv", "-c:v", "ffv1", "out.mkv"]
    cmd, _ = filters.apply_visual_restore_to_cmd(
        cmd,
        "anime_deband",
        hdr_passthrough=filters.preserve_source_depth(cmd, profile, None),
    )
    assert (await asyncio.to_thread(run, cmd))[0]["pix_fmt"] == "yuv420p10le"
