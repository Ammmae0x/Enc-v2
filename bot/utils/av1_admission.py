"""Preflight for the measured unsafe native-UHD SVT-AV1 launch."""
from __future__ import annotations


def native_uhd_av1_block_reason(cmd, profile, memory):
    """Return a reason only for an identified native 4K 10-bit SVT launch.

    The Railway-pinned SVT-AV1 4.3 build exceeded 1 GiB process RSS at
    presets 6/8/9 even with LP1, low lookahead and 3 hierarchical levels.
    Both landscape and portrait 4K P10 were clamped internally to P9. Do
    not infer output dimensions from complex/unknown filters or override
    custom encoder private parameters. This is a configuration preflight,
    not a report of an actual OOM.
    """
    if not isinstance(cmd, (list, tuple)) or not isinstance(profile, dict):
        return None
    if not isinstance(memory, dict) or not memory.get("explicit_limit"):
        return None
    if memory.get("source") not in ("cgroup_v1", "cgroup_v2"):
        return None
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if type(limit) is not int or not 0 < limit <= 1024**3:
        return None
    width, height = profile.get("width"), profile.get("height")
    # The pinned build also exceeded 1 GiB in a native 2160×3840
    # portrait encode. Require both UHD axes, regardless of orientation.
    if type(width) is not int or type(height) is not int or not (
        max(width, height) >= 3840 and min(width, height) >= 2160
    ):
        return None
    if not all(isinstance(t, str) for t in cmd) or cmd.count("-i") != 1:
        return None

    # Only protect the known native-resolution, single-video command;
    # a requested downscale remains eligible for the ordinary governor.
    after = cmd[cmd.index("-i") + 2:]
    if not after:
        return None

    def values(*flags):
        return [after[i + 1] for i in range(len(after) - 1) if after[i] in flags]

    if values("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") != ["libsvtav1"]:
        return None
    native_presets = (["6"], ["8"], ["9"], ["10"])
    preset = values("-preset")
    if preset not in native_presets or values("-pix_fmt") != ["yuv420p10le"]:
        return None
    if any(t.startswith(("-preset:", "-preset=", "-pix_fmt:", "-pix_fmt=",
                         "-c:v=", "-codec:v=", "-vcodec=", "-c:v:1",
                         "-codec:v:1", "-filter_complex", "-lavfi", "-filter_script",
                         "-s:", "-s=", "-c=", "-codec="))
           or t in ("-s", "-c", "-codec", "-filter") or t.startswith("-filter=")
           for t in after):
        return None

    maps = values("-map")
    if maps and not any(m.rstrip("?") in ("0:V", "0:V:0", "0:v:0") for m in maps):
        return None
    if any(m not in ("0:V", "0:V?", "0:V:0", "0:V:0?", "0:v:0", "0:v:0?", "0:a?", "0:s?") for m in maps):
        return None

    filters = values("-vf", "-filter:v", "-filter:v:0")
    if len(filters) > 1 or any(
        t.startswith(("-vf=", "-vf:")) or (
            t.startswith("-filter:v") and t not in ("-filter:v", "-filter:v:0")
        ) for t in after
    ):
        return None
    if filters:
        from bot.utils.video_filters import _split_top_level_commas

        # A ladder rung can explicitly scale a UHD source to its own
        # native height (e.g. scale=-2:2160). That is still native UHD,
        # not a downscale. Recognize only one predictable native scale;
        # leave actual downscales, crop/pad and unknown filters alone.
        dimension_preserving = {"hqdn3d", "setsar", "setdar", "fps", "format", "setpts", "hflip", "vflip"}
        geometry_filters = [
            part.strip() for part in _split_top_level_commas(filters[0])
            if part.strip().partition("=")[0] not in dimension_preserving
        ]
        if geometry_filters:
            from bot.workers.encoders.encode_cmd import _scaled_dimensions

            if len(geometry_filters) != 1 or _scaled_dimensions(
                geometry_filters[0], width, height
            ) != (width, height):
                return None

    svt_opts = values("-svtav1-params")
    if len(svt_opts) > 1 or any(t.startswith(("-svtav1-params:", "-svtav1-params=")) for t in after):
        return None
    if svt_opts:
        # Custom hierarchy/other private modes can materially change memory.
        # Retain unmeasured custom commands rather than guessing their cost.
        for part in svt_opts[0].split(":"):
            key, sep, value = part.partition("=")
            key = key.strip().lower().replace("_", "-")
            if not sep or not value.isdecimal() or len(value) > 4:
                return None
            n = int(value)
            if not ((key == "lp" and 0 <= n <= 6)
                    or (key == "lookahead" and n >= 8)
                    or (key == "hierarchical-levels" and 3 <= n <= 5)):
                return None

    return (
        f"Native 4K 10-bit SVT-AV1 preset {preset[0]} exceeds the measured memory "
        "budget of a 1 GiB container. Choose a 720p AV1 preset "
        "(av1_railway720 or av1_railway720_hq) or a "
        "larger memory limit. No codec or resolution was changed."
    )


_AV1_720_FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"
_MIB = 1024**2


def single_av1_video_output(after, profile):
    """Recognize one selected video, not duplicate/wildcard multi-encodes.

    A measured single-stream budget cannot be shared by two simultaneous
    encoders. Unknown mappings are not evidence of a measured path.
    """
    if any(t.startswith(("-map=", "-map:")) for t in after):
        return False
    if any(t == "-map" and i + 1 == len(after) for i, t in enumerate(after)):
        return False
    maps = [after[i + 1] for i, t in enumerate(after[:-1]) if t == "-map"]
    streams = profile.get("video_streams")
    if not maps:
        # With no map FFmpeg can select a different primary video from
        # a multi-video source. Keep legacy metadata-only callers.
        return not isinstance(streams, list) or len(streams) == 1

    selected = []
    for mapping in maps:
        spec = mapping.removesuffix("?")
        if spec in ("0:V", "0:V:0", "0:v:0"):
            selected.append(spec)
            continue
        parts = spec.split(":")
        if (len(parts) not in (2, 3) or parts[0] != "0"
                or parts[1] not in {"a", "s", "t", "d"}
                or (len(parts) == 3 and not parts[2].isdecimal())):
            return False
    if len(selected) != 1:
        return False
    if selected[0] == "0:V":
        return isinstance(streams, list) and len(streams) == 1
    if selected[0] == "0:v:0":
        # Lowercase v includes attached cover art. When the complete
        # stream list is known, it must still point at the same video.
        all_streams = profile.get("streams")
        if isinstance(all_streams, list):
            first = next((x for x in all_streams if isinstance(x, dict)
                          and x.get("codec_type") == "video"), None)
            if first is None:
                return False
            disposition = first.get("disposition")
            if isinstance(disposition, dict) and disposition.get("attached_pic"):
                return False
            if isinstance(streams, list) and (
                not streams or not isinstance(streams[0], dict) or streams[0].get("index") != first.get("index")
            ):
                return False
    return True


def measured_scaled_av1_floor(cmd, profile):
    """Recognize measured 1080p/UHD source paths to 10-bit 720p AV1.

    Process RSS on the pinned build ranged from ~350 MiB (1080p LP1)
    to ~533 MiB (UHD LP2). Include headroom for allocation growth and
    concurrent pipeline activity. Do not estimate unknown input geometry,
    filters or encoder options.
    """
    if not isinstance(cmd, (list, tuple)) or not isinstance(profile, dict):
        return None
    if not all(isinstance(t, str) for t in cmd) or cmd.count("-i") != 1:
        return None
    width, height = profile.get("width"), profile.get("height")
    geometry = (width, height)
    if geometry not in ((1920, 1080), (3840, 2160), (2160, 3840)):
        return None
    source_codec = profile.get("vcodec")
    depth = profile.get("bit_depth")
    deep_uhd = (
        geometry == (3840, 2160) and source_codec == "hevc"
        and profile.get("pix_fmt") == "yuv420p10le" and depth in (None, 10)
    )
    if not deep_uhd and (
        source_codec not in ("h264", "hevc")
        or profile.get("pix_fmt") != "yuv420p" or depth not in (None, 8)
    ):
        return None
    # The portrait downscale was measured from H.264, not HEVC.
    if geometry == (2160, 3840) and source_codec != "h264":
        return None
    fps = profile.get("fps")
    if type(fps) not in (int, float) or not 23.9 <= fps <= 30:
        return None
    start = cmd.index("-i") + 2
    after = cmd[start:]

    def values(*flags):
        return [after[i + 1] for i in range(len(after) - 1) if after[i] in flags]

    if values("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") != ["libsvtav1"]:
        return None
    # All measured landscape CRFs 34–42 had similar allocation, and
    # ordinary content tuning can move the chosen CRF by one or two.
    # Preserve the selected quality value; only the admission range changes.
    crfs = (
        {str(q) for q in range(38, 43)}
        if deep_uhd else {"38", "39", "40"} if geometry == (2160, 3840)
        else {str(q) for q in range(34, 43)}
    )
    quality = values("-crf")
    preset = values("-preset")
    if preset == ["9"]:
        # P9/CRF38 has a one-minute 1080p H.264 measurement, plus
        # shorter neutral UHD HEVC 8/10-bit and portrait H.264 tests.
        # The latter retain conservative UHD margins; no lower boost
        # threshold is inferred for those sources.
        measured_codecs = {
            (1920, 1080): "h264",
            (3840, 2160): "hevc",
            (2160, 3840): "h264",
        }
        if source_codec != measured_codecs[geometry]:
            return None
        crfs = {str(q) for q in range(36, 42)}
    elif preset != ["8"]:
        return None
    if len(quality) != 1 or quality[0] not in crfs:
        return None
    if values("-pix_fmt") != ["yuv420p10le"]:
        return None
    if values("-vf", "-filter:v", "-filter:v:0") != [_AV1_720_FILTER]:
        return None
    if any(
        t.startswith(("-filter_complex", "-lavfi", "-filter_script", "-vf=", "-vf:",
                      "-s:", "-s=", "-preset:", "-preset=", "-crf:", "-crf=",
                      "-pix_fmt:", "-pix_fmt=", "-c:v=", "-codec:v=", "-vcodec=",
                      "-c:v:1", "-codec:v:1", "-c=", "-codec=", "-filter=",
                      "-svtav1-params:", "-svtav1-params="))
        or t in ("-s", "-c", "-codec", "-filter")
        or (t.startswith("-filter:v") and t not in ("-filter:v", "-filter:v:0"))
        for t in after
    ):
        return None
    if any(t.startswith("-hwaccel") for t in cmd[:start]):
        return None
    maps = values("-map")
    if (not single_av1_video_output(after, profile)
            or any(m not in ("0:V", "0:V?", "0:V:0", "0:V:0?", "0:v:0", "0:v:0?", "0:a?", "0:s?") for m in maps)):
        return None

    # Require known bounded concurrency, including input decoder options.
    before = cmd[:start]
    dec = [before[i + 1] for i in range(len(before) - 1)
           if before[i] in ("-threads", "-threads:v", "-threads:v:0")]
    if dec not in (["1"], ["2"]) or values("-threads") != ["2"]:
        return None
    if values("-filter_threads") not in (["1"], ["2"]):
        return None
    params = values("-svtav1-params")
    if len(params) != 1:
        return None
    pairs = params[0].split(":")
    if len(pairs) != 2 or any(part.count("=") != 1 for part in pairs):
        return None
    options = dict(part.split("=") for part in pairs)
    if set(options) != {"lp", "lookahead"} or options["lp"] not in ("1", "2") or options["lookahead"] not in ("8", "10"):
        return None
    lp = int(options["lp"])
    if deep_uhd:
        # 10-bit UHD decoder surfaces increased the P8 test peak to
        # ~546 MiB at LP1 and ~627 MiB at LP2. P9 was lower, but use the
        # same cushion until longer UHD runs establish a tighter bound.
        return (768, 896)[lp - 1] * _MIB
    if preset == ["9"] and geometry == (1920, 1080):
        # Peak ~270 MiB (LP1) and ~421 MiB (LP2) in the one-minute
        # synthetic comparison. Keep >200 MiB of additional headroom.
        return (512, 640)[lp - 1] * _MIB
    floors = {
        (1920, 1080): (512, 704),
        (3840, 2160): (640, 768),
        # Portrait UHD scaled to 720-height peaked ~248 MiB at LP1 and
        # ~295 MiB at LP2 on the pinned build. Keep a large safety margin.
        (2160, 3840): (400, 512),
    }
    return floors[geometry][lp - 1] * _MIB


def small_cgroup_av1_headroom(memory):
    """Headroom from a fresh raw or adjusted sample of a verified small v2 cgroup."""
    if not isinstance(memory, dict) or memory.get("source") != "cgroup_v2":
        return None
    if not memory.get("explicit_limit") or not memory.get("stat_complete", True):
        return None
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    available = memory.get("available_bytes")
    if type(limit) is not int or not 0 < limit <= 1024**3:
        return None
    if type(available) is not int or not 0 <= available <= limit:
        return None
    return available


def lower_measured_av1_parallelism(cmd, profile):
    """Lower only automatic LP2 to LP1, preserving lookahead and all quality options."""
    floor = measured_scaled_av1_floor(cmd, profile)
    if floor is None:
        return None
    result = list(cmd)
    index = result.index("-svtav1-params", result.index("-i") + 2) + 1
    opts = result[index].split(":")
    if "lp=2" not in opts:
        return None
    result[index] = ":".join("lp=1" if item == "lp=2" else item for item in opts)
    return result


def optional_av1_retry_command(cmd, profile, memory, *, auto_tune):
    """Do not risk a completed encode for an optional full-length AV1 retry.

    Unlike main admission this makes no queue/durability decision: callers
    retain the already validated artifact when launching isn't safe.
    """
    if not isinstance(cmd, (list, tuple)) or "libsvtav1" not in cmd:
        return cmd, None
    if not isinstance(memory, dict):
        return None, "AV1 quality retry skipped: memory telemetry unavailable"
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if (memory.get("source") != "cgroup_v2" or not memory.get("explicit_limit")
            or type(limit) is not int or not 0 < limit <= 1024**3):
        return cmd, None
    available = small_cgroup_av1_headroom(memory)
    floor = measured_scaled_av1_floor(cmd, profile)
    if floor is None:
        return None, "AV1 quality retry skipped: unverified encoder memory requirements"
    if available is not None and available >= floor:
        return cmd, None
    if auto_tune:
        lowered = lower_measured_av1_parallelism(cmd, profile)
        if lowered is not None:
            floor = measured_scaled_av1_floor(lowered, profile)
            if available is not None and floor is not None and available >= floor:
                return lowered, None
    return None, (
        f"AV1 quality retry skipped: {available // _MIB if available is not None else 'unknown'} MiB "
        f"raw headroom; {floor // _MIB if floor is not None else 'unknown'} MiB required"
    )
