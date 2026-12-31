"""Pixel-exact temporary H.264 stage for the measured 1080p preview.

The compressed intermediate is not trusted just because -qp 0 was requested.
The filtered source and decoded stage must have identical SHA-256 frame
hashes and exact normalized timestamps before any comparison uses it.
"""
from __future__ import annotations

from fractions import Fraction
import math
import re

from bot.utils.av1_shared_scout import _FILTER, measured_stage_metadata

MAX_STAGE_HASH_BYTES = 32 * 1024
MAX_STAGE_BYTES = 384 * 1024**2


def _stage_clock(fps, cadence_rate):
    if type(fps) is not int or fps not in (25, 30):
        raise ValueError("Unmeasured HD stage cadence")
    if cadence_rate is None:
        return Fraction(fps, 1)
    if (fps == 30 and isinstance(cadence_rate, tuple) and len(cadence_rate) == 2
            and all(type(value) is int for value in cadence_rate) and cadence_rate == (30000, 1001)):
        return Fraction(*cadence_rate)
    raise ValueError("Unmeasured HD stage cadence")


def _stage_geometry(dims, fps, cadence_rate):
    if (not isinstance(dims, tuple) or len(dims) != 2
            or any(type(value) is not int for value in dims)):
        raise ValueError("Unmeasured HD stage geometry")
    if dims == (1280, 720):
        return "1280x720", "1/1", 1280 * 720 * 3
    if dims == (406, 720) and fps in (25, 30) and cadence_rate in (None, (30000, 1001)):
        # Measured square-pixel 1080x1920 clocks and 720x1280 integer25/30.
        return "406x720", "405/406", 406 * 720 * 3
    raise ValueError("Unmeasured HD stage geometry")


def hd_lossless_stage_argv(source, output, source_hash, start, *, fps=30, cadence_rate=None,
                           dims=(1280, 720)):
    _stage_clock(fps, cadence_rate)
    _stage_geometry(dims, fps, cadence_rate)
    graph = f"[0:V:0]{_FILTER},format=yuv420p10le,split=2[v][pixels]"
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", "2", "-protocol_whitelist", "file", "-ss", f"{start:.3f}",
        "-i", str(source), "-filter_complex_threads", "2", "-filter_complex", graph,
        "-map", "[v]", "-t", "4", "-an", "-sn", "-dn",
        "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-g", str(4 * fps),
        "-pix_fmt", "yuv420p10le", "-threads", "2",
        "-fs", str(MAX_STAGE_BYTES), str(output),
        "-map", "[pixels]", "-t", "4", "-an",
        "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-c:v", "rawvideo", "-pix_fmt", "yuv420p10le", "-threads", "1",
        "-f", "framehash", "-hash", "sha256", "-fs", str(MAX_STAGE_HASH_BYTES), str(source_hash),
    ]


def hd_stage_decode_hash_argv(source, decoded_hash):
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(source),
        "-map", "0:V:0", "-an", "-sn", "-dn", "-fps_mode", "passthrough",
        "-enc_time_base", "demux", "-c:v", "rawvideo", "-pix_fmt", "yuv420p10le",
        "-threads", "1", "-f", "framehash", "-hash", "sha256",
        "-fs", str(MAX_STAGE_HASH_BYTES), str(decoded_hash),
    ]


def parse_hd_stage_hash(text, *, fps=30, cadence_rate=None, dims=(1280, 720)):
    """Validate bounded SHA-256 raw frame rows at the exact measured cadence."""
    clock = _stage_clock(fps, cadence_rate)
    dimensions, sar, frame_bytes = _stage_geometry(dims, fps, cadence_rate)
    frames = 4 * fps
    if not isinstance(text, str) or len(text) > MAX_STAGE_HASH_BYTES:
        raise ValueError("Oversized or invalid HD stage hash")
    lines = text.splitlines()
    if lines.count("#hash: SHA256") != 1:
        raise ValueError("Missing SHA-256 stage witness")
    for key, expected in (
        ("#media_type ", "#media_type 0: video"),
        ("#codec_id ", "#codec_id 0: rawvideo"),
        ("#dimensions ", f"#dimensions 0: {dimensions}"),
        ("#sar ", f"#sar 0: {sar}"),
    ):
        if [line for line in lines if line.startswith(key)] != [expected]:
            raise ValueError("Unqualified HD stage witness geometry")
    timebases = [
        re.fullmatch(r"#tb 0: ([1-9][0-9]{0,8})/([1-9][0-9]{0,8})", line)
        for line in lines if line.startswith("#tb ")
    ]
    if len(timebases) != 1 or timebases[0] is None:
        raise ValueError("Invalid HD stage timebase")
    rate = Fraction(int(timebases[0].group(1)), int(timebases[0].group(2)))
    points = []
    for line in lines:
        if line.startswith("#"):
            continue
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 6:
            raise ValueError("Malformed HD stage frame hash")
        stream, dts, pts, duration, size, digest = fields
        if (stream != "0" or not re.fullmatch(r"-?[0-9]{1,12}", dts)
                or not re.fullmatch(r"-?[0-9]{1,12}", pts)
                or not re.fullmatch(r"[0-9]{1,12}", duration)
                or size != str(frame_bytes) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("Unqualified HD stage frame hash")
        points.append((int(pts) * rate, digest))
    if len(points) != frames:
        raise ValueError("Incomplete HD stage frame hash")
    origin = points[0][0]
    normalized = tuple((pts - origin, digest) for pts, digest in points)
    if any(abs(pts - Fraction(i) / clock) > Fraction(1, 1000)
           for i, (pts, _) in enumerate(normalized)):
        raise ValueError("Unverified HD stage cadence")
    return normalized


def verify_hd_stage_hashes(source_text, decoded_text, *, fps=30, cadence_rate=None, dims=(1280, 720)):
    """Compare all raw pixel hashes and normalized frame timestamps."""
    source = parse_hd_stage_hash(source_text, fps=fps, cadence_rate=cadence_rate, dims=dims)
    if source != parse_hd_stage_hash(decoded_text, fps=fps, cadence_rate=cadence_rate, dims=dims):
        raise ValueError("HD filtered source and decoded stage differ")
    return tuple(pts for pts, _ in source)


def read_stage_hash(path):
    """Read at most one bounded witness, even if its file grew after stat."""
    with path.open("rb") as handle:
        data = handle.read(MAX_STAGE_HASH_BYTES + 1)
    if len(data) > MAX_STAGE_HASH_BYTES:
        raise ValueError("Oversized HD stage witness")
    return data.decode("ascii")



def measured_hd_stage_source(profile):
    """Only the independently measured H.264 input family uses this route."""
    if not isinstance(profile, dict):
        return False
    fps = profile.get("fps")
    if type(fps) not in (int, float) or not math.isfinite(fps):
        return False
    if fps in (25, 30):
        rate = f"{int(fps)}/1"
    elif abs(fps - 30000 / 1001) <= .001:
        rate = "30000/1001"
    else:
        return False
    dims = (profile.get("width"), profile.get("height"))
    if ((dims == (720, 1280) and rate not in ("25/1", "30/1"))
            or (dims == (540, 960) and rate != "30/1")):
        return False
    if dims not in ((1920, 1080), (1080, 1920), (720, 1280), (540, 960)):
        return False
    if (profile.get("vcodec") != "h264" or profile.get("pix_fmt") != "yuv420p"
            or type(profile.get("width")) is not int or type(profile.get("height")) is not int
            or profile.get("r_frame_rate") != rate or profile.get("avg_frame_rate") != rate
            or profile.get("rotation") not in (None, 0)
            or profile.get("is_hdr") or profile.get("interlaced")
            or not measured_stage_metadata(profile, "left", dims=dims,
                                           codec="h264", pix_fmt="yuv420p")):
        return False
    stream = profile["video_streams"][0]
    disposition = stream.get("disposition")
    return (stream.get("r_frame_rate") == stream.get("avg_frame_rate") == rate
            and isinstance(disposition, dict) and disposition.get("attached_pic") == 0)



