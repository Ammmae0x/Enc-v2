"""Bounded, original-pixel FFV1 staging for the report-only 900p trial.

This is not production encoder admission. The caller must obtain fresh probe
headroom, enforce subprocess deadlines, independently probe decoded PTS and
profiles, and keep all output paths inside a private disposable directory.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from fractions import Fraction
from pathlib import Path
import re

from bot.utils.av1_retention_clock import (
    DEFAULT_RETENTION_CONTAINER, mp4_clock_witness, retention_container, retention_mux_args,
)

MAX_RETENTION_STAGE_BYTES = 160 * 1024**2
MAX_RETENTION_HASH_BYTES = 32 * 1024
DEFAULT_RETENTION_FPS = 30
DEFAULT_RETENTION_SOURCE = "h264-8bit"
_RETENTION_SOURCES = {
    "h264-8bit": ("h264", "yuv420p", 1920 * 1080 * 3 // 2, (25, 30)),
    "hevc10": ("hevc", "yuv420p10le", 1920 * 1080 * 3, (24,)),
}
_SHA256 = re.compile(r"[a-f0-9]{64}", re.ASCII)
_NUMBER = re.compile(r"-?[0-9]{1,12}", re.ASCII)


class RetentionSourceProfileError(ValueError):
    """An already-rejected original profile, carrying a fixed report label."""

    def __init__(self, reason):
        self.reason = reason if isinstance(reason, str) and reason in ("aspect_missing", "aspect_not_square", "color_unqualified", "mp4_clock_unqualified") else "profile"
        super().__init__("Unqualified original retention profile")


def _source_profile_rejection(profile, codec, fmt):
    """Classify only a verified selected-stream geometry's missing aspect proof."""
    if not isinstance(profile, dict):
        return "profile"
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        return "profile"
    stream = streams[0]
    if ((profile.get("width"), profile.get("height"), profile.get("vcodec"), profile.get("pix_fmt"))
            != (1920, 1080, codec, fmt)
            or (stream.get("width"), stream.get("height"), stream.get("codec_name"), stream.get("pix_fmt"))
            != (1920, 1080, codec, fmt)):
        return "profile"
    sar = stream.get("sample_aspect_ratio")
    if sar in (None, "", "N/A", "0:1"):
        return "aspect_missing"
    return "aspect_not_square" if sar != "1:1" else "profile"


def retention_fps(fps):
    """Only explicitly qualified integer report cadences; no auto selection."""
    if type(fps) is not int or fps not in (24, 25, 30):
        raise ValueError("Unknown retention frame rate")
    return fps


def retention_source_settings(source_profile, fps):
    """Require an explicitly qualified native source/cadence combination."""
    fps = retention_fps(fps)
    if not isinstance(source_profile, str) or source_profile not in _RETENTION_SOURCES:
        raise ValueError("Unknown retention source profile")
    codec, fmt, size, rates = _RETENTION_SOURCES[source_profile]
    if fps not in rates:
        raise ValueError("Unqualified retention source cadence")
    return codec, fmt, size


def _local_pair(source, output):
    """Require local, distinct paths; FFmpeg -n refuses any existing output."""
    src, dst = str(source), str(output)
    if not src or not dst or "://" in src or "://" in dst:
        raise ValueError("Local retention paths required")
    if Path(src) == Path(dst):
        raise ValueError("Distinct retention paths required")
    return src, dst


def _input(source, output, start, *, fps=DEFAULT_RETENTION_FPS, source_profile=DEFAULT_RETENTION_SOURCE):
    frames = 4 * retention_fps(fps)
    _, fmt, _ = retention_source_settings(source_profile, fps)
    src, dst = _local_pair(source, output)
    argv = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-n",
            "-threads", "2", "-protocol_whitelist", "file", "-noautorotate"]
    if start is not None:
        if type(start) is not int or not 0 <= start <= 7 * 24 * 3600:
            raise ValueError("Unqualified retention sample offset")
        argv += ["-ss", str(start)]
    argv += ["-i", src, "-map", "0:V:0", "-an", "-sn", "-dn",
             "-frames:v", str(frames), "-fps_mode", "passthrough",
             "-enc_time_base", "demux", "-pix_fmt", fmt]
    return argv, dst


def retention_stage_argv(source, output, start, *, fps=DEFAULT_RETENTION_FPS, source_profile=DEFAULT_RETENTION_SOURCE,
                         container=DEFAULT_RETENTION_CONTAINER):
    """Stage exactly one measured integer-cadence window without filtering pixels."""
    if start is None:
        raise ValueError("Explicit original window offset required")
    retention_container(container, fps, source_profile)
    argv, dst = _input(source, output, start, fps=fps, source_profile=source_profile)
    return argv + ["-t", "4", "-c:v", "ffv1", "-threads", "2",
                   "-fs", str(MAX_RETENTION_STAGE_BYTES)] + retention_mux_args(container) + [dst]


def retention_framehash_argv(source, output, *, start=None, fps=DEFAULT_RETENTION_FPS, source_profile=DEFAULT_RETENTION_SOURCE):
    """Independently decode native source pixels to a bounded SHA-256 witness."""
    argv, dst = _input(source, output, start, fps=fps, source_profile=source_profile)
    # Never truncate a witness to the expected count: detect an extra
    # source frame in the four-second window or appended stage frames.
    idx = argv.index("-frames:v")
    del argv[idx:idx + 2]
    if start is not None:
        argv += ["-t", "4"]
    return argv + ["-c:v", "rawvideo", "-threads", "1", "-f", "framehash",
                   "-hash", "sha256", "-fs", str(MAX_RETENTION_HASH_BYTES), dst]


def parse_retention_framehash(text, *, fps=DEFAULT_RETENTION_FPS, source_profile=DEFAULT_RETENTION_SOURCE):
    """Read exactly four seconds of ordered 1080p native 4:2:0 hashes + PTS."""
    frames = 4 * retention_fps(fps)
    _, _, frame_bytes = retention_source_settings(source_profile, fps)
    if not isinstance(text, str) or len(text) > MAX_RETENTION_HASH_BYTES:
        raise ValueError("Oversized retention hash witness")
    lines = text.splitlines()
    for prefix, expected in (
        ("#hash:", "#hash: SHA256"),
        ("#media_type ", "#media_type 0: video"),
        ("#codec_id ", "#codec_id 0: rawvideo"),
        ("#dimensions ", "#dimensions 0: 1920x1080"),
        ("#sar ", "#sar 0: 1/1"),
    ):
        if [line for line in lines if line.startswith(prefix)] != [expected]:
            raise ValueError("Unqualified retention witness metadata")
    timebase = [re.fullmatch(r"#tb 0: ([1-9][0-9]{0,8})/([1-9][0-9]{0,8})", line)
                for line in lines if line.startswith("#tb ")]
    if len(timebase) != 1 or timebase[0] is None:
        raise ValueError("Invalid retention witness timebase")
    rate = Fraction(int(timebase[0].group(1)), int(timebase[0].group(2)))
    rows = []
    for line in lines:
        if line.startswith("#"):
            continue
        fields = [field.strip() for field in line.split(",")]
        if len(fields) != 6:
            raise ValueError("Malformed retention frame hash")
        stream, dts, pts, duration, size, digest = fields
        if (stream != "0" or not _NUMBER.fullmatch(dts) or not _NUMBER.fullmatch(pts)
                or not re.fullmatch(r"[0-9]{1,12}", duration)
                or int(duration) <= 0 or size != str(frame_bytes) or not _SHA256.fullmatch(digest)):
            raise ValueError("Unqualified retention frame hash")
        rows.append((int(pts) * rate, digest))
    if len(rows) != frames:
        raise ValueError("Incomplete retention hash witness")
    origin = rows[0][0]
    normalized = tuple((pts - origin, digest) for pts, digest in rows)
    if (any(a[0] >= b[0] for a, b in zip(normalized, normalized[1:]))
            or any(abs(pts - Fraction(i, fps)) > Fraction(1, 1000)
                   for i, (pts, _) in enumerate(normalized))):
        raise ValueError("Unqualified retention hash cadence")
    return normalized


def verify_retention_stage_hashes(source_text, stage_text, *, fps=DEFAULT_RETENTION_FPS, source_profile=DEFAULT_RETENTION_SOURCE):
    """Require equal original/stage pixels and clocks at every frame."""
    source = parse_retention_framehash(source_text, fps=fps, source_profile=source_profile)
    stage = parse_retention_framehash(stage_text, fps=fps, source_profile=source_profile)
    if source != stage:
        raise ValueError("Original and retention stage differ")
    return source


def read_retention_hash(path):
    """Read a bounded witness even if its file grew after stat."""
    with Path(path).open("rb") as handle:
        data = handle.read(MAX_RETENTION_HASH_BYTES + 1)
    if len(data) > MAX_RETENTION_HASH_BYTES:
        raise ValueError("Oversized retention hash witness")
    return data.decode("ascii")


async def _verify_stage(source_path, scratch, start, runner, *, fps=DEFAULT_RETENTION_FPS,
                        source_profile=DEFAULT_RETENTION_SOURCE, container=DEFAULT_RETENTION_CONTAINER):
    """Collect proof from independent decoders under the existing probe watcher."""
    from bot.utils.av1_adaptive_preview import _run_bounded, _sample_witness, _source_identity
    from bot.utils.av1_resolution_scout import _exact_profile, retention_original_color_explicit
    from bot.utils.av1_shared_scout import quality_first_display_color_qualified
    from bot.utils.file_io import file_io

    source_codec, source_fmt, _ = retention_source_settings(source_profile, fps)
    retention_container(container, fps, source_profile)
    source_identity = await file_io(_source_identity, source_path)
    stage = scratch / f"original-1080p.{container}"
    original_hash = scratch / "original.sha"
    stage_hash = scratch / "stage.sha"
    stage_identity = None

    async def unchanged():
        if await file_io(_source_identity, source_path) != source_identity:
            raise ValueError("Retention source changed")
        if stage_identity is not None and await file_io(_source_identity, stage) != stage_identity:
            raise ValueError("Retention stage changed")

    if container == "mp4":
        try:
            original_profile, original_pts = await mp4_clock_witness(source_path, runner, fps, window_offset=start,
                                                                      source_profile=source_profile)
        except ValueError:
            raise RetentionSourceProfileError("mp4_clock_unqualified") from None
    else:
        original_profile, original_pts = await _sample_witness(
            source_path, runner, fps, window_offset=start, **({"allow_retention_25": True} if fps == 25 else {}))
    if not _exact_profile(original_profile, (1920, 1080), source_codec, source_fmt):
        raise RetentionSourceProfileError(_source_profile_rejection(original_profile, source_codec, source_fmt))
    if not retention_original_color_explicit(original_profile):
        raise RetentionSourceProfileError("color_unqualified")
    await unchanged()
    # This is an optional >720p full-resolution stage. Retain the existing
    # conservative high-resolution AV1 floor for every FFmpeg allocation.
    await _run_bounded(retention_stage_argv(source_path, stage, start, fps=fps, source_profile=source_profile,
                                           container=container), runner,
                       floor=768, timeout=30, strict_stderr=True)
    stage_identity = await file_io(_source_identity, stage)
    stage_size = stage_identity[2]
    if not 0 < stage_size <= MAX_RETENTION_STAGE_BYTES:
        raise ValueError("Retention stage exceeds byte budget")
    await unchanged()
    if container == "mp4":
        stage_profile, stage_pts = await mp4_clock_witness(
            stage, runner, fps, source_profile=source_profile, retention_ffv1_10bit_stage=source_profile == "hevc10")
    else:
        stage_profile, stage_pts = await _sample_witness(
            stage, runner, fps, **({"retention_ffv1_10bit_stage": True} if source_profile == "hevc10" else {}))
    if (not _exact_profile(stage_profile, (1920, 1080), "ffv1", source_fmt)
            or not quality_first_display_color_qualified(
                original_profile, stage_profile, stage_profile, stage_profile)):
        raise ValueError("Unqualified retention stage profile or color")
    await unchanged()
    await _run_bounded(retention_framehash_argv(source_path, original_hash, start=start, fps=fps, source_profile=source_profile), runner,
                       floor=768, timeout=15, strict_stderr=True)
    await unchanged()
    await _run_bounded(retention_framehash_argv(stage, stage_hash, fps=fps, source_profile=source_profile), runner,
                       floor=768, timeout=15, strict_stderr=True)
    await unchanged()
    src_text = await file_io(read_retention_hash, original_hash)
    stg_text = await file_io(read_retention_hash, stage_hash)
    rows = verify_retention_stage_hashes(src_text, stg_text, fps=fps, source_profile=source_profile)
    pts, hashes = zip(*rows)
    if (tuple(Fraction(p) for p in original_pts) != pts
            or tuple(Fraction(p) for p in stage_pts) != pts):
        raise ValueError("Retention frame hashes and decoded PTS disagree")
    await unchanged()
    return {
        "stage": stage, "stage_bytes": stage_size,
        "original_profile": original_profile, "stage_profile": stage_profile,
        "source_pts": original_pts, "stage_pts": stage_pts,
        "source_frame_hashes": hashes, "stage_frame_hashes": hashes,
    }, unchanged



@asynccontextmanager
async def verified_retention_stage(source, work_dir, start, *, runner=None, fps=DEFAULT_RETENTION_FPS,
                                   source_profile=DEFAULT_RETENTION_SOURCE, container=DEFAULT_RETENTION_CONTAINER):
    """Own one disposable verified source stage and its optional-tool slot.

    This internal report-only context may feed the retention fidelity helper.
    It neither selects a codec nor schedules an encode. The caller must not
    acquire the same media semaphore again inside the context.
    """
    from bot.utils.file_io import file_io, temporary_directory
    from bot.utils.sample_utils import get_media_tool_semaphore, run_subprocess_exec

    retention_source_settings(source_profile, fps)
    retention_container(container, fps, source_profile)
    if type(start) is not int or not 0 <= start <= 7 * 24 * 3600:
        raise ValueError("Unqualified retention sample offset")
    if runner is None:
        runner = run_subprocess_exec
    path = await file_io(Path(source).resolve, strict=True)
    if not await file_io(path.is_file):
        raise ValueError("Local retention source required")
    async with asyncio.timeout(210):
        async with get_media_tool_semaphore():
            async with temporary_directory(dir=work_dir, prefix="av1-retention-") as directory:
                async with asyncio.timeout(60):
                    proof, unchanged = await _verify_stage(path, Path(directory), start, runner, fps=fps, source_profile=source_profile,
                                                            container=container)
                yield proof
                await unchanged()
