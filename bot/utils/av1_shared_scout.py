"""Bounded paired PSNR scout for source-adaptive AV1 preview research.

A non-rejection must still go through independent full fidelity evidence.
This helper does not choose a codec or change production preset defaults.
"""
from __future__ import annotations

import math
import re
import sys
from decimal import Decimal
from pathlib import Path

from bot.utils.file_io import file_io, read_size_limited_file, temporary_directory

_MIB = 1024**2
_STATS_LIMIT = 64 * 1024
_FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"
_KEYS = ("psnr_y", "psnr_u", "psnr_v")


def read_bounded_scout_stats(path, *, limit):
    """Bound bytes at the read itself, including if stats grew after a stat."""
    size = path.stat().st_size
    if size > limit:
        raise ValueError("Oversized AV1 scout stats")
    data = read_size_limited_file(path, limit, size)
    if len(data) > limit:
        raise ValueError("Oversized AV1 scout stats")
    return data.decode("utf-8")


_DISPLAY_COLOR_FIELDS = ("color_range", "color_space", "color_transfer", "color_primaries")


def _explicit_display_color(profile, key):
    if not isinstance(profile, dict):
        return None
    streams = profile.get("video_streams")
    primary = (streams[0] if isinstance(streams, list) and streams
               and isinstance(streams[0], dict) else {})
    explicit = set()
    for value in (profile.get(key), primary.get(key)):
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > 32:
            return None
        value = value.strip().lower()
        if value not in ("", "unknown", "unspecified", "n/a", "reserved"):
            explicit.add(value)
    return explicit


def _display_color_compatible(*profiles):
    """Known display-color contradictions invalidate raw-domain fidelity evidence."""
    for key in _DISPLAY_COLOR_FIELDS:
        explicit = set()
        for profile in profiles:
            values = _explicit_display_color(profile, key)
            if values is None:
                return False
            explicit.update(values)
            if len(explicit) > 1:
                return False
    # The ordinary scout still allows unknown metadata. It supplies rejection
    # evidence rather than claiming original-source quality.
    return True


def quality_first_display_color_qualified(original, stage, reference, candidate):
    """Do not certify quality-first samples with dropped known color tags."""
    profiles = (original, stage, reference, candidate)
    if not _display_color_compatible(*profiles):
        return False
    for key in _DISPLAY_COLOR_FIELDS:
        original_values, stage_values, reference_values, candidate_values = (
            _explicit_display_color(profile, key) for profile in profiles
        )
        # An explicit original declaration must survive staging. A known stage
        # declaration must survive both encodes. Unknown source metadata remains
        # unknown, but the two outputs cannot differ in declaration presence.
        if ((original_values and not stage_values)
                or ((original_values or stage_values)
                    and not (reference_values and candidate_values))
                or bool(reference_values) != bool(candidate_values)):
            return False
    return True


def _unqualified_display_matrix(stream):
    """A zero rotation angle does not establish an identity display matrix."""
    side_data = stream.get("side_data_list")
    if side_data is None:
        return False
    return not isinstance(side_data, list) or any(
        not isinstance(row, dict)
        or row.get("side_data_type") == "Display Matrix"
        or "displaymatrix" in row
        for row in side_data
    )


def _profile_stream_consistent(profile):
    """Reject known contradictions before measuring a selected visual stream.

    Metadata-only callers can lack raw evidence. A present selected stream
    must not contradict the flattened geometry, codec, precision or SDR
    progressive orientation. Call on actual profiles, not projected shapes.
    """
    if not isinstance(profile, dict):
        return False
    dims = (profile.get("width"), profile.get("height"))
    allowed_sar = (None, "", "N/A", "0:1", "1:1")
    if dims == (406, 720):
        allowed_sar += ("405:406",)
    if profile.get("sample_aspect_ratio") not in allowed_sar:
        return False
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        return True
    primary = streams[0]
    for field in ("width", "height"):
        value = primary.get(field)
        if value is not None and (type(value) is not int or value != profile.get(field)):
            return False
    if (primary.get("codec_type") not in (None, "video")
            or primary.get("codec_name") not in (None, profile.get("vcodec"))
            or primary.get("pix_fmt") not in (None, profile.get("pix_fmt"))
            or primary.get("interlaced") or primary.get("is_hdr")
            or primary.get("field_order") not in (None, "", "unknown", "progressive")
            or primary.get("sample_aspect_ratio") not in allowed_sar
            or str(primary.get("color_transfer") or "").strip().lower() in ("smpte2084", "arib-std-b67")):
        return False
    fmt = profile.get("pix_fmt")
    expected_depth = 8 if fmt == "yuv420p" else 10 if fmt == "yuv420p10le" else None
    depth = primary.get("bits_per_raw_sample")
    if isinstance(depth, str) and len(depth) <= 3 and depth.isascii() and depth.isdecimal():
        depth = int(depth)
    if type(depth) is int and depth > 0 and expected_depth is not None and depth != expected_depth:
        return False

    def nonzero_rotation(value):
        if value is None:
            return False
        if type(value) not in (int, float, str) or (isinstance(value, str) and len(value) > 32):
            return True
        try:
            return float(value) != 0
        except (TypeError, ValueError, OverflowError):
            return True

    tags = primary.get("tags")
    side_data = primary.get("side_data_list")
    disposition = primary.get("disposition")
    return not (
        _unqualified_display_matrix(primary)
        or (isinstance(tags, dict) and nonzero_rotation(tags.get("rotate")))
        or (isinstance(side_data, list) and any(
            isinstance(row, dict) and nonzero_rotation(row.get("rotation")) for row in side_data))
        or (isinstance(disposition, dict) and disposition.get("attached_pic") not in (None, 0))
    )


def _shape(profile):
    if not isinstance(profile, dict):
        return None
    w, h = profile.get("width"), profile.get("height")
    if (type(w) is not int or type(h) is not int or not 0 < h <= 720
            or not (h < w <= 1280 or (w, h) == (406, 720)) or w % 2 or h % 2):
        return None
    fmt = profile.get("pix_fmt")
    depth = profile.get("bit_depth")
    if not ((fmt == "yuv420p" and depth in (None, 8))
            or (fmt == "yuv420p10le" and depth in (None, 10))):
        return None
    if profile.get("rotation") not in (None, 0) or profile.get("is_hdr") or profile.get("interlaced"):
        return None
    if profile.get("field_order") not in (None, "", "unknown", "progressive"):
        return None
    if str(profile.get("color_transfer") or "").lower() in ("smpte2084", "arib-std-b67"):
        return None
    streams = profile.get("video_streams")
    if isinstance(streams, list) and streams and isinstance(streams[0], dict):
        primary = streams[0]
        allowed_sar = (None, "1:1", "N/A", "405:406") if (w, h) == (406, 720) else (None, "1:1", "N/A")
        if (primary.get("field_order") not in (None, "", "unknown", "progressive")
                or primary.get("sample_aspect_ratio") not in allowed_sar):
            return None
    return w, h


def direct_source_shape(profile, fps):
    """Measured native progressive square-pixel source/cadence pairs."""
    shape = _shape(profile)
    if shape is None or not _profile_stream_consistent(profile):
        return False
    if (shape, profile.get("vcodec"), profile.get("pix_fmt"), fps) == (
            (1280, 720), "hevc", "yuv420p", 30):
        # Exact native HEVC8 source/witness metadata from the measured
        # integer30 direct quick and full preview comparison.
        return measured_native720_hevc8_metadata(profile)
    if (shape, profile.get("vcodec"), profile.get("pix_fmt"), fps) not in (
        ((1280, 720), "hevc", "yuv420p10le", 24),
        ((854, 480), "hevc", "yuv420p10le", 24),
        ((854, 480), "hevc", "yuv420p", 24),
        ((1280, 720), "h264", "yuv420p", 30),
        ((854, 480), "h264", "yuv420p", 24),
    ):
        return False
    streams = profile.get("video_streams")
    return (isinstance(streams, list) and bool(streams) and isinstance(streams[0], dict)
            and streams[0].get("field_order") == "progressive"
            and streams[0].get("sample_aspect_ratio") == "1:1")


def measured_stage_metadata(profile, chroma, *, dims=(1280, 720), codec, pix_fmt="yuv420p10le",
                            color_tags=(None, None, None)):
    """Strict measured metadata, including the primary raw stream."""
    if not _profile_stream_consistent(profile):
        return False
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        return False
    stream = streams[0]
    return (profile.get("vcodec") == codec and profile.get("pix_fmt") == pix_fmt
            and (profile.get("width"), profile.get("height")) == dims
            and all(type(value) is int for value in (
                profile.get("width"), profile.get("height"), stream.get("width"), stream.get("height")))
            and (stream.get("width"), stream.get("height")) == dims
            and stream.get("codec_name") == codec and stream.get("pix_fmt") == pix_fmt
            and stream.get("field_order") == "progressive"
            and stream.get("sample_aspect_ratio") == ("405:406" if dims == (406, 720) else "1:1")
            and stream.get("color_range") == "tv"
            and stream.get("chroma_location") == chroma
            and tuple(stream.get(k) for k in ("color_space", "color_transfer", "color_primaries")) == color_tags)


def measured_native720_hevc8_metadata(profile):
    """Measured direct native HEVC8 scope; absent tags or complete SDR BT.709 only."""
    if measured_stage_metadata(profile, "left", dims=(1280, 720), codec="hevc", pix_fmt="yuv420p"):
        return True
    # Do not relax the default stage metadata policy or admit partial tags.
    # An actual decoded witness may omit flattened color fields; explicit
    # flattened contradictions must still reject.
    return (measured_stage_metadata(profile, "left", dims=(1280, 720), codec="hevc",
                                    pix_fmt="yuv420p", color_tags=("bt709",) * 3)
            and all(profile.get(k) in (None, "bt709")
                    for k in ("color_space", "color_transfer", "color_primaries")))


def _verified_stage_profiles(source, reference, candidate, fps, cadence_rate):
    """Only measured 25 / 30 / 29.97 landscape and portrait stage metadata."""
    shape = _shape(source)
    if (shape not in ((1280, 720), (406, 720))
            or fps not in (25, 30) or cadence_rate not in (None, (30000, 1001))
            or (cadence_rate is not None and fps != 30)):
        return False
    return all((
        measured_stage_metadata(source, "left", dims=shape, codec="h264"),
        measured_stage_metadata(reference, "left", dims=shape, codec="hevc"),
        measured_stage_metadata(candidate, None, dims=shape, codec="av1"),
    ))


def sample_cadence(fps, cadence_rate=None):
    """Return a verified (numerator, denominator) for four-second witnesses."""
    if type(fps) is not int or fps not in (24, 25, 30, 60):
        return None
    if cadence_rate is None:
        return fps, 1
    if (fps not in (24, 30, 60) or not isinstance(cadence_rate, tuple)
            or len(cadence_rate) != 2 or any(type(v) is not int for v in cadence_rate)
            or cadence_rate != (fps * 1000, 1001)):
        return None
    return cadence_rate


def portrait_aspect_verified(profile):
    """The measured 406x720 sample preserves exactly 9:16 display aspect."""
    if not isinstance(profile, dict):
        return False
    streams = profile.get("video_streams")
    return (isinstance(streams, list) and bool(streams) and isinstance(streams[0], dict)
            and streams[0].get("sample_aspect_ratio") == "405:406")


def shared_scout_qualified(source_profile, reference_profile, candidate_profile,
                            fps, source_pts, reference_pts, candidate_pts, *, cadence_rate=None,
                            verified_h264_stage=False):
    """Require pre-probed local sample geometry and independent aligned witnesses.

    The caller supplies trusted probe results for disposable four-second
    samples, never raw URL inputs or guessed cadence.
    """
    if not all(_profile_stream_consistent(p) for p in (source_profile, reference_profile, candidate_profile)):
        return False
    if not _display_color_compatible(source_profile, reference_profile, candidate_profile):
        return False
    shape = _shape(source_profile)
    if shape is None or _shape(reference_profile) != shape or _shape(candidate_profile) != shape:
        return False
    if (source_profile.get("vcodec") not in ("h264", "hevc", "ffv1")
            or reference_profile.get("vcodec") != "hevc"
            or candidate_profile.get("vcodec") != "av1"
            # Both measured encoder commands explicitly request 10-bit output.
            # Converting an unexpected 8-bit encode during PSNR would conceal
            # the changed precision and make this comparison unqualified.
            or reference_profile.get("pix_fmt") != "yuv420p10le"
            or candidate_profile.get("pix_fmt") != "yuv420p10le"):
        return False
    if verified_h264_stage and not _verified_stage_profiles(
            source_profile, reference_profile, candidate_profile, fps, cadence_rate):
        return False
    if shape == (406, 720) and ((source_profile.get("vcodec") != "ffv1" and not verified_h264_stage)
                                 or fps not in (25, 30) or (fps == 25 and not verified_h264_stage)
                                 or not all(portrait_aspect_verified(p) for p in (
                                     source_profile, reference_profile, candidate_profile))):
        return False
    rate = sample_cadence(fps, cadence_rate)
    if (rate is None or not all(isinstance(p, (tuple, list)) and len(p) == 4 * fps
                       for p in (source_pts, reference_pts, candidate_pts))):
        return False
    if any(not isinstance(point, Decimal) or not point.is_finite()
           for stream in (source_pts, reference_pts, candidate_pts) for point in stream):
        return False
    if tuple(source_pts) != tuple(reference_pts) or tuple(source_pts) != tuple(candidate_pts):
        return False
    numerator, denominator = rate
    for index, point in enumerate(source_pts):
        if abs(point - Decimal(index) * denominator / numerator) > Decimal(".001"):
            return False
    return source_pts[0] == 0


def shared_psnr_scout_argv(source, reference, candidate, *, prefiltered=False, source_window_offset=None):
    """A fixed, local three-input graph that shares only the filtered reference."""
    prefix = "" if prefiltered else _FILTER + ","
    graph = (
        f"[0:V:0]{prefix}setpts=PTS-STARTPTS,format=yuv420p10le,split=2[r1][r2];"
        "[1:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[d1];"
        "[2:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[d2];"
        "[d1][r1]psnr=stats_file=reference.psnr[p1];"
        "[d2][r2]psnr=stats_file=candidate.psnr[p2]"
    )
    argv = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror"]
    for index, path in enumerate((source, reference, candidate)):
        argv.extend(["-threads", "1", "-protocol_whitelist", "file"])
        if index == 0 and source_window_offset is not None:
            argv.extend(["-ss", str(source_window_offset), "-t", "4"])
        argv.extend(["-i", str(path)])
    argv.extend(["-filter_complex_threads", "2", "-filter_complex", graph,
                 "-map", "[p1]", "-map", "[p2]", "-an", "-threads", "1", "-f", "null", "-"])
    return argv


def parse_shared_psnr_stats(text, fps):
    """Read one bounded, ordered stats stream, rejecting incomplete evidence."""
    if type(fps) is not int or fps not in (24, 25, 30, 60) or not isinstance(text, str):
        raise ValueError("Invalid PSNR scout input")
    lines = text.splitlines()
    if len(text) > _STATS_LIMIT or len(lines) != 4 * fps:
        raise ValueError("Incomplete PSNR scout frames")
    result = []
    for idx, line in enumerate(lines, start=1):
        # Count even malformed duplicates rather than matching only the valid
        # spelling and silently discarding contradictory evidence.
        numbers = re.findall(r"(?:^|\s)n:([^\s]*)(?=\s|$)", line)
        matches = re.findall(r"(?:^|\s)(psnr_[yuv]):([^\s]*)(?=\s|$)", line)
        if (len(numbers) != 1 or re.fullmatch(r"[0-9]{1,9}", numbers[0]) is None
                or int(numbers[0]) != idx or len(matches) != 3):
            raise ValueError("Invalid PSNR scout frame")
        if any(re.fullmatch(r"[0-9.]+|inf", value) is None for _, value in matches):
            raise ValueError("Unqualified PSNR scout metric")
        row = {key: float(value) for key, value in matches}
        if set(row) != set(_KEYS):
            raise ValueError("Unqualified PSNR scout metric")
        for key, raw in matches:
            if math.isfinite(row[key]):
                continue
            # FFmpeg emits +inf for a perfectly reconstructed plane (MSE
            # zero). Require the corresponding zero-MSE witness as well;
            # reject overflow, NaN, missing or ambiguous measurements.
            mse = re.findall(rf"(?:^|\s)mse_{key[-1]}:([^\s]+)(?=\s|$)", line)
            if raw != "inf" or len(mse) != 1 or re.fullmatch(r"0(?:\.0+)?", mse[0]) is None:
                raise ValueError("Unqualified PSNR scout metric")
        result.append(row)
    return result


def shared_scout_decision(reference_stats, candidate_stats, fps):
    reference = parse_shared_psnr_stats(reference_stats, fps)
    candidate = parse_shared_psnr_stats(candidate_stats, fps)
    worst = {}
    reject = False
    for key in _KEYS:
        deltas = []
        for ref, trial in zip(reference, candidate, strict=True):
            a, b = ref[key], trial[key]
            a_perfect, b_perfect = math.isinf(a), math.isinf(b)
            if a_perfect != b_perfect:
                raise ValueError("Asymmetric perfect PSNR scout metric")
            # Keep each frame in integer hundredths and compare the window
            # sums before division. A mean loss of exactly 0.05 dB is allowed.
            delta = 0 if a_perfect else round(Decimal(str(b)) * 100) - round(Decimal(str(a)) * 100)
            deltas.append(delta)
        windows = [sum(deltas[i:i + fps]) for i in range(0, len(deltas), fps)]
        if any(abs(window) > int(sys.float_info.max) * 100 for window in windows):
            raise ValueError("Unqualified PSNR scout delta")
        minimum = min(windows)
        reject |= minimum < -5 * fps
        worst[key] = minimum / (fps * 100)
    return {"status": "rejected" if reject else "full_evidence_required",
            "worst_second_psnr_delta": worst}


async def run_shared_psnr_scout(source, reference, candidate, *, work_dir,
                                source_profile, reference_profile, candidate_profile,
                                fps, source_pts, reference_pts, candidate_pts,
                                runner=None, prefiltered=False, cadence_rate=None, source_window_offset=None,
                                verified_h264_stage=False):
    """Optional, memory-guarded paired scout on verified disposable local clips.

    No automatic fallback or encoding admission happens here. Decline if
    geometry, witnesses, local paths or the raw memory budget are unknown.
    """
    if source_window_offset is not None and (
            type(source_window_offset) is not int or source_window_offset < 0
            or prefiltered or cadence_rate is not None
            or not direct_source_shape(source_profile, fps)):
        raise RuntimeError("Unqualified direct AV1 scout window")
    if verified_h264_stage and (not prefiltered or source_window_offset is not None
                                or not _verified_stage_profiles(source_profile, reference_profile,
                                                                candidate_profile, fps, cadence_rate)):
        raise RuntimeError("Unqualified verified H.264 stage")
    if prefiltered and not verified_h264_stage and (
            not isinstance(source_profile, dict) or source_profile.get("vcodec") != "ffv1"
            or source_profile.get("pix_fmt") != "yuv420p10le"):
        raise RuntimeError("Prefiltered AV1 scout requires a lossless 10-bit source sample")
    if _shape(source_profile) == (406, 720) and not prefiltered:
        raise RuntimeError("Portrait AV1 scout requires a prefiltered source sample")
    if not shared_scout_qualified(source_profile, reference_profile, candidate_profile,
                                  fps, source_pts, reference_pts, candidate_pts, cadence_rate=cadence_rate,
                                  verified_h264_stage=verified_h264_stage):
        raise RuntimeError("Shared AV1 scout requires verified aligned 720p-or-less samples")

    def local_paths():
        values = tuple(Path(p).resolve(strict=True) for p in (source, reference, candidate))
        if not all(p.is_file() for p in values) or len(set(values)) != 3:
            raise ValueError("Expected distinct local sample files")
        return values

    try:
        paths = await file_io(local_paths)
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError("Shared AV1 scout requires distinct local samples") from exc

    from bot.utils.av1_admission import is_small_av1_cgroup, small_cgroup_av1_headroom
    from bot.utils.probe_memory import ProbeHeadroomError, run_watched_probe
    from bot.utils.telemetry import read_container_memory, require_encode_probe_headroom

    if runner is None:
        from bot.utils.sample_utils import run_subprocess_exec
        runner = run_subprocess_exec

    async with temporary_directory(dir=work_dir, prefix="shared-av1-scout-") as scratch:
        memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
        if is_small_av1_cgroup(memory):
            available = small_cgroup_av1_headroom(memory)
            if available is None or available < 320 * _MIB:
                raise ProbeHeadroomError("Insufficient headroom for shared AV1 scout")
        else:
            available = memory.get("available_bytes")
            if available is None:
                available = memory.get("free_bytes")
            if type(available) not in (int, float) or not math.isfinite(available):
                raise ProbeHeadroomError("Unknown headroom for shared AV1 scout")
            try:
                require_encode_probe_headroom(memory, 320)
            except RuntimeError as exc:
                raise ProbeHeadroomError("Insufficient headroom for shared AV1 scout") from exc

        argv = shared_psnr_scout_argv(*paths, prefiltered=prefiltered, source_window_offset=source_window_offset)

        async def operation():
            return await runner(argv, cwd=scratch, timeout=20.0,
                                max_stdout=4096, max_stderr=4096)

        rc, _, stderr = await run_watched_probe(
            operation, memory=memory, read_memory=read_container_memory, stage="av1_shared_scout",
            strict_av1_cgroup=is_small_av1_cgroup(memory),
        )
        if rc or not isinstance(stderr, str) or stderr.strip():
            raise RuntimeError("Shared AV1 scout decode failed")

        def read_stats():
            values = []
            for name in ("reference.psnr", "candidate.psnr"):
                path = Path(scratch) / name
                values.append(read_bounded_scout_stats(path, limit=_STATS_LIMIT))
            return values

        try:
            ref_stats, cand_stats = await file_io(read_stats)
            return shared_scout_decision(ref_stats, cand_stats, fps)
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError("Shared AV1 scout evidence is incomplete") from exc

