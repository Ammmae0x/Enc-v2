"""Exact native MP4 clock and video payload witnesses."""
from fractions import Fraction
import json

import pytest

from bot.utils.av1_retention_clock import (
    _clock_decoder_threads, parse_mp4_clock_witness, parse_mp4_packet_bytes, retention_container,
)


def _probe(*, origin=0, timebase="1/90000", frames=120):
    return dict(
        format={"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        streams=[dict(codec_name="h264", width=1920, height=1080, pix_fmt="yuv420p",
                      sample_aspect_ratio="1:1", color_range="tv", color_space="bt709",
                      color_transfer="bt709", color_primaries="bt709", time_base=timebase)],
        frames=[dict(best_effort_timestamp=origin + i * 3000, duration=3000) for i in range(frames)],
    )


def test_exact_output_integer_clock():
    profile, points = parse_mp4_clock_witness(json.dumps(_probe()))
    assert profile["video_streams"][0]["time_base"] == "1/90000"
    assert points == tuple(Fraction(i, 30) for i in range(120))


def test_exact_source_window_filters_only_matching_pts():
    src = _probe(origin=15 * 90000, frames=180)
    _, points = parse_mp4_clock_witness(json.dumps(src), window_offset=16)
    assert points == tuple(Fraction(i, 30) for i in range(120))


def test_native_mp4_source_may_have_another_exact_integer_time_base():
    src = _probe(timebase="1/30000")
    for i, row in enumerate(src["frames"]):
        row["best_effort_timestamp"] = i * 1000
        row["duration"] = 1000
    _, points = parse_mp4_clock_witness(json.dumps(src), window_offset=0)
    assert points == tuple(Fraction(i, 30) for i in range(120))


@pytest.mark.parametrize("mode", [
    "missing", "extra", "shift", "single_tick", "duplicate", "bool", "float",
    "bad_rate", "output_rounded", "wrong_format", "duplicate_key", "large", "display_matrix", "rotation",
])
def test_unqualified_mp4_clock_never_passes(mode):
    raw = _probe()
    if mode == "missing":
        raw["frames"].pop()
    elif mode == "extra":
        raw["frames"].append(dict(best_effort_timestamp=360000))
    elif mode == "shift":
        for row in raw["frames"]:
            row["best_effort_timestamp"] += 1
    elif mode == "single_tick":
        raw["frames"][1]["best_effort_timestamp"] += 1
    elif mode == "duplicate":
        raw["frames"][1]["best_effort_timestamp"] = 0
    elif mode == "bool":
        raw["frames"][1]["best_effort_timestamp"] = True
    elif mode == "float":
        raw["frames"][1]["best_effort_timestamp"] = 3000.0
    elif mode == "bad_rate":
        raw["streams"][0]["time_base"] = "1/0"
    elif mode == "output_rounded":
        raw["streams"][0]["time_base"] = "1/1000"
    elif mode == "wrong_format":
        raw["format"]["format_name"] = "matroska,webm"
    elif mode in ("display_matrix", "rotation"):
        raw["streams"][0]["side_data_list"] = [dict(side_data_type="Display Matrix",
                                                    rotation=0 if mode == "display_matrix" else 90)]
    text = json.dumps(raw)
    if mode == "duplicate_key":
        text = text.replace('"best_effort_timestamp": 0', '"best_effort_timestamp": 0, "best_effort_timestamp": 0', 1)
    elif mode == "large":
        text += " " * 131072
    with pytest.raises(ValueError):
        parse_mp4_clock_witness(text)


def test_mp4_packet_size_counts_video_payload_only():
    packets = json.dumps({"packets": [{"size": "3"} for _ in range(120)]})
    assert parse_mp4_packet_bytes(packets, file_bytes=400) == 360


@pytest.mark.parametrize("mode", ["short", "extra", "zero", "bool", "negative", "overflow", "missing"])
def test_packet_proof_fails_closed(mode):
    packets = [{"size": 3} for _ in range(120)]
    if mode == "short":
        packets.pop()
    elif mode == "extra":
        packets.append({"size": 3})
    elif mode == "missing":
        packets[0] = {}
    else:
        packets[0]["size"] = {"zero": 0, "bool": True, "negative": -1, "overflow": 400}[mode]
    with pytest.raises(ValueError):
        parse_mp4_packet_bytes(json.dumps({"packets": packets}), file_bytes=400)


@pytest.mark.parametrize("value,fps,source", [("auto", 30, "h264-8bit"), ("mp4", 25, "hevc10"),
                                                ("mp4", 24, "h264-8bit"), ("mp4", 30, "hevc10"), (True, 30, "h264-8bit")])
def test_mp4_container_is_explicit_and_source_scoped(value, fps, source):
    with pytest.raises(ValueError):
        retention_container(value, fps, source)


def test_exact_native_hevc10_24fps_clock_and_private_stage_decoder():
    raw = _probe(frames=96)
    raw["streams"][0].update(codec_name="ffv1", pix_fmt="yuv420p10le")
    for i, row in enumerate(raw["frames"]):
        row["best_effort_timestamp"] = i * 3750
        row["duration"] = 3750
    profile, points = parse_mp4_clock_witness(json.dumps(raw), fps=24, source_profile="hevc10",
                                               retention_ffv1_10bit_stage=True)
    assert profile["pix_fmt"] == "yuv420p10le"
    assert points == tuple(Fraction(i, 24) for i in range(96))
    assert _clock_decoder_threads(24, "hevc10", None, True) == 2
    assert _clock_decoder_threads(24, "hevc10", None, False) == 1
    raw["streams"][0]["codec_name"] = "hevc"
    with pytest.raises(ValueError):
        parse_mp4_clock_witness(json.dumps(raw), fps=24, source_profile="hevc10",
                                retention_ffv1_10bit_stage=True)
    assert parse_mp4_clock_witness(json.dumps(raw), fps=24, source_profile="hevc10", window_offset=0)[1] == points


@pytest.mark.parametrize("fps,source,offset,flag", [
    (30, "h264-8bit", None, True), (25, "h264-8bit", None, True),
    (24, "hevc10", 0, True), (24, "hevc10", None, 1),
])
def test_mp4_extra_decoder_only_for_private_native10_stage(fps, source, offset, flag):
    with pytest.raises(ValueError):
        _clock_decoder_threads(fps, source, offset, flag)


def test_mp4_24fps_packet_witness_requires_96_packets():
    text = json.dumps({"packets": [{"size": 3} for _ in range(96)]})
    assert parse_mp4_packet_bytes(text, fps=24, source_profile="hevc10", file_bytes=350) == 288
    with pytest.raises(ValueError):
        parse_mp4_packet_bytes(json.dumps({"packets": [{"size": 3} for _ in range(120)]}),
                               fps=24, source_profile="hevc10", file_bytes=500)


def test_exact_native_h264_25fps_clock_and_packet_count():
    raw = _probe(frames=100)
    for i, row in enumerate(raw["frames"]):
        row["best_effort_timestamp"] = i * 3600
        row["duration"] = 3600
    profile, points = parse_mp4_clock_witness(json.dumps(raw), fps=25)
    assert profile["pix_fmt"] == "yuv420p"
    assert points == tuple(Fraction(i, 25) for i in range(100))
    assert _clock_decoder_threads(25, "h264-8bit", None, False) == 1
    assert parse_mp4_packet_bytes(json.dumps({"packets": [{"size": 3} for _ in range(100)]}),
                                  fps=25, file_bytes=350) == 300
    with pytest.raises(ValueError):
        parse_mp4_packet_bytes(json.dumps({"packets": [{"size": 3} for _ in range(120)]}),
                               fps=25, file_bytes=500)
    raw["frames"][50]["best_effort_timestamp"] += 1
    with pytest.raises(ValueError):
        parse_mp4_clock_witness(json.dumps(raw), fps=25)


def test_native_h264_25fps_source_window_can_use_native_1_1000_clock():
    raw = _probe(timebase="1/1000", frames=150)
    for i, row in enumerate(raw["frames"]):
        row["best_effort_timestamp"] = 15000 + i * 40
        row["duration"] = 40
    _, points = parse_mp4_clock_witness(json.dumps(raw), fps=25, window_offset=16)
    assert points == tuple(Fraction(i, 25) for i in range(100))
    with pytest.raises(ValueError):
        parse_mp4_clock_witness(json.dumps(raw), fps=25)


@pytest.mark.parametrize("duration", [None, 0, -1, 3001, 90000, True, "N/A"])
def test_exact_clock_rejects_unverified_frame_duration(duration):
    raw = _probe()
    for frame in raw["frames"]:
        frame["duration"] = 3000
    if duration is None:
        del raw["frames"][-1]["duration"]
    else:
        raw["frames"][-1]["duration"] = duration
    with pytest.raises(ValueError):
        parse_mp4_clock_witness(json.dumps(raw))


def test_real_mp4_frame_tail_duration_not_hidden_by_exact_pts(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required for real MP4 clock witness")
    normal = tmp_path / "normal.mp4"
    extended = tmp_path / "extended.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=1920x1080:r=25:d=4",
        "-c:v", "libx264", "-bf", "0", "-threads", "2", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-video_track_timescale", "90000", str(normal),
    ], check=True, timeout=20, capture_output=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(normal), "-map", "0:v", "-c", "copy",
        "-bsf:v", "setts=duration='if(eq(N,99),90000,DURATION)'",
        "-video_track_timescale", "90000", str(extended),
    ], check=True, timeout=20, capture_output=True)

    def probe(path):
        return subprocess.check_output([
            "ffprobe", "-v", "error", "-threads", "1", "-select_streams", "V:0",
            "-show_frames", "-show_streams", "-show_format", "-show_entries",
            "frame=best_effort_timestamp,duration:stream=codec_name,width,height,pix_fmt,time_base:"
            "format=format_name,duration", "-of", "json", str(path),
        ], text=True, timeout=20)

    normal_text, extended_text = probe(normal), probe(extended)
    clean, bad = json.loads(normal_text), json.loads(extended_text)
    assert clean["format"]["duration"] == "4.000000"
    assert bad["format"]["duration"] == "4.960000"
    assert [row["best_effort_timestamp"] for row in clean["frames"]] == [
        row["best_effort_timestamp"] for row in bad["frames"]
    ]

    def packets(path):
        text = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "V:0", "-show_packets",
            "-show_data_hash", "sha256", "-show_entries", "packet=pts,data_hash",
            "-of", "json", str(path),
        ], text=True, timeout=20)
        return json.loads(text)["packets"]

    assert packets(normal) == packets(extended)
    assert len(parse_mp4_clock_witness(normal_text, fps=25)[1]) == 100
    with pytest.raises(ValueError):
        parse_mp4_clock_witness(extended_text, fps=25)
