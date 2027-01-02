"""Bound disposable local SVT-AV1 sample encodes before allocation."""
from __future__ import annotations

from bot.utils.file_io import file_io

_MIB = 1024**2


def _sample_geometry(argv, profile):
    """Return known source/output dimensions or None for an ambiguous command."""
    from bot.utils.video_filters import _split_top_level_commas
    from bot.workers.encoders.encode_cmd import _scaled_dimensions

    if argv.count("-i") != 1:
        return None
    w, h = profile.get("width"), profile.get("height")
    if type(w) is not int or type(h) is not int or min(w, h) <= 0:
        return None
    after = argv[argv.index("-i") + 2:]
    if any(t.startswith(("-filter_complex", "-lavfi", "-filter_script",
                         "-vf=", "-vf:", "-s:", "-s=", "-filter="))
           or t in ("-s", "-filter")
           or (t.startswith("-filter:v") and t not in ("-filter:v", "-filter:v:0"))
           for t in after):
        return None
    filters = [after[i + 1] for i in range(len(after) - 1)
               if after[i] in ("-vf", "-filter:v", "-filter:v:0")]
    if len(filters) > 1:
        return None
    if not filters:
        return w, h, w, h
    # Ignore only known dimension-preserving filters for geometry accounting;
    # the actual FFmpeg command is not rewritten here.
    preserving = {"hqdn3d", "setsar", "setdar", "fps", "format", "setpts",
                  "hflip", "vflip", "yadif", "bwdif", "gradfun", "deband"}
    parts = [part.strip() for part in _split_top_level_commas(filters[0])]
    geometric = [p for p in parts if p.partition("=")[0] not in preserving
                 and p != "setparams=chroma_location=unspecified"]
    if not geometric:
        return w, h, w, h
    if len(geometric) != 1:
        return None
    out_w, out_h = _scaled_dimensions(geometric[0], w, h)
    if not out_w or not out_h:
        return None
    return w, h, out_w, out_h


def av1_probe_memory_floor(argv, profile):
    """Conservative temporary-probe floor for a known geometry, not a main encode."""
    if not isinstance(profile, dict):
        raise RuntimeError("AV1 sample requires verified local video geometry")
    from bot.utils.av1_admission import (
        selected_source_metadata_conflicts, single_av1_video_output, unverified_av1_display_transform,
    )

    if selected_source_metadata_conflicts(profile):
        raise RuntimeError("AV1 sample skipped: conflicting source metadata")
    if unverified_av1_display_transform(argv, profile):
        raise RuntimeError("AV1 sample skipped: unverified display transform")
    if argv.count("-i") == 1 and not single_av1_video_output(argv[argv.index("-i") + 2:], profile):
        raise RuntimeError("AV1 sample skipped: single-video output mapping could not be verified")
    shape = _sample_geometry(argv, profile)
    if shape is None:
        raise RuntimeError("AV1 sample skipped: output geometry could not be verified")
    w, h, out_w, out_h = shape
    if w * h > 3840 * 2160 or out_w * out_h > 1920 * 1080:
        # The measured native-UHD SVT build exceeded 1.2 GiB even for
        # a one-second input. An optional sample is not worth that risk.
        raise RuntimeError("AV1 sample skipped: native/high-resolution geometry exceeds verified probe budget")
    depth = profile.get("bit_depth")
    fmt = str(profile.get("pix_fmt") or "").lower()
    # The lower UHD margin was measured for conventional 8-bit 4:2:0.
    # Missing/ambiguous precision, higher precision and denser chroma
    # layouts must not inherit an 8-bit floor merely because the format
    # parser did not recognize a bit-depth suffix (e.g. yuv420p9le).
    known_8bit_420 = (
        fmt in ("yuv420p", "yuvj420p", "nv12", "nv21")
        and (depth is None or (type(depth) is int and depth in (0, 8)))
    )
    if out_w * out_h > 1280 * 720 or (w * h > 1920 * 1080 and not known_8bit_420):
        # Preserve the existing conservative UHD10 allocation margin for
        # unmeasured UHD decoder layouts rather than lowering it to 640 MiB.
        return 768 * _MIB
    return (512 if w * h <= 1920 * 1080 else 640) * _MIB


async def prepare_av1_optional_probe(argv):
    """Return bounded argv and current raw-memory floor on a verified small cgroup.

    Only disposable probes are affected; the user's real output command and
    quality settings are unchanged. Unknown/large cgroups retain prior behavior.
    """
    from bot.utils.telemetry import read_container_memory

    if not isinstance(argv, (list, tuple)) or "libsvtav1" not in argv:
        return argv, None
    memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if (memory.get("source") != "cgroup_v2" or not memory.get("explicit_limit")
            or type(limit) is not int or not 0 < limit <= _MIB * 1024):
        return argv, None
    argv = [str(t) for t in argv]
    if argv.count("-i") != 1:
        raise RuntimeError("AV1 sample skipped: expected one local input")
    index = argv.index("-i") + 1
    src = str(argv[index]) if index < len(argv) else ""
    if not src or "://" in src:
        raise RuntimeError("AV1 sample skipped: local input required")
    from os.path import isfile

    if not await file_io(isfile, src):
        raise RuntimeError("AV1 sample skipped: local input required")
    from bot.utils.media_profile import probe_media_profile

    profile = await probe_media_profile(src, timeout=10)
    floor = av1_probe_memory_floor(argv, profile)
    # Metadata probing can itself take time; read raw memory again as close
    # as possible to the temporary encoder allocation.
    await require_fresh_av1_probe_headroom(floor)
    from bot.workers.encoders.encode_cmd import build_low_memory_command

    bounded, _, _ = build_low_memory_command(list(argv))
    return bounded, floor


async def require_fresh_av1_probe_headroom(floor):
    """Return the same explicit cgroup snapshot that proved the probe fits."""
    from bot.utils.av1_admission import small_cgroup_av1_headroom
    from bot.utils.probe_memory import ProbeHeadroomError
    from bot.utils.telemetry import read_container_memory

    memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
    headroom = small_cgroup_av1_headroom(memory)
    if headroom is None or headroom < floor:
        raise ProbeHeadroomError(
            f"AV1 sample skipped: "
            f"{headroom // _MIB if headroom is not None else 'unknown'} MiB raw headroom; "
            f"{floor // _MIB} MiB required"
        )
    return memory


def _unique_validation_fields(pairs):
    """Do not accept a later duplicate field as decoding evidence."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Ambiguous AV1 decoding evidence")
        obj[key] = value
    return obj


def _positive_sample_duration(value):
    """Parse bounded finite positive ffprobe duration evidence."""
    import math

    if type(value) not in (int, float, str) or (isinstance(value, str) and len(value) > 32):
        return None
    try:
        duration = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def _validate_sample_duration(payload, stream, expected, *, require_video_duration):
    """Do not extrapolate known incomplete samples using the intended length.

    Matroska frequently lacks stream.duration. Its container duration is
    video-specific only with one stream. Return False when mixed-container
    metadata cannot prove video coverage (a packet witness is then needed).
    """
    tolerance = max(0.1, min(0.25, expected * 0.05))
    fmt = payload.get("format")
    fmt = fmt if isinstance(fmt, dict) else {}
    video_duration = _positive_sample_duration(stream.get("duration"))
    container_duration = _positive_sample_duration(fmt.get("duration"))
    if video_duration is None and type(fmt.get("nb_streams")) is int and fmt["nb_streams"] == 1:
        video_duration = container_duration
    if video_duration is not None:
        if abs(video_duration - expected) > tolerance:
            raise RuntimeError("AV1 sample duration differs from the requested interval")
        return True
    elif container_duration is not None and container_duration + tolerance < expected:
        raise RuntimeError("AV1 sample duration is shorter than the requested interval")
    elif require_video_duration:
        raise RuntimeError("AV1 sample has no verified video duration")
    return False


def _validate_packet_coverage(stdout, expected):
    """Check video packet span when mixed-container duration is inconclusive.

    This is a demux-only extent witness, not a full decoding or gap scan.
    Presentation timestamps may arrive out of order.
    """
    import json
    import math

    try:
        packets = json.loads(stdout, object_pairs_hook=_unique_validation_fields)["packets"]
        if not isinstance(packets, list) or not packets:
            raise ValueError("Missing video packets")
        first = math.inf
        last = -math.inf
        for packet in packets:
            raw_pts = packet["pts_time"]
            if type(raw_pts) not in (str, int, float) or (isinstance(raw_pts, str) and len(raw_pts) > 32):
                raise ValueError("Invalid video timestamp")
            pts = float(raw_pts)
            if not math.isfinite(pts):
                raise ValueError("Invalid video timestamp")
            raw_duration = packet.get("duration_time")
            if raw_duration is None or raw_duration == "N/A":
                duration = 0.0
            elif type(raw_duration) in (str, int, float) and (
                not isinstance(raw_duration, str) or len(raw_duration) <= 32
            ):
                duration = float(raw_duration)
            else:
                raise ValueError("Invalid video packet duration")
            if duration < 0 or not math.isfinite(pts + duration):
                raise ValueError("Invalid video packet duration")
            first = min(first, pts)
            last = max(last, pts + duration)
        tolerance = max(0.1, min(0.25, expected * 0.05))
        if abs((last - first) - expected) > tolerance:
            raise ValueError("Video packet span differs from sample interval")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise RuntimeError("AV1 sample has no verified video packet duration") from exc


async def validate_av1_probe_output(path, runner, *, expected_duration=None, require_video_duration=False):
    """Require a bounded decoding witness before using disposable AV1 bytes.

    A successful encoder/metadata probe can still describe a malformed
    AV1 temporal unit. Only the first 32 video packets are decoded; when
    requested, duration metadata also rejects an incomplete sample interval.
    Mixed samples lacking video duration get a bounded demux-only packet
    extent witness. This is not a full-file quality or corruption scan.
    """
    import json

    if expected_duration is not None:
        if type(expected_duration) not in (int, float) or _positive_sample_duration(expected_duration) is None:
            raise ValueError("Invalid expected AV1 sample duration")
    elif require_video_duration:
        raise ValueError("Expected AV1 sample duration required")

    from bot.utils.av1_admission import is_small_av1_cgroup, small_cgroup_av1_headroom
    from bot.utils.probe_memory import run_watched_probe
    from bot.utils.telemetry import read_container_memory, require_encode_probe_headroom

    async def validation_memory():
        memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
        if is_small_av1_cgroup(memory):
            available = small_cgroup_av1_headroom(memory)
            if available is None or available < 256 * _MIB:
                raise RuntimeError("Insufficient headroom for AV1 sample validation")
        else:
            require_encode_probe_headroom(memory, 128)
        return memory

    memory = await validation_memory()
    argv = [
        "ffprobe", "-v", "error", "-threads", "1",
        "-protocol_whitelist", "file", "-select_streams", "V:0",
        "-read_intervals", "%+#32", "-count_frames",
        "-show_entries", ("stream=codec_name,nb_read_frames,duration:format=duration,nb_streams"
                          if expected_duration is not None else "stream=codec_name,nb_read_frames"), "-of", "json",
        "-i", str(path),
    ]

    async def operation():
        return await runner(argv, timeout=10.0, max_stdout=16384, max_stderr=4096)

    rc, stdout, stderr = await run_watched_probe(
        operation, memory=memory, read_memory=read_container_memory,
        stage="av1_sample_validation", strict_av1_cgroup=is_small_av1_cgroup(memory),
    )
    # -v error reports actual probe/decoder failures, even if ffprobe exits
    # zero. Do not use the byte count or retain raw stderr on any such error.
    if rc or not isinstance(stderr, str) or stderr.strip():
        raise RuntimeError("AV1 sample decoding failed")
    try:
        payload = json.loads(stdout, object_pairs_hook=_unique_validation_fields)
        streams = payload["streams"]
        if not isinstance(streams, list) or len(streams) != 1:
            raise ValueError("Expected one video stream")
        stream = streams[0]
        count = stream["nb_read_frames"]
        valid_count = type(count) is int or (type(count) is str and count.isascii() and count.isdecimal())
        if stream["codec_name"] != "av1" or not valid_count or int(count) <= 0:
            raise ValueError("No decoded AV1 picture")
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise RuntimeError("AV1 sample has no verified decoded picture") from exc
    if expected_duration is not None:
        duration_verified = _validate_sample_duration(
            payload, stream, float(expected_duration),
            require_video_duration=require_video_duration,
        )
        if not duration_verified:
            # Adaptive CRF uses short mixed AV1 samples, often Matroska
            # without a video stream duration. Longer audio can conceal
            # incomplete video. Demux bounded packet timestamps, without
            # allocating decoding surfaces for the complete sample.
            packet_argv = [
                "ffprobe", "-v", "error", "-threads", "1",
                "-protocol_whitelist", "file", "-select_streams", "V:0",
                "-show_packets", "-show_entries", "packet=pts_time,duration_time",
                "-of", "json", "-i", str(path),
            ]

            async def packet_operation():
                return await runner(packet_argv, timeout=10.0, max_stdout=131072, max_stderr=4096)

            memory = await validation_memory()
            rc, stdout, stderr = await run_watched_probe(
                packet_operation, memory=memory, read_memory=read_container_memory,
                stage="av1_sample_packet_coverage", strict_av1_cgroup=is_small_av1_cgroup(memory),
            )
            if rc or not isinstance(stderr, str) or stderr.strip():
                raise RuntimeError("AV1 sample packet duration probe failed")
            _validate_packet_coverage(stdout, float(expected_duration))


