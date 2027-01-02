"""Exact rational clocks for the explicitly selected MP4 retention report.

No normal encoding behavior changes. The MP4 clock recipe is qualified only
for measured H.264 8-bit 1080p25/30 and native HEVC10 1080p24 sources. The
bounded packet-byte parser is also used by quality-first MKV previews.
"""
from __future__ import annotations

from fractions import Fraction
import json
import re

from bot.utils.av1_full_scout import _unique_stats_object

DEFAULT_RETENTION_CONTAINER = "mkv"
_MP4_TIMEBASE = Fraction(1, 90000)
_MAX_PROBE_BYTES = 131072
_MP4_FORMAT = "mov,mp4,m4a,3gp,3g2,mj2"
_INTEGER = re.compile(r"-?(?:0|[1-9][0-9]{0,15})", re.ASCII)
_RATE = re.compile(r"([1-9][0-9]{0,8})/([1-9][0-9]{0,8})", re.ASCII)


def retention_container(container, fps, source_profile):
    if not isinstance(container, str) or container not in ("mkv", "mp4"):
        raise ValueError("Unknown retention sample container")
    if container == "mp4" and (type(fps) is not int or (source_profile, fps) not in (("h264-8bit", 25), ("h264-8bit", 30), ("hevc10", 24))):
        raise ValueError("MP4 retention requires native H.264 8-bit 25/30fps or HEVC10 24fps")
    return container


def retention_mux_args(container):
    if container == "mkv":
        return ["-f", "matroska"]
    if container == "mp4":
        return ["-movflags", "write_colr", "-video_track_timescale", "90000", "-f", "mp4"]
    raise ValueError("Unknown retention sample container")


def _probe_json(text):
    if not isinstance(text, str) or len(text) > _MAX_PROBE_BYTES:
        raise ValueError("Unqualified retention clock probe")
    value = json.loads(text, object_pairs_hook=_unique_stats_object)
    if not isinstance(value, dict):
        raise ValueError("Unqualified retention clock probe")
    return value


def _integer(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not _INTEGER.fullmatch(value):
        raise ValueError("Unqualified MP4 timestamp or packet size")
    return int(value)


def _clock_decoder_threads(fps, source_profile, window_offset, retention_ffv1_10bit_stage):
    retention_container("mp4", fps, source_profile)
    if type(retention_ffv1_10bit_stage) is not bool or (retention_ffv1_10bit_stage and (
            fps != 24 or source_profile != "hevc10" or window_offset is not None)):
        raise ValueError("Unqualified MP4 FFV1 10-bit witness")
    return 2 if retention_ffv1_10bit_stage else 1


def parse_mp4_clock_witness(text, *, fps=30, window_offset=None, source_profile="h264-8bit",
                            retention_ffv1_10bit_stage=False):
    """Read integer frame PTS in the declared native time base, never decimal seconds."""
    _clock_decoder_threads(fps, source_profile, window_offset, retention_ffv1_10bit_stage)
    if window_offset is not None and (type(window_offset) is not int or not 0 <= window_offset <= 604800):
        raise ValueError("Unqualified MP4 sample offset")
    payload = _probe_json(text)
    fmt = payload.get("format")
    streams = payload.get("streams")
    frames = payload.get("frames")
    if (not isinstance(fmt, dict) or fmt.get("format_name") != _MP4_FORMAT
            or not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict)
            or not isinstance(frames, list) or not 0 < len(frames) <= 960):
        raise ValueError("Unqualified MP4 clock witness")
    stream = streams[0]
    if retention_ffv1_10bit_stage and (stream.get("codec_name") != "ffv1"
            or stream.get("pix_fmt") != "yuv420p10le"
            or (stream.get("width"), stream.get("height")) != (1920, 1080)):
        raise ValueError("Unqualified MP4 native 10-bit FFV1 stage")
    side_data = stream.get("side_data_list", [])
    # The narrow route has no independently measured display transforms.
    # A matrix can reflect/scale even when ffprobe reports zero rotation.
    if (not isinstance(side_data, list) or any(not isinstance(row, dict)
            or row.get("side_data_type") == "Display Matrix" or "displaymatrix" in row
            for row in side_data)):
        raise ValueError("Unqualified MP4 display transform")
    tb = stream.get("time_base")
    match = _RATE.fullmatch(tb) if isinstance(tb, str) else None
    if not match:
        raise ValueError("Unqualified MP4 time base")
    rate = Fraction(int(match[1]), int(match[2]))
    if window_offset is None and rate != _MP4_TIMEBASE:
        raise ValueError("Unqualified MP4 output time base")
    try:
        points = tuple(_integer(frame["best_effort_timestamp"]) * rate for frame in frames)
    except (TypeError, KeyError) as exc:
        raise ValueError("Unqualified MP4 frame timestamp") from exc
    if any(a >= b for a, b in zip(points, points[1:])):
        raise ValueError("Unqualified MP4 frame order")
    origin = 0 if window_offset is None else window_offset
    selected = tuple((point, frame) for point, frame in zip(points, frames)
                     if window_offset is None or origin <= point < origin + 4)
    points = tuple(point for point, _ in selected)
    expected = tuple(Fraction(origin) + Fraction(i, fps) for i in range(4 * fps))
    if points != expected:
        raise ValueError("Unqualified exact MP4 sample cadence")
    # Exact start timestamps alone do not witness the last frame's end.
    # An extended final picture can keep every PTS identical while making
    # the scored four-second sample longer than its paired reference.
    try:
        durations = tuple(_integer(frame["duration"]) * rate for _, frame in selected)
    except (TypeError, KeyError) as exc:
        raise ValueError("Unqualified MP4 frame duration") from exc
    if any(duration != Fraction(1, fps) for duration in durations):
        raise ValueError("Unqualified MP4 frame duration")
    profile = {
        "width": stream.get("width"), "height": stream.get("height"),
        "vcodec": stream.get("codec_name"), "pix_fmt": stream.get("pix_fmt"),
        "field_order": stream.get("field_order"), "color_transfer": stream.get("color_transfer"),
        "video_streams": [stream],
    }
    return profile, tuple(point - origin for point in points)


async def mp4_clock_witness(path, runner, fps, *, window_offset=None, source_profile="h264-8bit",
                            retention_ffv1_10bit_stage=False):
    from bot.utils.av1_adaptive_preview import _run_bounded

    threads = _clock_decoder_threads(fps, source_profile, window_offset, retention_ffv1_10bit_stage)
    argv = ["ffprobe", "-v", "error", "-threads", str(threads), "-protocol_whitelist", "file",
            "-select_streams", "V:0"]
    if window_offset is not None:
        if type(window_offset) is not int or not 0 <= window_offset <= 604800:
            raise ValueError("Unqualified MP4 sample offset")
        argv.extend(["-read_intervals", f"{window_offset}%{window_offset + 5}"])
    argv.extend(["-show_frames", "-show_streams", "-show_format", "-show_entries",
                 "frame=best_effort_timestamp,duration:stream=codec_name,width,height,pix_fmt,field_order,"
                 "color_transfer,sample_aspect_ratio,color_range,chroma_location,color_space,color_primaries,"
                 "time_base:stream_side_data=side_data_type,rotation,displaymatrix:format=format_name",
                 "-of", "json", "-i", str(path)])
    text, _ = await _run_bounded(argv, runner, floor=320, timeout=12.0, max_stdout=_MAX_PROBE_BYTES)
    return parse_mp4_clock_witness(text, fps=fps, window_offset=window_offset, source_profile=source_profile,
                                   retention_ffv1_10bit_stage=retention_ffv1_10bit_stage)


def parse_sample_video_packet_bytes(text, *, expected_frames, file_bytes):
    """Sum bounded, complete video-only packet evidence for a four-second sample.

    The caller independently verifies the decoded sample cadence and identity.
    Unqualified packet/frame cardinalities are inconclusive, never a size win.
    """
    if (type(expected_frames) is not int or not 0 < expected_frames <= 240
            or type(file_bytes) is not int or file_bytes <= 0):
        raise ValueError("Unqualified sample packet bounds")
    packets = _probe_json(text).get("packets")
    if not isinstance(packets, list) or len(packets) != expected_frames:
        raise ValueError("Incomplete sample packet witness")
    try:
        sizes = [_integer(packet["size"]) for packet in packets]
    except (KeyError, TypeError) as exc:
        raise ValueError("Unqualified sample packet witness") from exc
    total = sum(sizes)
    if any(size <= 0 for size in sizes) or not 0 < total <= file_bytes:
        raise ValueError("Unqualified sample packet bytes")
    return total


def parse_mp4_packet_bytes(text, *, fps=30, file_bytes, source_profile="h264-8bit"):
    retention_container("mp4", fps, source_profile)
    return parse_sample_video_packet_bytes(text, expected_frames=4 * fps, file_bytes=file_bytes)


async def mp4_packet_bytes(path, runner, *, fps, file_bytes, source_profile="h264-8bit"):
    from bot.utils.av1_adaptive_preview import _run_bounded

    argv = ["ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
            "-select_streams", "V:0", "-show_packets", "-show_entries", "packet=size",
            "-of", "json", "-i", str(path)]
    text, _ = await _run_bounded(argv, runner, floor=320, timeout=12.0, max_stdout=_MAX_PROBE_BYTES)
    return parse_mp4_packet_bytes(text, fps=fps, file_bytes=file_bytes, source_profile=source_profile)

