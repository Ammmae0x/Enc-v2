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

MAX_RETENTION_STAGE_BYTES = 160 * 1024**2
MAX_RETENTION_HASH_BYTES = 32 * 1024
_FRAME_BYTES = 1920 * 1080 * 3 // 2
_FRAMES = 120
_SHA256 = re.compile(r"[a-f0-9]{64}", re.ASCII)
_NUMBER = re.compile(r"-?[0-9]{1,12}", re.ASCII)


def _local_pair(source, output):
    """Require local, distinct paths; FFmpeg -n refuses any existing output."""
    src, dst = str(source), str(output)
    if not src or not dst or "://" in src or "://" in dst:
        raise ValueError("Local retention paths required")
    if Path(src) == Path(dst):
        raise ValueError("Distinct retention paths required")
    return src, dst


def _input(source, output, start):
    src, dst = _local_pair(source, output)
    argv = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-n",
            "-threads", "2", "-protocol_whitelist", "file", "-noautorotate"]
    if start is not None:
        if type(start) is not int or not 0 <= start <= 7 * 24 * 3600:
            raise ValueError("Unqualified retention sample offset")
        argv += ["-ss", str(start)]
    argv += ["-i", src, "-map", "0:V:0", "-an", "-sn", "-dn",
             "-frames:v", str(_FRAMES), "-fps_mode", "passthrough",
             "-enc_time_base", "demux", "-pix_fmt", "yuv420p"]
    return argv, dst


def retention_stage_argv(source, output, start):
    """Stage exactly one measured 1080p30 window without filtering pixels."""
    if start is None:
        raise ValueError("Explicit original window offset required")
    argv, dst = _input(source, output, start)
    return argv + ["-t", "4", "-c:v", "ffv1", "-threads", "2",
                   "-fs", str(MAX_RETENTION_STAGE_BYTES), "-f", "matroska", dst]


def retention_framehash_argv(source, output, *, start=None):
    """Independently decode native 8-bit pixels to a bounded SHA-256 witness."""
    argv, dst = _input(source, output, start)
    # Never truncate a witness to the expected count: detect a 121st
    # source frame in the four-second window or appended stage frames.
    idx = argv.index("-frames:v")
    del argv[idx:idx + 2]
    if start is not None:
        argv += ["-t", "4"]
    return argv + ["-c:v", "rawvideo", "-threads", "1", "-f", "framehash",
                   "-hash", "sha256", "-fs", str(MAX_RETENTION_HASH_BYTES), dst]


def parse_retention_framehash(text):
    """Read exactly 120 ordered raw 1080p 8-bit 4:2:0 frame hashes + PTS."""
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
                or int(duration) <= 0 or size != str(_FRAME_BYTES) or not _SHA256.fullmatch(digest)):
            raise ValueError("Unqualified retention frame hash")
        rows.append((int(pts) * rate, digest))
    if len(rows) != _FRAMES:
        raise ValueError("Incomplete retention hash witness")
    origin = rows[0][0]
    normalized = tuple((pts - origin, digest) for pts, digest in rows)
    if (any(a[0] >= b[0] for a, b in zip(normalized, normalized[1:]))
            or any(abs(pts - Fraction(i, 30)) > Fraction(1, 1000)
                   for i, (pts, _) in enumerate(normalized))):
        raise ValueError("Unqualified retention hash cadence")
    return normalized


def verify_retention_stage_hashes(source_text, stage_text):
    """Require equal original/stage pixels and clocks at every frame."""
    source = parse_retention_framehash(source_text)
    stage = parse_retention_framehash(stage_text)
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


async def _verify_stage(source_path, scratch, start, runner):
    """Collect proof from independent decoders under the existing probe watcher."""
    from bot.utils.av1_adaptive_preview import _run_bounded, _sample_witness, _source_identity
    from bot.utils.av1_resolution_scout import _exact_profile
    from bot.utils.av1_shared_scout import quality_first_display_color_qualified
    from bot.utils.file_io import file_io

    source_identity = await file_io(_source_identity, source_path)
    stage = scratch / "original-1080p.mkv"
    original_hash = scratch / "original.sha"
    stage_hash = scratch / "stage.sha"
    stage_identity = None

    async def unchanged():
        if await file_io(_source_identity, source_path) != source_identity:
            raise ValueError("Retention source changed")
        if stage_identity is not None and await file_io(_source_identity, stage) != stage_identity:
            raise ValueError("Retention stage changed")

    original_profile, original_pts = await _sample_witness(source_path, runner, 30, window_offset=start)
    if not _exact_profile(original_profile, (1920, 1080), "h264", "yuv420p"):
        raise ValueError("Unqualified original retention profile")
    await unchanged()
    # This is an optional >720p full-resolution stage. Retain the existing
    # conservative high-resolution AV1 floor for every FFmpeg allocation.
    await _run_bounded(retention_stage_argv(source_path, stage, start), runner,
                       floor=768, timeout=30, strict_stderr=True)
    stage_identity = await file_io(_source_identity, stage)
    stage_size = stage_identity[2]
    if not 0 < stage_size <= MAX_RETENTION_STAGE_BYTES:
        raise ValueError("Retention stage exceeds byte budget")
    await unchanged()
    stage_profile, stage_pts = await _sample_witness(stage, runner, 30)
    if (not _exact_profile(stage_profile, (1920, 1080), "ffv1", "yuv420p")
            or not quality_first_display_color_qualified(
                original_profile, stage_profile, stage_profile, stage_profile)):
        raise ValueError("Unqualified retention stage profile or color")
    await unchanged()
    await _run_bounded(retention_framehash_argv(source_path, original_hash, start=start), runner,
                       floor=768, timeout=15, strict_stderr=True)
    await unchanged()
    await _run_bounded(retention_framehash_argv(stage, stage_hash), runner,
                       floor=768, timeout=15, strict_stderr=True)
    await unchanged()
    src_text = await file_io(read_retention_hash, original_hash)
    stg_text = await file_io(read_retention_hash, stage_hash)
    rows = verify_retention_stage_hashes(src_text, stg_text)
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
async def verified_retention_stage(source, work_dir, start, *, runner=None):
    """Own one disposable verified source stage and its optional-tool slot.

    This internal report-only context may feed the retention fidelity helper.
    It neither selects a codec nor schedules an encode. The caller must not
    acquire the same media semaphore again inside the context.
    """
    from bot.utils.file_io import file_io, temporary_directory
    from bot.utils.sample_utils import get_media_tool_semaphore, run_subprocess_exec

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
                    proof, unchanged = await _verify_stage(path, Path(directory), start, runner)
                yield proof
                await unchanged()
