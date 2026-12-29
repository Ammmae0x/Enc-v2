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
    geometric = [p for p in parts if p.partition("=")[0] not in preserving]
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
    from bot.utils.av1_admission import single_av1_video_output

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
    high_bit_depth = (type(depth) is int and depth > 8) or (
        fmt not in ("nv12", "nv21") and any(n in fmt for n in ("10", "12", "14", "16"))
    )
    if out_w * out_h > 1280 * 720 or (w * h > 1920 * 1080 and high_bit_depth):
        # 10-bit UHD decoding costs more even when the output is only 720p.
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
    from bot.utils.av1_admission import small_cgroup_av1_headroom
    from bot.utils.telemetry import read_container_memory

    memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
    headroom = small_cgroup_av1_headroom(memory)
    if headroom is None or headroom < floor:
        raise RuntimeError(
            f"AV1 sample skipped: "
            f"{headroom // _MIB if headroom is not None else 'unknown'} MiB raw headroom; "
            f"{floor // _MIB} MiB required"
        )
